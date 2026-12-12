import json
from unittest.mock import Mock

import httpx
import pytest

from agentos.baseline import AppWorldSession, decide, drive
from agentos.cli import main


def make_stats():
    return dict(model_calls=0, tool_calls=0, prompt_tokens=0, completion_tokens=0, usage_reported_calls=0)


def test_model_tools_reach_world_and_respect_batch_budget():
    observed = []

    def reply(request):
        if request.url.path == "/task_completed":
            return httpx.Response(200, json={"output": False})
        observed.append(json.loads(request.content)["code"])
        return httpx.Response(200, json={"output": "ok"})

    with httpx.Client(base_url="http://world", transport=httpx.MockTransport(reply)) as client:
        world = AppWorldSession(client, "id")
        world.docs = {"notes": {"write": {"parameters": [{"name": "text", "required": True}]}}}
        value = "x'); print(42) #"
        call = {"id": "call1", "type": "function", "function": {"name": "call_api",
                "arguments": json.dumps({"app": "notes", "api": "write", "params": {"text": value}})}}
        msg = {"role": "assistant", "tool_calls": [call, dict(call, id="call2")]}
        stats = make_stats()
        reason = drive(world, {}, lambda _: (msg, {"prompt_tokens": 10, "completion_tokens": 2}),
                       steps=3, tool_limit=1, stats=stats)
        assert reason == "tool_budget"
        assert stats == dict(model_calls=1, tool_calls=1, prompt_tokens=10,
                             completion_tokens=2, usage_reported_calls=1)
        assert observed == [f"print(apis.notes.write(**{dict(text=value)!r}))"]
        for invalid in [{"app": "admin", "api": "write", "params": {}},
                        {"app": "notes", "api": "write", "params": {"extra": 1}}]:
            with pytest.raises((KeyError, ValueError)):
                world.tool("call_api", json.dumps(invalid))
        assert len(observed) == 1


def test_zero_budget_never_calls_model_or_tool():
    world, model = Mock(), Mock()
    world.docs = {}
    assert drive(world, {}, model, 0, 1, make_stats()) == "step_budget"
    model.assert_not_called()
    world.tool.assert_not_called()


def test_compatible_api_preserves_v1_prefix_and_usage():
    def reply(request):
        assert request.url.path == "/v1/chat/completions"
        assert json.loads(request.content)["model"] == "example"
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant"}}],
                                         "usage": {"prompt_tokens": 7}})

    with httpx.Client(base_url="https://example.invalid/v1/", transport=httpx.MockTransport(reply)) as client:
        _, usage = decide(client, "example", [])
    assert usage == {"prompt_tokens": 7}


@pytest.mark.parametrize("disabled", [True, False])
def test_provider_thinking_switch_changes_only_the_requested_payload(disabled):
    def reply(request):
        data = json.loads(request.content)
        assert data.get("thinking") == ({"type": "disabled"} if disabled else None)
        assert data["max_tokens"] == 2048 and data["tools"]
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant"}}]})

    with httpx.Client(base_url="https://api.deepseek.com", transport=httpx.MockTransport(reply)) as client:
        decide(client, "deepseek-flash", [], no_thinking=disabled)


@pytest.mark.parametrize("grade_available", [False, True])
def test_cli_persists_official_grade_and_usage(tmp_path, monkeypatch, capsys, grade_available):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("LLM_MODEL_ID", "example")
    monkeypatch.setenv("LLM_API_KEY", "test-only")
    manifest = tmp_path / ".appworld" / "data" / "datasets" / "train.txt"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("sample\n")
    requests = []

    def reply(request):
        path = request.url.path
        requests.append(path)
        if path == "/evaluate" and not grade_available:
            return httpx.Response(503)
        responses = {
            "/initialize": {"output": {"instruction": "example"}},
            "/api_docs": {},
            "/v1/chat/completions": {"choices": [{"message": {"role": "assistant", "content": "done"}}],
                                     "usage": {"prompt_tokens": 7, "completion_tokens": 1}},
            "/evaluate": {"output": {"success": True, "passes": ["check"], "num_tests": 1}},
            "/close": {"output": None},
        }
        return httpx.Response(200, json=responses[path])

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(reply), **kw))
    assert main(["baseline", "--max-steps", "1"]) == (0 if grade_available else 1)
    run_id = json.loads(capsys.readouterr().out)["id"]
    assert main(["show", run_id]) == 0
    record = json.loads(capsys.readouterr().out)
    result = record["result"]
    assert result["stop_reason"] == "model_stopped"
    if grade_available:
        assert record["status"] == "succeeded"
        assert result["score"] == {"success": True, "passed": 1, "total": 1}
    else:
        assert record["status"] == "failed"
        assert result["score"] is None
        assert result["evaluation_error"] == "HTTPStatusError"
    assert result["stats"]["model_calls"] == 1
    assert result["stats"]["prompt_tokens"] == 7
    assert requests[-2:] == ["/evaluate", "/close"]
