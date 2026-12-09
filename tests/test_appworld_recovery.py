"""Opt-in M2 acceptance test using the local M1 note trajectory and real AppWorld."""

import ast
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from urllib.parse import urlsplit
from uuid import uuid4

import pytest


def actions_from(trace):
    actions = []
    for block in re.findall(r"```python\s*\n(.*?)\n```", trace.read_text(encoding="utf-8"), re.S):
        expression = ast.parse(block.strip(), mode="eval").body
        call = expression.args[0]
        actions.append({"app": call.func.value.attr, "api": call.func.attr,
                        "params": ast.literal_eval(call.keywords[0].value)})
    return actions


def replay_decision():
    actions = actions_from(Path(os.environ["AGENTOS_M1_TRACE"]))

    def decide(_client, _model, messages):
        seen = [m for m in messages if m["role"] == "tool"]
        index = len(seen)
        action = actions[index]
        if "access_token" in action["params"]:
            # Bind subsequent reads/writes to THIS experiment's simulated login.
            login = json.loads(json.loads(seen[1]["content"]))
            action["params"]["access_token"] = login["access_token"]
        call = {"id": str(index), "type": "function", "function": {
            "name": "call_api", "arguments": json.dumps(action)}}
        return {"role": "assistant", "tool_calls": [call]}, {}

    return decide


def replay_worker():
    from agentos import baseline, cli

    baseline.decide = replay_decision()
    os.environ.update(LLM_MODEL_ID="m1-note-action-replay", LLM_BASE_URL="http://replay.invalid",
                      LLM_API_KEY="local-replay")
    return cli.main()


def note_update_paths(outputs, task_id, segment):
    log = outputs / segment / "tasks" / task_id / "logs" / "api_calls.jsonl"
    requests = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    return [urlsplit(row["url"]).path for row in requests if row["method"].upper() == "PATCH"
            and urlsplit(row["url"]).path.startswith("/simple_note/notes/")]


def note_updates(outputs, task_id, segment):
    return len(note_update_paths(outputs, task_id, segment))


@pytest.mark.skipif(not os.getenv("AGENTOS_M1_TRACE"), reason="requires M1 trajectory and local AppWorld")
def test_real_world_across_cli_processes(tmp_path):
    trace = Path(os.environ["AGENTOS_M1_TRACE"])
    task_id = "cf6abd2_1"
    outputs = trace.parents[4]
    db = tmp_path / "runs.db"

    def run(*args):
        process = subprocess.run([sys.executable, __file__, "--db", str(db), *args],
                                 capture_output=True, text=True, check=True)
        return json.loads(process.stdout)

    args = ["baseline", "--mode", "b1", "--task-id", task_id, "--max-steps", "18", "--max-tools", "32",
            "--world-url", os.getenv("AGENTOS_TEST_WORLD_URL", "http://127.0.0.1:8901")]
    normal = run(*args)
    paused = run(*args, "--pause-after-api", "simple_note.update_note")
    assert paused["status"] == "paused" and paused["result"]["score"] is None
    final = run("resume", paused["id"])
    assert final["id"] == paused["id"] and final["status"] == "succeeded"
    expected = {"success": True, "passed": 8, "total": 8}
    assert normal["result"]["score"] == final["result"]["score"] == expected
    assert normal["result"]["stats"] == final["result"]["stats"]
    assert note_updates(outputs, task_id, normal["result"]["experiment"]) == 1
    counts = [note_updates(outputs, task_id, segment) for segment in final["result"]["segments"]]
    assert counts == [1, 0]
    print(f"Replay normal={normal['id']} resumed={final['id']} writes={counts} score=8/8")


def b2_worker(db, run_id, checkpoint_id=None):
    from agentos.appworld_runtime import execute_appworld_claim
    from agentos.baseline import tool_observation
    from agentos.runtime import Limits, ToolReply

    task_id = "cf6abd2_1"
    decide = replay_decision()
    url = os.getenv("AGENTOS_TEST_WORLD_URL", "http://127.0.0.1:8901")

    def dispatch(*, world, run_id, operation_id, call, previous_wait):
        # Fixture pauses immediately before and after the note update.
        if call["id"] in ("4", "5") and not previous_wait:
            return ToolReply("needs_approval", "test pause", False)
        observation, ok = tool_observation(world, call)
        assert ok
        return ToolReply("ok", observation["content"], True)

    result = execute_appworld_claim(
        run_id=run_id, task_id=task_id, db=Path(db), root=Path(".appworld"), world_url=url,
        limits=Limits(7, 7, 120), checkpoint_id=checkpoint_id, model_call=lambda m: decide(None, None, m),
        dispatch=dispatch, is_cancelled=lambda _: False,
    )
    print(json.dumps(result))


@pytest.mark.skipif(not os.getenv("AGENTOS_M1_TRACE"), reason="requires M1 trajectory and local AppWorld")
def test_b2_real_world_three_processes(tmp_path):
    run_id = uuid4().hex
    command = [sys.executable, __file__, "--b2-worker", str(tmp_path / "runs.db"), run_id]

    def run(*extra):
        proc = subprocess.run([*command, *extra], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    first = run()
    assert first["stop_reason"] == "needs_approval" and first["stats"]["tool_calls"] == 4
    second = run(first["checkpoint_id"])
    assert second["stop_reason"] == "needs_approval" and second["stats"]["tool_calls"] == 5
    final = run(second["checkpoint_id"])
    assert final["status"] == "completed" and final["score"] == {"success": True, "passed": 8, "total": 8}
    assert final["stats"]["tool_calls"] == final["stats"]["model_calls"] == 7
    assert final["remaining"]["tool_calls"] == final["remaining"]["model_calls"] == 0
    outputs = Path(os.environ["AGENTOS_M1_TRACE"]).parents[4]
    counts = [note_updates(outputs, final["task_id"], part["experiment"]) for part in (first, second, final)]
    assert counts == [0, 1, 0]
    print(f"B2 run={run_id} writes={counts} model=7 tools=7 score=8/8")


@pytest.mark.skipif(not os.getenv("AGENTOS_TEST_WORLD_URL"), reason="requires local AppWorld")
def test_appworld_rejected_update_is_a_terminal_tool_error(tmp_path):
    from agentos.appworld_runtime import execute_appworld_claim
    from agentos.runtime import Limits
    from agentos.tool_gate import approve, note_dispatch

    run_id = uuid4().hex
    db = tmp_path / "runs.db"
    arguments = json.dumps({"app": "simple_note", "api": "update_note", "params": {
        "access_token": "invalid-for-test", "note_id": 1, "content": "test rejected update"}})
    call = {"id": "edit", "type": "function", "function": {"name": "call_api", "arguments": arguments}}

    def segment(checkpoint=None):
        return execute_appworld_claim(
            run_id=run_id, task_id="cf6abd2_1", db=db, root=Path(".appworld"),
            world_url=os.environ["AGENTOS_TEST_WORLD_URL"], limits=Limits(1, 3, 120),
            model_call=lambda _: ({"role": "assistant", "tool_calls": [call]}, {}),
            dispatch=note_dispatch(db, owner_run_id=run_id, environment_id=run_id, note_ids={1}),
            is_cancelled=lambda _: False, checkpoint_id=checkpoint,
        )

    paused = segment()
    assert paused["stop_reason"] == "needs_approval"
    assert approve(db, run_id, paused["operation_id"], json.loads(paused["detail"])["digest"])
    result = segment(paused["checkpoint_id"])
    assert result["status"] == "failed" and result["stop_reason"] == "tool_error"
    assert result["detail"].startswith("Execution failed")
    assert result["stats"]["tool_calls"] == 2 and result["stats"]["tool_timeouts"] == 0


@pytest.mark.skipif(not os.getenv("AGENTOS_TEST_WORLD_OUTPUTS"), reason="requires local AppWorld request logs")
def test_approved_note_workflow_across_processes(tmp_path):
    db = str(tmp_path / "runs.db")
    url = os.getenv("AGENTOS_TEST_WORLD_URL", "http://127.0.0.1:8901")
    script = Path(__file__).resolve().parents[1] / "examples" / "appworld_note_approval.py"
    command = [sys.executable, str(script), "--db", db, "--world-url", url]
    outputs = Path(os.environ["AGENTOS_TEST_WORLD_OUTPUTS"])

    def run(*extra):
        result = subprocess.run([*command, *extra], capture_output=True, encoding="utf-8",
                                env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        assert result.returncode == 0, result.stderr or result.stdout
        return json.loads(result.stdout)

    pending = run()
    run_id = pending["run_id"]

    def operation():
        with closing(sqlite3.connect(db)) as connection:
            return connection.execute("SELECT state, observed_difference FROM tool_operations WHERE run_id=? AND op_id=?",
                                      (run_id, pending["operation_id"])).fetchone()

    assert pending["stop_reason"] == "needs_approval" and pending["score"] is None
    assert pending["approval"]["note_id"] == 318 and pending["approval"]["api"] == "simple_note.update_note"
    assert pending["stats"]["model_calls"] == pending["stats"]["tool_calls"] == 5
    assert (pending["remaining"]["model_calls"], pending["remaining"]["tool_calls"]) == (2, 3)
    assert note_update_paths(outputs, pending["task_id"], pending["experiment"]) == []
    assert operation() == ("pending", 1)

    cli = shutil.which("agentos", path=str(Path(sys.executable).parent))
    assert cli, "Install the project to run its agentos command"
    approve = [cli, "--db", db, "approve", run_id, pending["operation_id"]]
    assert subprocess.run([*approve, "wrong-digest"], capture_output=True).returncode == 1
    assert operation() == ("pending", 1)
    subprocess.run([*approve, pending["approval"]["digest"]], capture_output=True, check=True)
    assert operation() == ("approved", 1)
    final = run("--run-id", run_id, "--checkpoint-id", pending["checkpoint_id"])
    assert final["run_id"] == run_id and final["restored"] and final["stop_reason"] == "task_completed"
    assert final["score"] == {"success": True, "passed": 8, "total": 8}
    assert final["stats"]["model_calls"] == 7 and final["stats"]["tool_calls"] == 8
    assert final["remaining"]["model_calls"] == final["remaining"]["tool_calls"] == 0
    assert note_update_paths(outputs, final["task_id"], final["experiment"]) == ["/simple_note/notes/318"]
    assert operation() == ("done", 1)
    print(f"Approved B2 run={run_id} writes=[0, 1] model=7 tools=8 score=8/8")


@pytest.mark.skipif(not os.getenv("AGENTOS_TEST_WORLD_OUTPUTS"), reason="requires local AppWorld request logs")
def test_queued_notes_share_one_slot_and_resume_from_cli(tmp_path):
    """Two distinct runs of the official task share a single worker slot."""
    cli = shutil.which("agentos", path=str(Path(sys.executable).parent))
    assert cli
    command = [cli, "--db", str(tmp_path / "queue.db")]
    outputs = Path(os.environ["AGENTOS_TEST_WORLD_OUTPUTS"])
    task_id = "cf6abd2_1"

    def call(*args, parse=True):
        process = subprocess.run([*command, *args], capture_output=True, encoding="utf-8",
                                 env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        assert process.returncode == 0, process.stderr or process.stdout
        return json.loads(process.stdout) if parse else None

    submit = ["submit", task_id, "--executor", "note-replay", "--root", str(tmp_path / "world"),
              "--world-url", os.getenv("AGENTOS_TEST_WORLD_URL", "http://127.0.0.1:8901")]
    runs = [call(*submit)["run_id"] for _ in range(2)]
    worker = ["worker", "--appworld-note", "--once"]
    assert call("worker", "--simulate") == []

    approvals = []
    for run_id in runs:
        paused, = call(*worker)
        assert (paused["run_id"], paused["status"], paused["stop_reason"]) == (run_id, "paused", "needs_approval")
        result = paused["result"]
        assert result["stats"]["model_calls"] == result["stats"]["tool_calls"] == 5
        assert note_update_paths(outputs, task_id, result["experiment"]) == []
        approvals.append(["approve", run_id, result["operation_id"], json.loads(result["detail"])["digest"]])
    assert call(*worker) == []
    assert call("status", runs[0])["status"] == "paused"
    for approval in approvals:
        call(*approval, parse=False)
        call(*approval, parse=False)
    assert call("worker", "--simulate") == []
    for run_id in runs:
        record, = call(*worker)
        assert record["run_id"] == run_id and record["status"] == "completed"
        before, after = record["segments"]
        assert after["restored"] and before["operation_id"] and before["checkpoint_id"]
        assert after["stats"]["model_calls"] == 7 and after["stats"]["tool_calls"] == 8
        assert after["remaining"]["model_calls"] == after["remaining"]["tool_calls"] == 0
        assert after["score"] == {"success": True, "passed": 8, "total": 8}
        assert [note_update_paths(outputs, task_id, segment["experiment"]) for segment in (before, after)] == [
            [], ["/simple_note/notes/318"]]
        print(f"Queue run={run_id} writes=[0,1] model=7 tools=8 score=8/8")
    assert call(*worker) == []


@pytest.mark.skipif(not os.getenv("AGENTOS_TEST_WORLD_OUTPUTS"), reason="requires local AppWorld request logs")
@pytest.mark.parametrize("max_tools,expected", [(8, "tool_budget"), (9, "task_completed")])
def test_queue_reconciles_one_committed_appworld_edit(tmp_path, monkeypatch, max_tools, expected):
    import httpx
    from agentos import note_replay
    from agentos.baseline import AppWorldSession
    from agentos.queue import TaskQueue
    from agentos.runtime import Limits
    from agentos.tool_gate import approve

    monkeypatch.setattr(note_replay, "LIMITS", Limits(7, max_tools, 120))
    tool = AppWorldSession.tool
    dropped = []

    def drop_one_response(world, name, arguments):
        result = tool(world, name, arguments)
        if name == "call_api" and json.loads(arguments).get("api") == "update_note" and not dropped:
            dropped.append(True)
            raise httpx.ReadTimeout("Test dropped the first response after the AppWorld update")
        return result

    monkeypatch.setattr(AppWorldSession, "tool", drop_one_response)
    queue = TaskQueue(tmp_path / "runs.db")
    run_id = queue.submit(note_replay.TASK, executor="note-replay", root=Path(".appworld"),
                          world_url=os.getenv("AGENTOS_TEST_WORLD_URL", "http://127.0.0.1:8901"))

    def execute(claim, cancelled):
        return note_replay.run_segment(queue.path, Path(claim.root), claim.world_url, claim.run_id,
                                       claim.checkpoint_id, is_cancelled=cancelled)

    def work():
        return queue.run_one(execute, executor="note-replay", max_concurrency=1)

    pause = work()["result"]
    assert approve(queue.path, run_id, pause["operation_id"], json.loads(pause["detail"])["digest"])
    review = work()["result"]
    assert review["stop_reason"] == "needs_review" and dropped == [True]
    queue.reconcile(run_id, review["checkpoint_id"])
    record = work()
    assert record["stop_reason"] == record["result"]["stop_reason"] == expected
    assert record["status"] == ("completed" if expected == "task_completed" else "stopped")
    assert record["result"]["stats"]["tool_calls"] == max_tools and work() is None
    outputs = Path(os.environ["AGENTOS_TEST_WORLD_OUTPUTS"])
    writes = [note_update_paths(outputs, note_replay.TASK, s["experiment"]) for s in record["segments"]]
    assert writes == [[], ["/simple_note/notes/318"], []]
    with closing(sqlite3.connect(queue.path)) as db:
        state, result = db.execute("SELECT state,result FROM tool_operations WHERE run_id=? AND op_id=?",
                                   (run_id, review["operation_id"])).fetchone()
    assert state == "done" and json.loads(result) == {"note_id": 318, "verified": True}
    if expected == "task_completed":
        assert record["result"]["score"] == {"success": True, "passed": 8, "total": 8}
    print(json.dumps(dict(run_id=run_id, task=note_replay.TASK, max_tools=max_tools,
                          status=record["status"], stop=expected, score=record["result"]["score"],
                          writes=[len(group) for group in writes],
                          experiments=[s["experiment"] for s in record["segments"]])))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--b2-worker"]:
        b2_worker(*sys.argv[2:])
    else:
        raise SystemExit(replay_worker())
