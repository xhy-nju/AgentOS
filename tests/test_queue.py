import json
import multiprocessing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentos.cli import main
from agentos.queue import TaskQueue, simulate
from agentos.simulated_notes import SimulatedNotes


def concurrent_worker(db, limit, ready, release, observed):
    queue = TaskQueue(db)

    def execute(claim, is_cancelled):
        # 每个任务操作各自环境里的同一个笔记 ID。
        notes = SimulatedNotes(db.parent / f"{claim.run_id}.sqlite3")
        notes.reset({"shared-note": "initial"})
        notes.update_note("shared-note", claim.task_id, run_id=claim.run_id, operation_id="update")
        observed.put(claim.run_id)
        if not release.wait(timeout=30):
            raise TimeoutError("Parent did not release held queue workers")
        return {**simulate(claim, is_cancelled), "environment_id": notes.environment_id}

    ready.wait(timeout=30)
    if queue.run_one(execute, max_concurrency=limit) is None:
        observed.put(None)


@pytest.mark.parametrize(("limit", "tasks"), [(1, ["A"]), (2, ["A", "B", "C"])])
def test_concurrent_processes_claim_once_with_isolated_environments(tmp_path, limit, tasks):
    path = tmp_path / "runs.sqlite3"
    queue = TaskQueue(path)
    run_ids = [queue.submit(task) for task in tasks]
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Barrier(limit + 1)
    release = ctx.Event()
    observed = ctx.Queue()
    workers = [
        ctx.Process(target=concurrent_worker, args=(path, limit, ready, release, observed))
        for _ in range(limit + 1)
    ]
    for worker in workers:
        worker.start()
    try:
        reports = [observed.get(timeout=30) for _ in workers]
        assert reports.count(None) == 1
        assert sorted(run for run in reports if run is not None) == sorted(run_ids[:limit])
        assert [queue.status(run)["status"] for run in run_ids] == ["running"] * limit + ["queued"] * (len(tasks) - limit)
        release.set()
        for worker in workers:
            worker.join(timeout=30)
            assert worker.exitcode == 0
    finally:
        release.set()
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()
        observed.close()
        observed.join_thread()

    environments = set()
    for task, run_id in zip(tasks[:limit], run_ids[:limit], strict=True):
        record = queue.status(run_id)
        assert record["status"] == "completed"
        assert record["queue_wait_seconds"] >= 0
        notes = SimulatedNotes(tmp_path / f"{run_id}.sqlite3")
        assert notes.show_note("shared-note")["content"] == task
        assert [entry["run_id"] for entry in notes.write_log()] == [run_id]
        assert record["result"]["environment_id"] == notes.environment_id
        environments.add(notes.environment_id)
    assert len(environments) == limit
    if len(run_ids) > limit:
        assert queue.run_one(simulate, max_concurrency=limit)["run_id"] == run_ids[-1]


@pytest.mark.parametrize(("cancel_middle", "expected"), [(True, ["A", "C"]), (False, ["A", "B", "C"])])
def test_cli_cancel_and_continue_after_reopening_queue(tmp_path, capsys, cancel_middle, expected):
    def command(*args):
        assert main(["--db", str(tmp_path / "runs.sqlite3"), *args]) == 0
        return json.loads(capsys.readouterr().out)

    run_ids = {task: command("submit", task)["run_id"] for task in "ABC"}
    assert [command("status", run_id)["queue_position"] for run_id in run_ids.values()] == [1, 2, 3]
    if cancel_middle:
        record = command("cancel", run_ids["B"])
        assert record["status"] == record["stop_reason"] == "cancelled"
        assert record["claimed_at"] is record["queue_wait_seconds"] is None
        assert command("cancel", run_ids["B"]) == record
    first, = command("worker", "--simulate", "--once")
    rest = command("worker", "--simulate")
    assert [row["task_id"] for row in [first, *rest]] == expected
    assert all(command("status", run_ids[task])["status"] == "completed" for task in expected)
    assert command("worker", "--simulate") == []


def test_runtime_sees_cli_cancellation_at_tool_boundary(tmp_path, capsys):
    from langgraph.checkpoint.sqlite import SqliteSaver

    from agentos.runtime import Limits, ToolReply, checkpoint_path, execute_claimed_run

    path = tmp_path / "runs.sqlite3"
    db_args = ["--db", str(path)]
    queue = TaskQueue(path)
    run_id = queue.submit("A")
    tool_calls = [
        {"id": call, "function": {"name": "list_apis", "arguments": '{"app":"simple_note"}'}}
        for call in ("first", "second")
    ]
    observations = []

    def dispatch(**kwargs):
        observations.append(kwargs["call"]["id"])
        assert main([*db_args, "cancel", run_id]) == 0
        cancelling = json.loads(capsys.readouterr().out)
        assert cancelling["status"] == "running"
        assert cancelling["cancel_requested_at"] is not None
        return ToolReply("ok", "in-flight observation", attempted=True)

    def execute(claim, is_cancelled):
        return execute_claimed_run(
            run_id=claim.run_id, db=path, task={}, experiment=claim.run_id,
            world=SimpleNamespace(task_id=claim.task_id, docs={"simple_note": {}}),
            limits=Limits(2, 4, 30), dispatch=dispatch, is_cancelled=is_cancelled,
            model_call=lambda _: ({"role": "assistant", "tool_calls": tool_calls}, {}),
        )

    queue.run_one(execute, max_concurrency=1)
    assert main([*db_args, "status", run_id]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["status"] == record["stop_reason"] == "cancelled"
    assert record["result"]["stats"]["tool_calls"] == 1
    assert observations == ["first"]
    with SqliteSaver.from_conn_string(str(checkpoint_path(path, run_id))) as saver:
        values = saver.get({"configurable": {"thread_id": run_id}})["channel_values"]
    assert values["messages"][-1]["content"] == "in-flight observation"
    assert values["pending"] == tool_calls[1:]


def test_pause_and_executor_error_release_slot(tmp_path):
    queue = TaskQueue(tmp_path / "runs.sqlite3")

    def pause(claim, is_cancelled):
        result = simulate(claim, is_cancelled)
        return {**result, "status": "paused", "stop_reason": "needs_approval", "checkpoint_id": "checkpoint"}

    def fail(claim, is_cancelled):
        raise RuntimeError("simulated executor error")

    first = queue.submit("A")
    second = queue.submit("B")
    third = queue.submit("C")
    paused = queue.run_one(pause, max_concurrency=1)
    assert paused["run_id"] == first
    assert paused["status"] == "paused" and paused["finished_at"] is None
    assert paused["result"]["checkpoint_id"] == "checkpoint"
    failed = queue.run_one(fail, max_concurrency=1)
    assert failed["run_id"] == second
    assert failed["status"] == "failed" and failed["stop_reason"] == "executor_error"
    assert queue.run_one(simulate, max_concurrency=1)["run_id"] == third


def test_workers_using_same_database_agree_on_concurrency_limit(tmp_path):
    path = tmp_path / "runs.sqlite3"
    first_worker = TaskQueue(path)
    first_worker.submit("A")
    queued = first_worker.submit("B")
    assert first_worker.claim(1) is not None
    other_worker = TaskQueue(path)
    with pytest.raises(ValueError, match="并发上限已设为 1"):
        other_worker.claim(2)
    assert other_worker.claim(1) is None
    assert other_worker.status(queued)["status"] == "queued"


def test_legacy_show_coexists_and_resume_cannot_claim_queue_pause(tmp_path, capsys):
    path = tmp_path / "runs.sqlite3"
    args = ["--db", str(path)]
    csv = Path(__file__).resolve().parents[1] / "examples" / "todos.csv"
    assert main([*args, "demo", str(csv)]) == 0
    legacy = json.loads(capsys.readouterr().out)
    queue = TaskQueue(path)
    run_id = queue.submit("A")

    def pause(claim, is_cancelled):
        return {**simulate(claim, is_cancelled), "status": "paused", "stop_reason": "needs_approval"}

    queue.run_one(pause, max_concurrency=1)
    assert main([*args, "resume", run_id]) == 1
    assert queue.status(run_id)["status"] == "paused"
    assert main([*args, "show", legacy["id"]]) == 0
    assert json.loads(capsys.readouterr().out) == legacy


def test_unknown_queue_run_returns_nonzero_without_creating_database(tmp_path, capsys):
    path = tmp_path / "runs.sqlite3"
    for command in ("status", "cancel"):
        assert main(["--db", str(path), command, "missing"]) == 1
        assert "missing" in capsys.readouterr().err
    assert not path.exists()
