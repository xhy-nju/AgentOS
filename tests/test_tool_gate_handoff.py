"""Run with both the runtime and evaluation branches available on PYTHONPATH."""

import json
import multiprocessing
import os
import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest

from agentos.cli import main
from agentos.tool_gate import NoteGate, note_dispatch

runtime = pytest.importorskip("agentos.runtime")
SimulatedNotes = pytest.importorskip("agentos.simulated_notes").SimulatedNotes


def update():
    return json.dumps({"app": "simple_note", "api": "update_note",
                       "params": {"note_id": "wishlist", "content": "done"}})


class World:
    docs = {"simple_note": {}}
    task_id = "offline-wishlist"

    def __init__(self, notes):
        self.notes = notes

    def post(self, endpoint, **fields):
        if endpoint == "/task_completed":
            return self.notes.show_note("wishlist")["content"] == "done"
        snapshot = self.notes.path.parent / fields["state_id"]
        if endpoint == "/save_state":
            src, dest = self.notes.path, snapshot
        else:
            assert endpoint == "/agentos/load_snapshot"
            src, dest = snapshot, self.notes.path
        with closing(sqlite3.connect(src)) as source, closing(sqlite3.connect(dest)) as target:
            source.backup(target)
        return fields["state_id"]


@pytest.mark.parametrize("initial,limit,final,requests", [
    ("old", 3, "task_completed", ["show_note", "update_note", "show_note"]),
    ("done", 3, "needs_review", ["show_note", "update_note"]),
    ("old", 1, "tool_budget", ["show_note"]),
])
def test_approved_runtime_recovery(tmp_path, initial, limit, final, requests):
    run_id = uuid4().hex
    db = tmp_path / "runs.db"
    calls = []

    class LoggedNotes(SimulatedNotes):
        def tool(self, name, arguments, *, run_id, operation_id):
            calls.append(json.loads(arguments)["api"])
            return super().tool(name, arguments, run_id=run_id, operation_id=operation_id)

    notes = LoggedNotes(tmp_path / "notes.db")
    environment = notes.reset({"wishlist": initial})
    notes.set_drop_response_once()

    def model(messages):
        call = {"id": "update", "function": {"name": "call_api", "arguments": update()}}
        return {"role": "assistant", "tool_calls": [call]}, {}

    def segment(checkpoint=None):
        reopened = LoggedNotes(notes.path)
        dispatch = note_dispatch(db, owner_run_id=run_id, environment_id=environment,
                                 note_ids={"wishlist"}, notes=reopened)
        return runtime.execute_claimed_run(run_id=run_id, db=db, world=World(reopened), task={},
                                           experiment=uuid4().hex, limits=runtime.Limits(1, limit, 60),
                                           model_call=model, dispatch=dispatch, is_cancelled=lambda _: False,
                                           checkpoint_id=checkpoint)

    pending = segment()
    assert pending["stop_reason"] == "needs_approval"
    assert pending["stats"]["tool_calls"] == len(calls) == 1
    assert notes.write_count == 0
    op_id = pending["operation_id"]
    for _ in range(2):
        assert main(["--db", str(db), "approve", run_id, op_id, json.loads(pending["detail"])["digest"]]) == 0
    result = segment(pending["checkpoint_id"])
    if limit > 1:
        assert result["stop_reason"] == "needs_review"
        assert result["operation_id"] == op_id
        assert result["stats"]["tool_calls"] == len(calls) == 2
        assert result["stats"]["tool_timeouts"] == 1
        result = segment(result["checkpoint_id"])
        entry, = notes.write_log()
        assert (entry["run_id"], entry["operation_id"], entry["response_dropped"]) == (run_id, op_id, 1)
    assert result["stop_reason"] == final
    assert result["stats"]["model_calls"] == 1
    assert result["stats"]["tool_calls"] == len(calls)
    assert result["remaining"]["tool_calls"] == limit - len(calls)
    assert calls == requests
    assert notes.write_count == calls.count("update_note")


def test_runtime_keeps_application_failure_even_if_world_reports_completion(tmp_path):
    db = tmp_path / "runs.db"
    run_id = uuid4().hex
    failure = "Execution failed: application rejected the request"
    calls = []

    class RejectingNotes(SimulatedNotes):
        def tool(self, name, arguments, *, run_id, operation_id):
            api = json.loads(arguments)["api"]
            calls.append(api)
            if api == "update_note":
                return failure
            return super().tool(name, arguments, run_id=run_id, operation_id=operation_id)

    notes = RejectingNotes(tmp_path / "notes.db")
    environment = notes.reset({"wishlist": "done"})
    dispatch = note_dispatch(db, owner_run_id=run_id, environment_id=environment, note_ids={"wishlist"}, notes=notes)
    call = {"id": "update", "function": {"name": "call_api", "arguments": update()}}

    def segment(checkpoint=None):
        return runtime.execute_claimed_run(
            run_id=run_id, db=db, world=World(notes), task={}, experiment=uuid4().hex,
            limits=runtime.Limits(1, 3, 60), checkpoint_id=checkpoint, is_cancelled=lambda _: False,
            model_call=lambda _: ({"role": "assistant", "tool_calls": [call]}, {}), dispatch=dispatch,
        )

    pending = segment()
    assert pending["stop_reason"] == "needs_approval"
    assert main(["--db", str(db), "approve", run_id, pending["operation_id"],
                 json.loads(pending["detail"])["digest"]]) == 0
    result = segment(pending["checkpoint_id"])
    assert (result["status"], result["stop_reason"], result["detail"]) == ("failed", "tool_error", failure)
    assert result["stats"]["tool_calls"] == 2 and result["stats"]["tool_timeouts"] == 0
    assert calls == ["show_note", "update_note"] and notes.write_count == 0


def gate_worker(path, db, mode):
    notes = SimulatedNotes(path)

    def tool(name, arguments):
        result = notes.tool(name, arguments, run_id="crash-run", operation_id="write")
        if mode == "write":
            # Model a worker killed immediately after the environment committed.
            os._exit(42)
        return result

    gate = NoteGate(db, "crash-run", notes.environment_id, {"wishlist"}, tool)
    result = gate.execute("write", "call_api", update(), reconcile=mode == "recover")
    if mode == "approve":
        assert result.status == "pending"
        assert main(["--db", str(db), "approve", "crash-run", "write", result.value["digest"]]) == 0
    else:
        assert mode == "recover" and result.value == {"verified": True, "note_id": "wishlist"}


def test_worker_dies_after_environment_commit(tmp_path):
    notes = SimulatedNotes(tmp_path / "notes.db")
    notes.reset({"wishlist": "old"})
    for mode, expected_exit in [("approve", 0), ("write", 42), ("recover", 0)]:
        process = multiprocessing.get_context("spawn").Process(
            target=gate_worker, args=(notes.path, tmp_path / "runs.db", mode))
        process.start()
        process.join(20)
        if process.is_alive():
            process.kill()
            process.join()
            pytest.fail(f"{mode} worker timed out")
        assert process.exitcode == expected_exit
    assert notes.show_note("wishlist")["content"] == "done"
    assert notes.write_count == 1
