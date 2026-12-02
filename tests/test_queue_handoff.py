from contextlib import closing
import json
import multiprocessing
import os
import sqlite3

import pytest

from agentos.note_replay import TASK
from agentos.queue import TaskQueue, simulate
from agentos.tool_gate import approve, connect


def submit_note(queue):
    return queue.submit(TASK, executor="note-replay", root=queue.path.parent, world_url="http://localhost:8901")


def pending(queue, claim):
    with closing(connect(queue.path)) as db:
        db.execute("INSERT INTO tool_operations (run_id, op_id, digest, request, state) VALUES (?, 'edit', 'hash', '{}', 'pending')",
                   (claim.run_id,))
    return dict(run_id=claim.run_id, task_id=claim.task_id, status="paused", stop_reason="needs_approval",
                detail=json.dumps({"digest": "hash"}), checkpoint_id="checkpoint-A", operation_id="edit")


@pytest.mark.parametrize("early", [False, True])
def test_approved_checkpoint_goes_to_back_of_queue_exactly_once(tmp_path, early):
    queue = TaskQueue(tmp_path / "runs.db")
    first, second = submit_note(queue), submit_note(queue)

    def pause(claim, _):
        result = pending(queue, claim)
        if early:
            assert approve(queue.path, first, "edit", "hash")
        return result

    def worker(callback):
        return queue.run_one(callback, max_concurrency=1, executor="note-replay")

    record = worker(pause)
    assert record["status"] == ("queued" if early else "paused")
    assert not approve(queue.path, first, "edit", "wrong")
    assert not approve(queue.path, second, "edit", "hash")
    assert approve(queue.path, first, "edit", "hash")
    order = queue.status(first)["ready_order"]
    assert approve(queue.path, first, "edit", "hash")
    assert queue.status(first)["ready_order"] == order
    assert queue.status(first)["queue_position"] == 2
    assert queue.run_one(simulate, max_concurrency=1) is None
    assert worker(simulate)["run_id"] == second

    def resume(claim, cancelled):
        assert claim.run_id == first and claim.checkpoint_id == "checkpoint-A"
        assert claim.root == str(tmp_path.resolve())
        return simulate(claim, cancelled)

    final = worker(resume)
    assert [segment["status"] for segment in final["segments"]] == ["paused", "completed"]
    assert approve(queue.path, first, "edit", "hash")
    assert worker(simulate) is None


@pytest.mark.parametrize("cancel_at", ["running", "paused", "queued"])
def test_approval_cannot_restart_cancelled_task(tmp_path, cancel_at):
    queue = TaskQueue(tmp_path / "runs.db")
    run_id = submit_note(queue)

    def execute(claim, _):
        if cancel_at == "running":
            queue.cancel(run_id)
        return pending(queue, claim)

    queue.run_one(execute, max_concurrency=1, executor="note-replay")
    if cancel_at == "queued":
        assert approve(queue.path, run_id, "edit", "hash")
    if cancel_at != "running":
        queue.cancel(run_id)
    assert not approve(queue.path, run_id, "edit", "hash")
    assert queue.status(run_id)["status"] == "cancelled"
    assert queue.claim(1, executor="note-replay") is None


def crash_during_write(path):
    queue = TaskQueue(path)
    def execute(claim, _):
        with closing(connect(path)) as db:
            db.execute("INSERT INTO tool_operations (run_id, op_id, digest, request, state) VALUES (?, 'edit', 'hash', '{}', 'in_flight')",
                       (claim.run_id,))
        os._exit(42)
    queue.run_one(execute, max_concurrency=1, executor="note-replay")


def test_crashed_worker_holds_no_slot_and_unknown_write_stays_for_review(tmp_path):
    queue = TaskQueue(tmp_path / "runs.db")
    interrupted, following = submit_note(queue), queue.submit("B")
    process = multiprocessing.get_context("spawn").Process(target=crash_during_write, args=(queue.path,))
    process.start()
    process.join(30)
    try:
        assert process.exitcode == 42
    finally:
        if process.is_alive():
            process.terminate()
            process.join()
    assert queue.run_one(simulate, max_concurrency=1)["run_id"] == following
    record = queue.status(interrupted)
    assert (record["status"], record["stop_reason"]) == ("paused", "needs_review")
    assert record["result"]["operations"] == [{"op_id": "edit", "state": "in_flight"}]
    assert queue.recover() == []
    assert not approve(queue.path, interrupted, "edit", "hash")
    assert queue.claim(1, executor="note-replay") is None


def test_recovery_leaves_live_claim_and_single_appworld_alone(tmp_path):
    queue = TaskQueue(tmp_path / "runs.db")
    active, waiting = submit_note(queue), submit_note(queue)
    claim = queue.claim(2, executor="note-replay")
    assert claim.run_id == active
    other = TaskQueue(queue.path)
    assert other.recover() == []
    with pytest.raises(ValueError, match="旧版"):
        other.recover(legacy_exited=active)
    assert other.claim(2, executor="note-replay") is None
    assert other.status(waiting)["status"] == "queued"
    assert other.status(active)["status"] == "running"


def test_first_week_database_keeps_existing_statuses_and_order(tmp_path):
    path = tmp_path / "runs.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE queue_runs (sequence INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT UNIQUE,
                      task_id TEXT, status TEXT, queued_at REAL, claimed_at REAL, finished_at REAL,
                      cancel_requested_at REAL, stop_reason TEXT, result TEXT)""")
        db.executemany("INSERT INTO queue_runs(run_id,task_id,status,queued_at,claimed_at) VALUES (?,?,?,?,?)",
                       [("active", "A", "running", 3, 5), ("waiting", "B", "queued", 4, None)])
    queue = TaskQueue(path)
    assert queue.recover() == []
    assert queue.status("active")["queue_wait_seconds"] == 2
    assert queue.status("waiting")["queue_position"] == 1
    assert queue.status(queue.submit("C"))["queue_position"] == 2
    assert queue.claim(1) is None
    assert queue.recover(legacy_exited="active") == ["active"]
    assert queue.status("active")["stop_reason"] == "needs_review"
    assert queue.run_one(simulate, max_concurrency=1)["run_id"] == "waiting"
