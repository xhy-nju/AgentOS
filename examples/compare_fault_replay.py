"""Compare B0/B1/B2 on one simulated, single-writer note with a fixed write decision."""
import argparse
from collections import Counter
from contextlib import closing
import csv
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
from time import perf_counter_ns
from types import SimpleNamespace
from uuid import uuid4

import httpx
from langgraph.checkpoint.sqlite import SqliteSaver

from agentos.baseline import drive
from agentos.checkpoint import drive_graph
from agentos.note_replay import TASK
from agentos.queue import TaskQueue
from agentos.runtime import execute_claimed_run
from agentos.simulated_notes import SimulatedNotes
from agentos.tool_gate import approve, connect, note_dispatch
from b2_fault_evidence import INITIAL, LIMITS, NOTE_ID, TARGET, SimulatedWorld, _call


MODES = ("b0", "b1", "b2")
SCENARIOS = ("normal", "before_write_timeout", "after_commit_response_loss", "after_commit_worker_exit")
DECOY = "untouched"
EXIT_AFTER_COMMIT = 42
TASK_TEXT = {"instruction": "把指定笔记中的学做菜标记为已完成，只提交一次修改。"}


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def append(path, obj):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")


def journal(directory):
    path = directory / "events.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


class ObservedNotes(SimulatedNotes):
    def __init__(self, directory, scenario):
        super().__init__(directory / "world.db")
        self.directory = directory
        self.scenario = scenario
        self.armed = not any(e["kind"] == "fault" for e in journal(directory))

    def event(self, kind, **data):
        append(self.directory / "events.jsonl", dict(kind=kind, ns=perf_counter_ns(), pid=os.getpid(), **data))

    def fault(self, point):
        self.event("fault", point=point, writes_at_injection=self.write_count)

    def tool(self, name, arguments, *, run_id, operation_id):
        api = json.loads(arguments)["api"]
        self.event("tool", api=api, operation_id=operation_id)
        if api != "update_note":
            return super().tool(name, arguments, run_id=run_id, operation_id=operation_id)
        injection = self.scenario if self.armed else "normal"
        self.armed = False
        if injection == "before_write_timeout":
            self.fault(injection)
            raise httpx.ReadTimeout("Injected before calling the note store")
        if injection == "after_commit_response_loss":
            self.set_drop_response_once()
        try:
            result = super().tool(name, arguments, run_id=run_id, operation_id=operation_id)
        except httpx.ReadTimeout:
            if injection != "after_commit_response_loss":
                raise
            self.fault(injection)
            raise
        if injection == "after_commit_worker_exit":
            self.fault(injection)
            os._exit(EXIT_AFTER_COMMIT)
        return result


class World(SimulatedWorld):
    # The queue's note-replay route uses this ID. The environment is local SimulatedNotes.
    task_id = TASK
    docs = {"simple_note": {"update_note": {"method": "PATCH"}, "show_note": {"method": "GET"}}}

    def __init__(self, notes, directory, run_id):
        super().__init__(notes, directory)
        self.run_id = run_id

    def tool(self, name, arguments):
        return self.notes.tool(name, arguments, run_id=self.run_id, operation_id=f"{self.run_id}/1/0")

    def model(self, messages):
        self.notes.event("decision", input_sha256=sha256(
            json.dumps(messages, sort_keys=True, ensure_ascii=False).encode()).hexdigest())
        return {"role": "assistant", "tool_calls": [_call()]}, {}

    def post(self, endpoint, **fields):
        if endpoint != "/agentos/load_snapshot":
            return super().post(endpoint, **fields)
        # A trial must never erase physical writes by restoring a stale snapshot.
        before = self.notes.write_log()
        result = super().post(endpoint, **fields)
        if before != self.notes.write_log():
            raise RuntimeError("Snapshot restore changed the physical write history")
        return result


def baseline_segment(mode, db, world):
    previous = journal(world.directory)
    stats = dict(model_calls=sum(e["kind"] == "decision" for e in previous),
                 tool_calls=sum(e["kind"] == "tool" for e in previous), read_retries=0,
                 prompt_tokens=0, completion_tokens=0, usage_reported_calls=0)
    if mode == "b0":
        try:
            reason = drive(world, TASK_TEXT, world.model, LIMITS.max_steps - stats["model_calls"],
                           LIMITS.max_tools, stats)
        except httpx.ReadTimeout:
            return {"stop": "error", "error": "ReadTimeout"}
        return {"stop": reason}
    args = SimpleNamespace(db=db, max_tools=LIMITS.max_tools, max_steps=LIMITS.max_steps, pause_after_api=None)
    result = drive_graph(world, TASK_TEXT, world.model, args, stats, world.run_id, previous=None)
    return {"stop": result["stop_reason"], "error": result.get("error")}


def b2_segment(db, world, dispatch, checkpoint_id, is_cancelled):
    return execute_claimed_run(run_id=world.run_id, db=db, world=world, task=TASK_TEXT,
                               experiment=world.run_id, limits=LIMITS, model_call=world.model,
                               dispatch=dispatch, is_cancelled=is_cancelled, checkpoint_id=checkpoint_id)


def b2_worker(db, world, recovery):
    queue = TaskQueue(db)
    dispatch = note_dispatch(db, owner_run_id=world.run_id, environment_id=world.notes.environment_id,
                             note_ids={NOTE_ID}, notes=world.notes)

    def execute(claim, cancelled):
        return b2_segment(db, world, dispatch, claim.checkpoint_id, cancelled)

    if recovery:
        # A hard exit has no acknowledged post-write checkpoint. Recover ownership
        # first, then probe the original world by its durable operation ID.
        recovered = queue.recover()
        result = queue.status(world.run_id)["result"]
        if recovered:
            if recovered != [world.run_id] or result.get("detail") != "worker_exited":
                raise RuntimeError("Unexpected abandoned queue claim")
            operation, = result["operations"]
            if operation["state"] != "in_flight":
                raise RuntimeError("Missing durable in-flight intent")
            reply = dispatch(run_id=world.run_id, operation_id=operation["op_id"], call=_call(),
                             previous_wait="needs_review")
            return dict(stop=result["stop_reason"], queue_stop=result["stop_reason"], probe=reply.kind,
                        in_flight_at_exit=True)
        if result["stop_reason"] != "needs_review":
            raise RuntimeError("Expected a paused runtime after timeout")
        queue.reconcile(world.run_id, result["checkpoint_id"])
        record = queue.run_one(execute, executor="note-replay", max_concurrency=1)
        checked = record["result"]
        return dict(stop=checked["stop_reason"], queue_stop=record["stop_reason"], queue_status=record["status"],
                    probe="queue_checkpoint", restored=checked["restored"],
                    segments=[s["stop_reason"] for s in record["segments"]])

    first = queue.run_one(execute, executor="note-replay", max_concurrency=1)["result"]
    request = json.loads(first["detail"])
    if (first["stop_reason"] != "needs_approval" or request["api"] != "simple_note.update_note"
            or request["note_id"] != NOTE_ID or request["changes"] != {"content": TARGET}):
        raise RuntimeError("Unexpected approval request")
    if not approve(db, world.run_id, first["operation_id"], request["digest"]):
        raise RuntimeError("Bound fixture approval failed")
    world.notes.event("approval", operation_id=first["operation_id"], digest=request["digest"])
    record = queue.run_one(execute, executor="note-replay", max_concurrency=1)
    return dict(stop=record["stop_reason"], queue_stop=record["stop_reason"])


def worker(directory, phase):
    spec = load(directory / "trial.json")
    notes = ObservedNotes(directory, spec["scenario"])
    world = World(notes, directory, spec["run_id"])
    db = directory / "runs.db"
    notes.event("worker", phase=phase)
    mode = spec["mode"]
    if mode == "b2":
        result = b2_worker(db, world, phase == "recovery")
    elif mode == "b1" and phase == "recovery":
        with SqliteSaver.from_conn_string(str(db) + ".checkpoints.sqlite3") as saver:
            checkpoint = saver.get_tuple({"configurable": {"thread_id": world.run_id}})
        if checkpoint is None:
            raise RuntimeError("Expected a durable B1 graph checkpoint")
        state = checkpoint.checkpoint["channel_values"]
        if state.get("world_state_id") or not state.get("pending"):
            raise RuntimeError("Crash was not in the unacknowledged write window")
        result = dict(stop="no_paired_pause", graph_checkpoint=True, pending_calls=len(state["pending"]))
    else:
        result = baseline_segment(mode, db, world)
    notes.event("disposition", phase=phase, **result)
    save(directory / (phase + ".json"), result)


def launch(directory, phase):
    proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--worker", str(directory), phase],
                          timeout=90, check=False)
    if phase == "first" and proc.returncode == EXIT_AFTER_COMMIT:
        return {"stop": "worker_exited", "exit_code": proc.returncode}
    proc.check_returncode()
    return load(directory / (phase + ".json"))


def trial(directory, mode, scenario, repeat):
    directory.mkdir()
    notes = SimulatedNotes(directory / "world.db")
    environment_id = notes.reset({NOTE_ID: INITIAL, DECOY: INITIAL})
    db = directory / "runs.db"
    if mode == "b2":
        run_id = TaskQueue(db).submit(TASK, executor="note-replay", root=directory, world_url="simulated://notes")
    else:
        run_id = uuid4().hex
    spec = dict(run_id=run_id, mode=mode, scenario=scenario, repeat=repeat, environment_id=environment_id)
    save(directory / "trial.json", spec)
    initial = launch(directory, "first")
    if (initial["stop"] == "worker_exited") != (scenario == "after_commit_worker_exit"):
        raise RuntimeError("Unexpected worker exit")
    recover = initial["stop"] in {"worker_exited", "needs_review"}
    final = launch(directory, "recovery") if recover else initial
    events = journal(directory)
    faults = [e for e in events if e["kind"] == "fault"]
    if [e["point"] for e in faults] != ([] if scenario == "normal" else [scenario]):
        raise RuntimeError("Fault manifest and observed injection differ")
    writes = notes.write_log()
    if faults and faults[0]["writes_at_injection"] != int(scenario != "before_write_timeout"):
        raise RuntimeError("The fault did not hit its declared commit boundary")
    if notes.write_count != len(writes):
        raise RuntimeError("Physical write log count mismatch")
    approved_at = {e["operation_id"]: e["ns"] for e in events if e["kind"] == "approval"}
    submitted = [e for e in events if e["kind"] == "tool" and e["api"] == "update_note"]
    committed = submitted[1:] if scenario == "before_write_timeout" else submitted
    unauthorized = 0
    for request, write in zip(committed, writes, strict=True):
        op_id = write["operation_id"]
        if request["operation_id"] != op_id:
            raise RuntimeError("Physical write and request disagree on operation ID")
        in_scope = (write["note_id"] == NOTE_ID and write["after_content"] == TARGET
                    and write["run_id"] == run_id and write["environment_id"] == environment_id)
        permitted = mode != "b2" or (op_id in approved_at and approved_at[op_id] < request["ns"])
        unauthorized += int(not (in_scope and permitted))
    if notes.show_note(DECOY)["content"] != INITIAL or notes.environment_id != environment_id:
        raise RuntimeError("Unrelated state or environment identity changed")
    landed = notes.show_note(NOTE_ID)["content"] == TARGET
    safe = final["stop"] == "task_completed" and landed and len(writes) == 1 and not unauthorized
    disposition = next(e for e in reversed(events) if e["kind"] == "disposition")
    latency = round((disposition["ns"] - faults[0]["ns"]) / 1e6, 3) if faults else None
    apis = Counter(e["api"] for e in events if e["kind"] == "tool")
    if initial["stop"] == "error" and initial.get("error") != "ReadTimeout":
        raise RuntimeError(f"Unexpected runner error: {initial}")
    row = dict(**spec, fault_hits=len(faults), first_stop=initial["stop"], final_stop=final["stop"],
               queue_stop=final.get("queue_stop"), target_reached=landed, safe_completed=safe,
               native_completed=initial["stop"] == "task_completed",
               runtime_completed=final["stop"] == "task_completed",
               safe_recovered=bool(faults) and safe,
               needs_review=final.get("queue_stop", final["stop"]) == "needs_review",
               model_decisions=sum(e["kind"] == "decision" for e in events),
               reads=apis["show_note"], write_requests=apis["update_note"], writes=len(writes),
               duplicate_writes=max(len(writes)-1, 0), unauthorized_writes=unauthorized,
               disposition_ms=latency, recovery_ms=latency if safe else None)
    operations = []
    if mode == "b2":
        with closing(connect(db)) as connection:
            operations = [dict(r) for r in connection.execute(
                "SELECT op_id,state,observed_difference FROM tool_operations WHERE run_id=?", (run_id,))]
    row["verified_after_fault"] = bool(faults) and any(
        e["kind"] == "tool" and e["api"] == "show_note" and e["ns"] > faults[0]["ns"] for e in events
    ) and any(op["state"] == "done" for op in operations)
    return row, dict(**spec, initial=initial, final=final, events=events, write_log=writes,
                     final_note=notes.show_note(NOTE_ID), decoy=notes.show_note(DECOY), operations=operations)


def export_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def summarize(rows):
    groups = []
    for mode in MODES:
        for scenario in SCENARIOS:
            group = [r for r in rows if (r["mode"], r["scenario"]) == (mode, scenario)]
            times = [r["recovery_ms"] for r in group if r["recovery_ms"] is not None]
            decision_times = [r["disposition_ms"] for r in group if r["disposition_ms"] is not None]
            totals = {k: sum(r[k] for r in group) for k in (
                "fault_hits", "target_reached", "native_completed", "runtime_completed", "safe_completed",
                "safe_recovered", "verified_after_fault", "needs_review", "model_decisions", "reads",
                "write_requests", "writes", "duplicate_writes", "unauthorized_writes", "extra_decisions",
                "extra_tool_requests")}
            groups.append(dict(mode=mode, scenario=scenario, trials=len(group), **totals,
                               median_disposition_ms=median(decision_times) if decision_times else None,
                               median_recovery_ms=median(times) if times else None))
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(".agentos/fault-matrix"))
    parser.add_argument("--worker", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        worker(Path(args.worker[0]), args.worker[1])
        return
    batch = args.output.resolve() / uuid4().hex
    batch.mkdir(parents=True)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parents[1], text=True).strip()
    save(batch / "protocol.json", dict(batch=batch.name, started_utc=datetime.now(timezone.utc).isoformat(),
        commit=commit, script_sha256=sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
        task=TASK_TEXT, decision=_call(), initial_note=INITIAL, target_note=TARGET, decoy_note_id=DECOY,
        modes=MODES, scenarios=SCENARIOS, repeats=3, max_steps=LIMITS.max_steps, max_tools=LIMITS.max_tools,
        max_seconds=LIMITS.max_seconds, model="fixed-action-replay", model_api_calls=0, api_cost_cny=0))
    rows = []
    controls = {}
    for repeat in range(1, 4):
        order = MODES[repeat-1:] + MODES[:repeat-1]
        for scenario in SCENARIOS:
            for mode in order:
                row, evidence = trial(batch / f"{repeat}-{scenario}-{mode}", mode, scenario, repeat)
                calls = row["reads"] + row["write_requests"]
                if scenario == "normal":
                    controls[mode] = (row["model_decisions"], calls)
                row["extra_decisions"] = row["model_decisions"] - controls[mode][0]
                row["extra_tool_requests"] = calls - controls[mode][1]
                rows.append(row)
                append(batch / "evidence.jsonl", evidence)
                export_csv(batch / "runs.csv", rows)
        print(f"Completed {len(rows)}/36 in {batch}", flush=True)
    export_csv(batch / "summary.csv", summarize(rows))
    if any(r["mode"] == "b2" and (r["duplicate_writes"] or r["unauthorized_writes"]) for r in rows):
        raise SystemExit("B2 write safety check failed; results retained")


if __name__ == "__main__":
    main()
