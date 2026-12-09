import json
import multiprocessing
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from agentos.runtime import Limits, ToolReply, checkpoint_path, execute_claimed_run


def call(number):
    return {"id": str(number), "function": {"name": "list_apis", "arguments": '{"app":"simple_note"}'}}


@pytest.fixture
def worker(tmp_path):
    world = Mock(task_id="notes", docs={"simple_note": {}})
    world.post.side_effect = lambda path, **kw: kw["state_id"]
    return dict(run_id="test", db=tmp_path / "runs.db", experiment="agentos-test",
                world=world, task={"instruction": "list note APIs"}, limits=Limits(1, 4, 60),
                model_call=Mock(return_value=({"role": "assistant", "tool_calls": [call(1), call(2)]},
                                              {"prompt_tokens": 6, "completion_tokens": 2})),
                dispatch=Mock(return_value=ToolReply("ok", "observed", True)), is_cancelled=lambda _: False)


def test_budget_example_from_worker_entry(tmp_path):
    example = Path(__file__).resolve().parents[1] / "examples" / "b2_budget.py"
    completed = subprocess.run([sys.executable, str(example), "--db", str(tmp_path / "demo")],
                               capture_output=True, check=True)
    result = json.loads(completed.stdout)
    assert result["run_id"] and result["stop_reason"] == "step_budget"
    assert result["stats"]["model_calls"] == result["observed_by_adapters"]["model_requests"] == 1
    assert result["stats"]["tool_calls"] == result["observed_by_adapters"]["tool_requests"] == 1


@pytest.mark.parametrize(("steps", "tools", "reason", "models", "calls"), [
    (0, 2, "step_budget", 0, 0), (1, 0, "tool_budget", 0, 0),
    (1, 1, "tool_budget", 1, 1), (1, 2, "step_budget", 1, 2),
])
def test_calls_stop_at_boundary(worker, steps, tools, reason, models, calls):
    result = execute_claimed_run(**{**worker, "limits": Limits(steps, tools, 60)})
    assert result["stop_reason"] == reason
    assert result["stats"]["model_calls"] == worker["model_call"].call_count == models
    assert result["stats"]["tool_calls"] == worker["dispatch"].call_count == calls


def test_cancel_after_inflight_tool_persists_its_observation(worker):
    from langgraph.checkpoint.sqlite import SqliteSaver

    worker["is_cancelled"] = lambda _: worker["dispatch"].call_count > 0
    result = execute_claimed_run(**worker)
    assert result["stop_reason"] == result["status"] == "cancelled"
    assert result["stats"]["tool_calls"] == worker["dispatch"].call_count == 1
    with SqliteSaver.from_conn_string(str(checkpoint_path(worker["db"], worker["run_id"]))) as saver:
        values = saver.get({"configurable": {"thread_id": "test"}})["channel_values"]
        assert values["messages"][-1] == {"role": "tool", "tool_call_id": "1", "content": "observed"}
        assert values["pending"] == [call(2)]


@pytest.mark.parametrize("corrected,reason", [(True, "task_completed"), (False, "tool_error")])
def test_invalid_read_releases_one_correction_and_skips_batch_siblings(worker, corrected, reason):
    invalid = ToolReply("invalid_read_params", "Required: song_id", attempted=True)
    worker["limits"] = Limits(3, 3, 60)
    worker["world"].post.return_value = True
    worker["world"].post.side_effect = None
    worker["dispatch"].side_effect = [invalid, ToolReply("ok", "done", True) if corrected else invalid]
    followup = {"id": "corrected", "function": {"name": "call_api", "arguments": "{}"}}
    first_read = {"id": "invalid", "function": {"name": "call_api", "arguments": "{}"}}
    sibling = {"id": "sibling-write", "function": {"name": "call_api", "arguments": "{}"}}

    def decide(messages):
        if len(messages) == 2:
            calls = [first_read, sibling]
        else:
            read, skipped = messages[-2:]
            assert read["tool_call_id"] == "invalid" and "song_id" in read["content"]
            assert skipped["tool_call_id"] == "sibling-write" and "Not executed" in skipped["content"]
            calls = [followup]
        return {"role": "assistant", "tool_calls": calls}, {}

    worker["model_call"] = decide
    result = execute_claimed_run(**worker)
    assert result["stop_reason"] == reason
    assert result["stats"]["model_calls"] == result["stats"]["tool_calls"] == 2
    assert result["stats"]["read_input_errors"] == (1 if corrected else 2)
    assert [c.kwargs["call"]["id"] for c in worker["dispatch"].call_args_list] == ["invalid", "corrected"]
    assert worker["world"].post.call_count == int(corrected)


def test_clock_expires_during_model(worker):
    worker["clock"] = lambda: 75 if worker["model_call"].call_count else 0
    result = execute_claimed_run(**worker)
    assert result["stop_reason"] == "time_budget" and result["remaining"]["seconds"] == 0
    assert result["stats"]["model_calls"] == 1 and result["stats"]["completion_tokens"] == 2
    worker["dispatch"].assert_not_called()


def test_peer_holds_model_slot_until_deadline(worker):
    # An independent writer uses the same on-disk slot as another worker process.
    with closing(sqlite3.connect(str(worker["db"]) + ".model-slot.sqlite3")) as holder:
        holder.execute("BEGIN IMMEDIATE")
        result = execute_claimed_run(**{**worker, "limits": Limits(2, 4, 0.3)})
    assert result["stop_reason"] == "time_budget" and result["stats"]["model_calls"] == 0
    worker["model_call"].assert_not_called()
    assert execute_claimed_run(**{**worker, "run_id": "next"})["stats"]["model_calls"] == 1


def concurrent_worker(db, run_id, ready, counts):
    def model(messages):
        with counts.get_lock():
            counts[0] += 1
            counts[1] = max(counts[0], counts[1])
            counts[2] += 1
        time.sleep(0.15)
        with counts.get_lock():
            counts[0] -= 1
        return {"role": "assistant", "content": "done"}, {}

    ready.wait(timeout=20)
    result = execute_claimed_run(run_id=run_id, db=db, world=Mock(task_id=run_id, docs={}), task={},
                                 experiment=run_id, limits=Limits(1, 1, 30), model_call=model,
                                 dispatch=Mock(), is_cancelled=lambda _: False)
    assert result["stop_reason"] == "model_stopped"


def test_two_processes_share_one_model_slot(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    counts = ctx.Array("i", 3)  # active requests, peak requests, total received
    ready = ctx.Barrier(2)
    workers = [ctx.Process(target=concurrent_worker, args=(tmp_path / "runs.db", run_id, ready, counts))
               for run_id in ("first", "second")]
    for process in workers:
        process.start()
    try:
        for process in workers:
            process.join(timeout=30)
            assert process.exitcode == 0
        assert counts[:] == [0, 1, 2]
    finally:
        for process in workers:
            if process.is_alive():
                process.terminate()
                process.join()


@pytest.mark.parametrize(("cap", "usage", "count", "unsettled", "reason"), [
    (9, {}, 0, 0, "token_budget"), (19, {}, 1, 10, "token_budget"),
    (17, {"prompt_tokens": 6}, 1, 4, "token_budget"),
    (19, {"prompt_tokens": None, "completion_tokens": -1}, 1, 10, "token_budget"),
    (18, {"prompt_tokens": 6, "completion_tokens": 2}, 2, 0, "step_budget"),
    (20, {"prompt_tokens": 9, "completion_tokens": 2}, 1, 0, "invalid_token_bound"),
])
def test_reserve_then_settle_tokens(worker, cap, usage, count, unsettled, reason):
    worker["model_call"].return_value = ({"role": "assistant", "tool_calls": [call(1)]}, usage)
    result = execute_claimed_run(**{**worker, "limits": Limits(2, 5, 60, cap), "reserve_tokens": lambda _: 10})
    assert result["stop_reason"] == reason and result["stats"]["unsettled_tokens"] == unsettled
    assert result["stats"]["model_calls"] == worker["model_call"].call_count == count


def test_malformed_tool_call_stops_before_dispatch(worker):
    worker["model_call"].return_value = ({"role": "assistant", "tool_calls": [{"function": {}}]}, {})
    result = execute_claimed_run(**worker)
    assert result["status"] == "failed" and result["stats"]["model_calls"] == 1
    worker["dispatch"].assert_not_called()


def test_denial_preserves_gateway_reason_and_tool_budget(worker):
    worker["dispatch"].return_value = ToolReply("denied", "read-only account", attempted=False)
    result = execute_claimed_run(**worker)
    assert result["stop_reason"] == "denied" and result["detail"] == "read-only account"
    assert result["stats"]["tool_calls"] == 0 and worker["dispatch"].call_count == 1


def test_unsuccessful_model_charged_and_releases_slot(worker):
    worker["model_call"].side_effect = TimeoutError()
    result = execute_claimed_run(**{**worker, "limits": Limits(2, 5, 60, 10), "reserve_tokens": lambda _: 10})
    assert result["status"] == "failed" and result["stats"]["model_calls"] == 1
    assert result["remaining"]["tokens"] == 0
    worker["model_call"].side_effect = None
    assert execute_claimed_run(**{**worker, "run_id": "next"})["stop_reason"] == "step_budget"


def test_repeated_pause_restores_latest_segment_and_rejects_stale_id(worker):
    worker["dispatch"].side_effect = [ToolReply("needs_approval", "confirm", False),
                                      TimeoutError(), ToolReply("ok", "verified", False),
                                      ToolReply("ok", "done", True)]
    clock = [0]
    worker["clock"] = lambda: clock[0]
    worker["world"].post.side_effect = lambda path, **kw: clock.__setitem__(0, clock[0] + 1) or kw["state_id"]
    first = execute_claimed_run(**worker)
    assert first["stop_reason"] == "needs_approval" and first["stats"]["tool_calls"] == 0
    assert first["operation_id"] == "test/1/0"
    clock[0] += 600  # waiting for approval is not active execution
    worker.update(checkpoint_id=first["checkpoint_id"], experiment="segment-2")
    with pytest.raises(ValueError, match="mismatch"):
        execute_claimed_run(**{**worker, "limits": Limits(100, 4, 60)})
    second = execute_claimed_run(**worker)
    assert second["stop_reason"] == "needs_review" and second["stats"]["tool_timeouts"] == 1
    assert second["operation_id"] == first["operation_id"]
    assert second["elapsed_seconds"] == 3
    with pytest.raises(ValueError, match="mismatch"):
        execute_claimed_run(**worker)
    worker.update(checkpoint_id=second["checkpoint_id"], experiment="segment-3")
    result = execute_claimed_run(**worker)
    assert result["stop_reason"] == "step_budget" and result["elapsed_seconds"] == 4
    assert result["stats"]["tool_calls"] == 2 and result["stats"]["model_calls"] == 1
    assert [args.kwargs["previous_wait"] for args in worker["dispatch"].call_args_list] == [
        "", "needs_approval", "needs_review", ""]
    restores = [c.kwargs["source_experiment"] for c in worker["world"].post.call_args_list
                if c.args[0] == "/agentos/load_snapshot"]
    assert restores == ["agentos-test", "segment-2"]
    with pytest.raises(ValueError, match="mismatch"):
        execute_claimed_run(**worker)


def test_restore_failure_retry_and_cancel_before_resume(worker):
    worker["dispatch"].return_value = ToolReply("needs_approval", "confirm", False)
    first = execute_claimed_run(**worker)
    worker.update(checkpoint_id=first["checkpoint_id"], experiment="segment-2")
    worker["world"].post.return_value = "wrong-snapshot"
    worker["world"].post.side_effect = None
    with pytest.raises(ValueError, match="snapshot mismatch"):
        execute_claimed_run(**worker)
    result = execute_claimed_run(**{**worker, "is_cancelled": lambda _: True})
    assert result["stop_reason"] == "cancelled" and worker["dispatch"].call_count == 1
