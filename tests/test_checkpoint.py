import json
from unittest.mock import Mock

import httpx
import pytest

from agentos.cli import main


@pytest.mark.parametrize("pilot", [False, True])
def test_pause_mid_batch_and_resume_from_paired_snapshot(tmp_path, monkeypatch, capsys, pilot):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("LLM_MODEL_ID", "test-model")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    manifest = tmp_path / ".appworld/data/datasets/train.txt"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("cf6abd2_1\n" if pilot else "sample\n")
    snapshots = {}
    actions = []
    saved = False
    writes = 0
    reads = 0
    restores = 0
    graded = 0

    def reply(request):
        nonlocal saved, writes, reads, restores, graded
        path = request.url.path
        data = json.loads(request.content) if request.content else {}
        actions.append(path)
        output = None
        if path == "/initialize":
            saved = False
            output = {"instruction": "make and check the change"}
        elif path == "/api_docs":
            return httpx.Response(200, json={"simple_note": {
                api: {"parameters": [], "method": method} for api, method in [("update_note", "PATCH"), ("show_note", "GET")]
            }})
        elif path == "/v1/chat/completions":
            calls = [{"id": api, "type": "function", "function": {"name": "call_api",
                      "arguments": json.dumps({"app": "simple_note", "api": api, "params": {}})}} for api in ("update_note", "show_note")]
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "tool_calls": calls}}],
                                             "usage": {"prompt_tokens": 9, "completion_tokens": 2}})
        elif path == "/execute":
            if "simple_note.update_note" in data["code"]:
                saved = True
                writes += 1
            else:
                reads += 1
                if reads == 1:
                    return httpx.Response(503)
                assert saved
            output = "ok"
        elif path == "/save_state":
            snapshots[data["state_id"]] = saved
            output = data["state_id"]
        elif path == "/agentos/load_snapshot":
            restores += 1
            if restores == 1:
                return httpx.Response(503)
            saved = snapshots[data["state_id"]]
            output = data["state_id"]
        elif path == "/task_completed":
            output = reads == 2
        elif path == "/evaluate":
            graded += 1
            output = {"success": saved, "passes": ["ok"], "num_tests": 1}
        else:
            assert path == "/close"
        return httpx.Response(200, json={"output": output})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(reply), **kw))
    flags = ["--pilot"] if pilot else []
    assert main(["baseline", *flags, "--mode", "b1", "--max-steps", "1", "--max-tools", "3",
                 "--pause-after-api", "simple_note.update_note"]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["status"] == "paused" and record["finished_at"] is None
    assert record["result"]["checkpoint"]["pending_tools"] == 1
    assert graded == 0
    resume = ["resume", record["id"]]
    assert main(resume) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "paused"
    assert graded == 0
    assert main(resume) == 0
    final = json.loads(capsys.readouterr().out)
    assert final["id"] == record["id"] and final["status"] == "succeeded"
    assert final["result"].get("pilot", False) is pilot
    stats = final["result"]["stats"]
    assert (stats["model_calls"], stats["tool_calls"], stats["prompt_tokens"], stats["read_retries"]) == (1, 3, 9, 1)
    assert (graded, writes, reads) == (1, 1, 2)
    assert main(resume) == 1
    assert actions.count("/v1/chat/completions") == 1


@pytest.mark.parametrize(("method", "budget"), [("PATCH", 3), ("GET", 1)])
def test_retry_respects_method_and_remaining_budget(tmp_path, method, budget):
    from argparse import Namespace
    from agentos.checkpoint import drive_graph
    from agentos.baseline import AppWorldSession

    world = Mock(spec=AppWorldSession)
    world.docs = {"simple_note": {"show_note": {"method": method}}}
    world.tool.side_effect = httpx.ReadTimeout("timeout")
    call = {"id": "a", "function": {"name": "call_api", "arguments": '{"app":"simple_note","api":"show_note","params":{}}'}}
    model = Mock(return_value=({"role": "assistant", "tool_calls": [call]}, {}))
    stats = dict(model_calls=0, tool_calls=0, read_retries=0, prompt_tokens=0, completion_tokens=0, usage_reported_calls=0)
    args = Namespace(db=tmp_path/"runs.db", max_steps=1, max_tools=budget, pause_after_api=None)
    result = drive_graph(world, {}, model, args, stats, "run", None)
    assert result["stop_reason"] == "error"
    assert world.tool.call_count == 1 and stats["read_retries"] == 0
