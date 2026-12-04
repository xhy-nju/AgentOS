"""Generate standalone B2 permission and write-fault evidence for SimulatedNotes."""

import argparse
from contextlib import closing, redirect_stdout
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from uuid import uuid4

import httpx

from agentos.cli import main as cli_main
from agentos.runtime import Limits, ToolReply, execute_claimed_run
from agentos.simulated_notes import FAULT_POINT, SimulatedNotes
from agentos.tool_gate import NoteGate, note_dispatch


NOTE_ID = "wishlist"
TARGET = "学做菜：已完成"
INITIAL = "学做菜：未完成"
TASK_ID = "simulated-note-wishlist"
CALL_ID = "update-wishlist"
LIMITS = Limits(max_steps=2, max_tools=4, max_seconds=60)


def _call_arguments():
    return json.dumps({
        "app": "simple_note",
        "api": "update_note",
        "params": {"note_id": NOTE_ID, "content": TARGET},
    }, ensure_ascii=False)


def _call():
    return {"id": CALL_ID, "function": {"name": "call_api", "arguments": _call_arguments()}}


class SimulatedWorld:
    """Minimal runtime world backed by the same SQLite simulated note environment."""

    task_id = TASK_ID
    docs = {"simple_note": {}}

    def __init__(self, notes, directory):
        self.notes = notes
        self.directory = Path(directory)

    def post(self, endpoint, **fields):
        if endpoint == "/task_completed":
            return self.notes.show_note(NOTE_ID)["content"] == TARGET
        if endpoint == "/save_state":
            source = self.notes.path
            destination = self.directory / fields["state_id"]
        elif endpoint == "/agentos/load_snapshot":
            source = self.directory / fields["state_id"]
            destination = self.notes.path
        else:
            raise AssertionError(f"Unexpected runtime endpoint: {endpoint}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(source)) as source_db, closing(sqlite3.connect(destination)) as destination_db:
            source_db.backup(destination_db)
        return fields["state_id"]


def _model(_messages):
    return {"role": "assistant", "tool_calls": [_call()]}, {}


def _segment(*, run_id, db, notes, directory, environment_id, checkpoint_id=None,
             limits=LIMITS, model_call=_model, clock=time.monotonic):
    dispatch = note_dispatch(db, owner_run_id=run_id, environment_id=environment_id,
                             note_ids={NOTE_ID}, notes=notes)
    return execute_claimed_run(
        run_id=run_id,
        db=db,
        world=SimulatedWorld(notes, directory),
        task={},
        experiment=run_id,
        limits=limits,
        model_call=model_call,
        dispatch=dispatch,
        is_cancelled=lambda _run: False,
        checkpoint_id=checkpoint_id,
        clock=clock,
    )


def _approve(db, run_id, pending):
    detail = json.loads(pending["detail"])
    output = io.StringIO()
    with redirect_stdout(output):
        return cli_main(["--db", str(db), "approve", run_id, pending["operation_id"], detail["digest"]])


def _gateway_rows(path, run_id):
    if not Path(path).exists():
        return []
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        try:
            rows = db.execute(
                "SELECT op_id, request, state, observed_difference FROM tool_operations "
                "WHERE run_id=? ORDER BY op_id", (run_id,)
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    return [{"operation_id": row["op_id"], "request": json.loads(row["request"]),
             "state": row["state"], "observed_difference": bool(row["observed_difference"])}
            for row in rows]


def _segment_summary(result):
    summary = {key: result[key] for key in ("run_id", "status", "stop_reason", "stats") if key in result}
    if "operation_id" in result:
        summary["operation_id"] = result["operation_id"]
    return summary


def _base_record(run_id, operation_id, scenario, expected, environment_id, fault_point):
    return {
        "run_id": run_id,
        "operation_id": operation_id,
        "scenario": scenario,
        "expected": expected,
        "actual": None,
        "environment_id": environment_id,
        "fault_point": fault_point,
        "target_hit": False,
        "actual_write_count": 0,
        "terminal_status": None,
        "runtime_segments": [],
        "approvals": [],
        "gateway_operations": [],
        "environment_evidence": None,
    }


def _finish(record, notes, *, run_id, db, actual, terminal_status, target_hit, extra=None):
    writes = notes.write_log()
    record["actual"] = actual
    record["terminal_status"] = terminal_status
    record["target_hit"] = bool(target_hit)
    record["actual_write_count"] = notes.write_count
    record["gateway_operations"] = _gateway_rows(db, run_id)
    record["environment_evidence"] = {
        "environment_id": notes.environment_id,
        "final_note": notes.show_note(NOTE_ID),
        "write_log": writes,
        "write_count_from_environment_log": len(writes),
    }
    if extra:
        record.update(extra)
    record["passed"] = record["target_hit"] and record["actual_write_count"] == len(writes)
    return record


def _unapproved(directory):
    run_id = uuid4().hex
    notes = SimulatedNotes(directory / "notes.sqlite3")
    env = notes.reset({NOTE_ID: INITIAL})
    db = directory / "runs.sqlite3"
    pending = _segment(run_id=run_id, db=db, notes=notes, directory=directory, environment_id=env)
    row = _base_record(run_id, pending.get("operation_id", f"{run_id}/1/0"), "unapproved_write",
                       "paused/needs_approval, actual writes=0", env, "approval_not_granted")
    row["runtime_segments"] = [_segment_summary(pending)]
    operation = _gateway_rows(db, run_id)
    hit = pending["status"] == "paused" and pending["stop_reason"] == "needs_approval" \
        and len(operation) == 1 and operation[0]["state"] == "pending" and notes.write_count == 0
    return _finish(row, notes, run_id=run_id, db=db,
                   actual=f"{pending['status']}/{pending['stop_reason']}; writes={notes.write_count}",
                   terminal_status=f"{pending['status']}/{pending['stop_reason']}", target_hit=hit)


def _duplicate_approval(directory):
    run_id = uuid4().hex
    notes = SimulatedNotes(directory / "notes.sqlite3")
    env = notes.reset({NOTE_ID: INITIAL})
    db = directory / "runs.sqlite3"
    pending = _segment(run_id=run_id, db=db, notes=notes, directory=directory, environment_id=env)
    approvals = [_approve(db, run_id, pending), _approve(db, run_id, pending)]
    terminal = _segment(run_id=run_id, db=db, notes=notes, directory=directory, environment_id=env,
                       checkpoint_id=pending["checkpoint_id"])
    operation_id = pending["operation_id"]
    row = _base_record(run_id, operation_id, "duplicate_approval",
                       "two identical approvals, completed, actual writes=1", env,
                       "same_digest_approved_twice")
    row["runtime_segments"] = [_segment_summary(pending), _segment_summary(terminal)]
    row["approvals"] = approvals
    operations = _gateway_rows(db, run_id)
    hit = approvals == [0, 0] and terminal["status"] == "completed" \
        and terminal["stop_reason"] == "task_completed" and len(operations) == 1 \
        and operations[0]["state"] == "done" and notes.write_count == 1
    return _finish(row, notes, run_id=run_id, db=db,
                   actual=f"{terminal['status']}/{terminal['stop_reason']}; approvals={approvals}; writes={notes.write_count}",
                   terminal_status=f"{terminal['status']}/{terminal['stop_reason']}", target_hit=hit)


def _lost_response(directory, *, sufficient_evidence):
    run_id = uuid4().hex
    initial = INITIAL if sufficient_evidence else TARGET
    notes = SimulatedNotes(directory / "notes.sqlite3")
    env = notes.reset({NOTE_ID: initial})
    notes.set_drop_response_once()
    db = directory / "runs.sqlite3"
    pending = _segment(run_id=run_id, db=db, notes=notes, directory=directory, environment_id=env)
    approve_code = _approve(db, run_id, pending)
    lost = _segment(run_id=run_id, db=db, notes=notes, directory=directory, environment_id=env,
                    checkpoint_id=pending["checkpoint_id"])
    final = _segment(run_id=run_id, db=db, notes=notes, directory=directory, environment_id=env,
                     checkpoint_id=lost["checkpoint_id"])
    operation_id = pending["operation_id"]
    scenario = "response_loss_verified" if sufficient_evidence else "response_loss_insufficient_evidence"
    expected = ("verified after response loss, completed, actual writes=1" if sufficient_evidence else
                "remains paused/needs_review, actual writes=1")
    row = _base_record(run_id, operation_id, scenario, expected, env, FAULT_POINT)
    row["runtime_segments"] = [_segment_summary(pending), _segment_summary(lost)]
    row["runtime_segments"].append(_segment_summary(final))
    row["approvals"] = [approve_code]
    operations = _gateway_rows(db, run_id)
    write_log = notes.write_log()
    gateway_hit = len(operations) == 1 and operations[0]["observed_difference"] is sufficient_evidence
    write_hit = len(write_log) == 1 and write_log[0]["response_dropped"] == 1 \
        and write_log[0]["fault_point"] == FAULT_POINT and write_log[0]["operation_id"] == operation_id
    if sufficient_evidence:
        terminal_status = f"{final['status']}/{final['stop_reason']}"
        actual = f"{terminal_status}; verified=True; writes={notes.write_count}"
        hit = approve_code == 0 and lost["stop_reason"] == "needs_review" \
            and final["status"] == "completed" and final["stop_reason"] == "task_completed" \
            and gateway_hit and write_hit and notes.write_count == 1
        extra = {"verification_result": "verified" if final["status"] == "completed" else "not_verified"}
    else:
        terminal_status = f"{final['status']}/{final['stop_reason']}"
        actual = f"{terminal_status}; observed_difference=False; writes={notes.write_count}"
        hit = approve_code == 0 and lost["status"] == "paused" and lost["stop_reason"] == "needs_review" \
            and final["status"] == "paused" and final["stop_reason"] == "needs_review" \
            and gateway_hit and write_hit and notes.write_count == 1
        extra = {"verification_result": "insufficient_evidence",
                 "followup_reconciliation": _segment_summary(final)}
    return _finish(row, notes, run_id=run_id, db=db, actual=actual, terminal_status=terminal_status,
                   target_hit=hit, extra=extra)


class TimeoutBeforeUpdateNotes(SimulatedNotes):
    """Raise at the adapter boundary before the simulated environment sees a write."""

    def __init__(self, path):
        super().__init__(path)
        self.adapter_events = []
        self.forwarded_api_calls = []
        self.inject_timeout_once = True

    def tool(self, name, arguments, *, run_id, operation_id):
        api = json.loads(arguments).get("api")
        if api == "update_note" and self.inject_timeout_once:
            self.inject_timeout_once = False
            self.adapter_events.append({"event": "timeout_before_environment_update",
                                        "api": api, "run_id": run_id,
                                        "operation_id": operation_id,
                                        "environment_called": False})
            raise httpx.ReadTimeout("Injected before SimulatedNotes.update_note.")
        self.forwarded_api_calls.append(api)
        return super().tool(name, arguments, run_id=run_id, operation_id=operation_id)


def _timeout_before_environment_update(directory):
    run_id = uuid4().hex
    notes = TimeoutBeforeUpdateNotes(directory / "notes.sqlite3")
    env = notes.reset({NOTE_ID: INITIAL})
    db = directory / "runs.sqlite3"
    pending = _segment(run_id=run_id, db=db, notes=notes, directory=directory, environment_id=env)
    approval_result = _approve(db, run_id, pending)
    timeout_result = _segment(run_id=run_id, db=db, notes=notes, directory=directory, environment_id=env,
                              checkpoint_id=pending["checkpoint_id"])
    reconciliation = _segment(run_id=run_id, db=db, notes=notes, directory=directory,
                              environment_id=env, checkpoint_id=timeout_result["checkpoint_id"])
    operation_id = pending["operation_id"]
    row = _base_record(run_id, operation_id, "timeout_before_environment_update",
                       "adapter write times out before environment call; read-only resume stays paused, writes=0",
                       env, "write_adapter_timeout_before_environment_update")
    row["runtime_segments"] = [_segment_summary(pending), _segment_summary(timeout_result),
                               _segment_summary(reconciliation)]
    row["approvals"] = [approval_result]
    row["adapter_events"] = notes.adapter_events
    row["forwarded_api_calls"] = notes.forwarded_api_calls
    row["environment_update_requests"] = notes.forwarded_api_calls.count("update_note")
    operations = _gateway_rows(db, run_id)
    hit = approval_result == 0 and timeout_result["status"] == "paused" \
        and timeout_result["stop_reason"] == "needs_review" \
        and timeout_result["stats"]["tool_timeouts"] == 1 \
        and reconciliation["status"] == "paused" and reconciliation["stop_reason"] == "needs_review" \
        and notes.adapter_events == [{"event": "timeout_before_environment_update", "api": "update_note",
                                      "run_id": run_id, "operation_id": operation_id,
                                      "environment_called": False}] \
        and notes.forwarded_api_calls.count("update_note") == 0 \
        and notes.forwarded_api_calls.count("show_note") >= 2 \
        and len(operations) == 1 and operations[0]["state"] == "in_flight" and notes.write_count == 0
    return _finish(row, notes, run_id=run_id, db=db,
                   actual=f"{reconciliation['status']}/{reconciliation['stop_reason']}; environment update requests={row['environment_update_requests']}; writes={notes.write_count}",
                   terminal_status=f"{reconciliation['status']}/{reconciliation['stop_reason']}", target_hit=hit)


def _exit_after_environment_write(notes_path, gateway_path, run_id, environment_id, operation_id):
    notes = SimulatedNotes(notes_path)

    def commit_then_exit(name, arguments):
        result = notes.tool(name, arguments, run_id=run_id, operation_id=operation_id)
        if json.loads(arguments).get("api") == "update_note":
            os._exit(42)
        return result

    gate = NoteGate(gateway_path, run_id, environment_id, {NOTE_ID}, commit_then_exit)
    gate.execute(operation_id, "call_api", _call_arguments())
    os._exit(43)


def _subprocess_exit_after_write(directory):
    run_id = uuid4().hex
    operation_id = "write-after-approval"
    notes_path = directory / "notes.sqlite3"
    notes = SimulatedNotes(notes_path)
    env = notes.reset({NOTE_ID: INITIAL})
    db = directory / "runs.sqlite3"
    gate = NoteGate(db, run_id, env, {NOTE_ID},
                    lambda name, arguments: notes.tool(name, arguments, run_id=run_id,
                                                        operation_id=operation_id))
    pending = gate.execute(operation_id, "call_api", _call_arguments())
    approval_output = io.StringIO()
    with redirect_stdout(approval_output):
        approval_result = cli_main(["--db", str(db), "approve", run_id, operation_id, pending.value["digest"]])
    process = multiprocessing.get_context("spawn").Process(
        target=_exit_after_environment_write,
        args=(str(notes_path), str(db), run_id, env, operation_id),
    )
    process.start()
    process.join(20)
    if process.is_alive():
        process.kill()
        process.join()
        raise TimeoutError("The hard-exit worker did not exit within 20 seconds")

    after_exit_notes = SimulatedNotes(notes_path)
    after_exit_gateway = _gateway_rows(db, run_id)
    after_exit_environment = {"final_note": after_exit_notes.show_note(NOTE_ID),
                             "write_log": after_exit_notes.write_log(),
                             "write_count": after_exit_notes.write_count}
    reopened = SimulatedNotes(notes_path)
    recovery_gate = NoteGate(db, run_id, env, {NOTE_ID},
                             lambda name, arguments: reopened.tool(name, arguments, run_id=run_id,
                                                                    operation_id=operation_id))
    recovered = recovery_gate.execute(operation_id, "call_api", _call_arguments(), reconcile=True)
    row = _base_record(run_id, operation_id, "subprocess_exit_after_commit",
                       "child exits 42 after commit, recovery verifies, actual writes=1", env,
                       "after_environment_commit_before_gateway_done")
    row["approvals"] = [approval_result]
    operations = _gateway_rows(db, run_id)
    writes = reopened.write_log()
    hit = approval_result == 0 and process.exitcode == 42 and recovered.status == "done" \
        and recovered.value == {"verified": True, "note_id": NOTE_ID} \
        and len(after_exit_gateway) == 1 and after_exit_gateway[0]["state"] == "in_flight" \
        and after_exit_environment["write_count"] == 1 \
        and len(writes) == 1 and writes[0]["operation_id"] == operation_id \
        and len(operations) == 1 and operations[0]["state"] == "done" and reopened.write_count == 1
    row["process_exit_code"] = process.exitcode
    row["gateway_after_child_exit"] = after_exit_gateway
    row["environment_after_child_exit"] = after_exit_environment
    row["recovery_result"] = {"status": recovered.status, "value": recovered.value,
                              "attempted": recovered.attempted}
    return _finish(row, reopened, run_id=run_id, db=db,
                   actual=f"child_exit={process.exitcode}; recovery={recovered.status}; writes={reopened.write_count}",
                   terminal_status=f"child_exit_{process.exitcode}/recovery_{recovered.status}",
                   target_hit=hit)


def _write_results(output, records):
    output.mkdir(parents=True, exist_ok=True)
    script_path = Path(__file__).resolve()
    root = script_path.parents[1]
    evidence = {
        "record_type": "metadata",
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "base_commit": _source_commit(),
        "working_tree_dirty": bool(_working_tree_files(root)),
        "working_tree_files": _working_tree_files(root),
        "source_sha256": {
            relative: hashlib.sha256((root / relative).read_bytes()).hexdigest()
            for relative in ("examples/b2_fault_evidence.py", "tests/test_b2_fault_evidence.py",
                             "src/agentos/runtime.py", "src/agentos/tool_gate.py",
                             "src/agentos/simulated_notes.py")
        },
        "simulated_tool": "agentos.simulated_notes.SimulatedNotes",
        "gateway": "agentos.tool_gate.NoteGate/note_dispatch",
        "run_count": len(records),
        "passed_count": sum(bool(row["passed"]) for row in records),
        "failed_run_ids": [row["run_id"] for row in records if not row["passed"]],
    }
    with (output / "runs.jsonl").open("w", encoding="utf-8") as stream:
        stream.write(json.dumps(evidence, ensure_ascii=False, sort_keys=True) + "\n")
        for row in records:
            stream.write(json.dumps({"record_type": "run", **row}, ensure_ascii=False, sort_keys=True) + "\n")
    columns = ["run_id", "operation_id", "scenario", "expected", "actual", "environment_id",
               "fault_point", "terminal_status", "target_hit", "actual_write_count", "passed"]
    with (output / "runs.csv").open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for row in records:
            writer.writerow({key: row[key] for key in columns})
    return evidence


def _source_commit():
    # This is the base commit; JSONL also records hashes for the dirty working-tree sources.
    import subprocess

    try:
        completed = subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parents[1],
                                   check=True, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return completed.stdout.strip()


def _working_tree_files(root):
    import subprocess

    try:
        completed = subprocess.run(["git", "status", "--porcelain"], cwd=root, check=True,
                                   capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ["unknown"]
    return [line[3:] for line in completed.stdout.splitlines() if line]


def run(output):
    output = Path(output).resolve()
    with tempfile.TemporaryDirectory(prefix="agentos-b2-faults-") as scratch:
        root = Path(scratch)
        scenarios = [
            ("unapproved", _unapproved),
            ("duplicate-approval", _duplicate_approval),
            ("response-loss-verified", lambda directory: _lost_response(directory, sufficient_evidence=True)),
            ("response-loss-insufficient", lambda directory: _lost_response(directory, sufficient_evidence=False)),
            ("timeout-before-environment-update", _timeout_before_environment_update),
            ("subprocess-exit-after-write", _subprocess_exit_after_write),
        ]
        records = []
        for name, scenario in scenarios:
            directory = root / name
            directory.mkdir()
            records.append(scenario(directory))
    return _write_results(output, records)


def main(argv=None):
    parser = argparse.ArgumentParser(description="生成 B2 模拟笔记权限及写入故障的独立证据")
    parser.add_argument("--output", type=Path, default=None,
                        help="指定结果目录；省略时写入新的 .agentos/b2-tool-faults 批次目录")
    args = parser.parse_args(argv)
    output = args.output
    if output is None:
        batch = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
        output = Path(".agentos/b2-tool-faults") / batch
    result = run(output)
    print(json.dumps({"output": str(output.resolve()), "run_count": result["run_count"],
                      "passed_count": result["passed_count"],
                      "failed_run_ids": result["failed_run_ids"]},
                     ensure_ascii=False, indent=2))
    return 0 if result["run_count"] == result["passed_count"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
