"""Exercise the public queue CLI with a local, compatible model service."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
from unittest.mock import Mock
from urllib.parse import urlsplit

import httpx
import pytest

from agentos.cli import main
from agentos.note_replay import replay_decision
from agentos.queue import TaskQueue
from agentos.spotify_workflow import appworld_spotify_dispatch


NOTE, QUERY = "cf6abd2_1", "82e2fac_1"


def call_tool(name, **arguments):
    return {"role": "assistant", "tool_calls": [{
        "id": name, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]}


def dataset(root):
    manifests = root / "data" / "datasets"
    manifests.mkdir(parents=True)
    (manifests / "train.txt").write_text(f"{NOTE}\n{QUERY}\n", encoding="utf-8")


@pytest.mark.parametrize(("task", "app", "expected_business_apis"), [
    (NOTE, "simple_note", {"login", "search_notes", "show_note", "update_note"}),
    (QUERY, "spotify", {"login", "show_playlist_library", "show_playlist", "search_songs", "show_song"}),
])
def test_pilot_preflight(tmp_path, monkeypatch, capsys, task, app, expected_business_apis):
    """Compare what reaches the model in all three modes before executing any business API."""
    dataset(tmp_path)
    world_url = os.getenv("AGENTOS_TEST_WORLD_URL") or "http://world.invalid"
    model_url = "http://pilot-model.invalid/v1"
    monkeypatch.setenv("LLM_BASE_URL", model_url)
    monkeypatch.setenv("LLM_MODEL_ID", "offline-pilot")
    monkeypatch.setenv("LLM_API_KEY", "fixture")
    requests = []
    supervisor_apis = {"show_account_passwords", "complete_task"}

    def model(request):
        body = json.loads(request.content)
        requests.append(body)
        message = {"role": "assistant", "content": "End of catalog check."}
        if len(body["messages"]) == 2:
            calls = [call_tool("list_apis", app=name)["tool_calls"][0] for name in (app, "supervisor")]
            calls[1]["id"] = "supervisor-list"
            calls.extend(call_tool("describe_api", app=app, api="login")["tool_calls"])
            message = {"role": "assistant", "tool_calls": calls}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    def fake_world(request):
        spec = {"description": "offline API", "parameters": []}
        docs = {app: dict.fromkeys(expected_business_apis | {"delete_account"}, spec),
                "supervisor": dict.fromkeys(supervisor_apis | {"unrelated"}, spec),
                "admin": {}, "venmo": {}}
        responses = {"/initialize": {"output": {"instruction": "Explore the task catalog.",
                                                "supervisor": {"email": "pilot@example.test"}}},
                     "/api_docs": docs,
                     "/evaluate": {"output": {"success": False, "passes": [], "num_tests": 1}},
                     "/close": {"output": None}}
        return httpx.Response(200, json=responses[request.url.path])

    client = httpx.Client

    def local_client(*, base_url, **kwargs):
        if base_url.rstrip("/") == model_url:
            return client(base_url=base_url, transport=httpx.MockTransport(model), **kwargs)
        assert base_url == world_url
        if world_url == "http://world.invalid":
            kwargs["transport"] = httpx.MockTransport(fake_world)
        return client(base_url=base_url, **kwargs)

    monkeypatch.setattr(httpx, "Client", local_client)
    db_args = ["--db", str(tmp_path / "pilot.sqlite3")]
    world_args = ["--root", str(tmp_path), "--world-url", world_url]
    traces = []
    for mode in ("b0", "b1", "b2"):
        requests.clear()
        if mode == "b2":
            assert main([*db_args, "submit", task, "--executor", "online", *world_args]) == 0
            run_id = json.loads(capsys.readouterr().out)["run_id"]
            assert main([*db_args, "worker", "--online", "--once"]) == 0
            record, = json.loads(capsys.readouterr().out)
            assert record["run_id"] == run_id
            limits = record["online_config"]
        else:
            # Catalog discovery alone cannot earn a passing official grade.
            assert main([*db_args, "baseline", "--pilot", "--mode", mode, "--task-id", task, *world_args]) == 1
            record = json.loads(capsys.readouterr().out)
            limits = record["result"]
        result = record["result"]
        assert (limits["max_steps"], limits["max_tools"], result["max_output_tokens"]) == (18, 32, 2048)
        assert result["stop_reason"] == "model_stopped" and result["score"]["success"] is False
        assert result["stats"]["model_calls"] == len(requests) == 2 and result["stats"]["tool_calls"] == 3
        traces.append(requests.copy())
    assert traces[0] == traces[1] == traces[2]
    first, second = traces[0]
    assert first["model"] == "offline-pilot" and first["max_tokens"] == 2048
    assert set(t["function"]["name"] for t in first["tools"]) == {"list_apis", "describe_api", "call_api"}
    assert "instruction" in json.loads(first["messages"][1]["content"])
    app_names, supervisor_names, login = [json.loads(m["content"]) for m in second["messages"] if m["role"] == "tool"]
    assert set(app_names) == expected_business_apis and set(supervisor_names) == supervisor_apis
    assert login["description"] and "parameters" in login


@pytest.mark.parametrize(("task", "app"), [(NOTE, "simple_note"), (QUERY, "spotify")])
def test_cli_online_budget_identity_and_official_score(tmp_path, monkeypatch, capsys, task, app):
    dataset(tmp_path)
    db = tmp_path / "runs.db"
    monkeypatch.setenv("LLM_MODEL_ID", "local-test")
    monkeypatch.setenv("LLM_BASE_URL", "http://model.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "local-test-key")
    requests = []

    def serve(request):
        if request.url.host == "model.test":
            assert request.url.path == "/v1/chat/completions"
            body = json.loads(request.content)
            assert body["model"] == "local-test" and body["max_tokens"] == 2048
            assert "instruction" in body["messages"][1]["content"]
            assert "venmo" not in body["messages"][0]["content"]
            requests.append(body)
            return httpx.Response(200, json={"choices": [{"message": call_tool("list_apis", app=app)}],
                                            "usage": {"prompt_tokens": 9, "completion_tokens": 3}})
        assert "authorization" not in request.headers
        responses = {"/initialize": {"output": {"instruction": "Read the catalog", "supervisor": {"email": "a@b.test"}}},
                     "/api_docs": {app: {"login": {}, "delete_account": {}}, "venmo": {"login": {}}},
                     "/evaluate": {"output": {"success": False, "passes": [], "num_tests": 2}},
                     "/close": {"output": None}}
        return httpx.Response(200, json=responses[request.url.path])

    original = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(serve), **kwargs))

    def cmd(*args):
        assert main(["--db", str(db), *args]) == 0
        return json.loads(capsys.readouterr().out)

    run = cmd("submit", task, "--root", str(tmp_path), "--executor", "online", "--max-steps", "1")["run_id"]
    for switch in ("--simulate", "--appworld-note"):
        assert cmd("worker", switch) == []
    monkeypatch.setenv("LLM_BASE_URL", "http://changed.test")
    assert cmd("worker", "--online") == []
    assert cmd("status", run)["status"] == "queued"
    monkeypatch.setenv("LLM_BASE_URL", "http://model.test/v1")
    final, = cmd("worker", "--online", "--once")
    result = final["result"]
    assert final == cmd("status", run)
    assert (len(requests), result["stats"]["model_calls"], result["stats"]["tool_calls"]) == (1, 1, 1)
    assert result["stats"]["prompt_tokens"] == 9 and result["stats"]["completion_tokens"] == 3
    assert result["model"] == "local-test" and result["stop_reason"] == "step_budget"
    assert result["score"] == {"success": False, "passed": 0, "total": 2}
    assert final["online_config"]["max_steps"] == 1 and "local-test-key" not in json.dumps(final)


def test_mixed_appworld_workers_share_a_slot(tmp_path, monkeypatch):
    dataset(tmp_path)
    monkeypatch.setenv("LLM_MODEL_ID", "test")
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:9001")
    queue = TaskQueue(tmp_path / "runs.db")
    args = {"root": tmp_path, "world_url": "http://localhost:8901"}
    online = queue.submit(NOTE, executor="online", **args)
    queue.submit(NOTE, executor="note-replay", **args)
    assert queue.claim(2, executor="online", model_identity=("test", "http://localhost:9001")).run_id == online
    assert queue.claim(2, executor="note-replay") is None


def test_spotify_scope_rejects_unissued_tokens_and_writes(tmp_path):
    gateway = appworld_spotify_dispatch(tmp_path / "runs.db", owner_run_id="run", task_id=QUERY)
    world = Mock(task_id=QUERY, supervisor_email="local@example.test", docs={})

    def invoke(api, **params):
        return gateway(world=world, call=call_tool("call_api", app="spotify", api=api, params=params)["tool_calls"][0],
                       run_id="run", operation_id="op", previous_wait="")

    world.tool.return_value = '{"access_token":"issued"}'
    assert invoke("login", username=world.supervisor_email, password="local-test").kind == "ok"
    world.tool.reset_mock()
    assert invoke("show_playlist", playlist_id=10, access_token="foreign").kind == "denied"
    assert invoke("show_playlist", playlist_id=10, access_token="issued").kind == "denied"
    assert invoke("delete_playlist", playlist_id=10, access_token="issued").kind == "denied"
    world.tool.assert_not_called()


def test_cli_online_write_approval_option(tmp_path, monkeypatch, capsys):
    dataset(tmp_path)
    db = tmp_path / "runs.db"
    monkeypatch.setenv("LLM_MODEL_ID", "local-test")
    monkeypatch.setenv("LLM_BASE_URL", "http://model.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "local-test-key")
    world_args = ["--root", str(tmp_path), "--world-url", "http://world.test"]

    assert main(["--db", str(db), "submit", QUERY, "--executor", "online",
                 "--write-approval", "preauthorized", *world_args]) == 1
    capsys.readouterr()

    writes, completed = [], False

    def serve(request):
        nonlocal completed
        if request.url.host == "model.test":
            messages = json.loads(request.content)["messages"]
            step = sum(m["role"] == "tool" for m in messages)
            if step == 0:
                msg = call_tool("call_api", app="supervisor", api="show_account_passwords", params={})
            elif step == 1:
                msg = call_tool("call_api", app="simple_note", api="login",
                                params={"username": "a@b.test", "password": "pw"})
            elif step == 2:
                msg = call_tool("call_api", app="simple_note", api="update_note",
                                params={"note_id": 318, "content": "done", "access_token": "tok"})
            elif step == 3:
                msg = call_tool("call_api", app="supervisor", api="complete_task", params={"status": "success"})
            else:
                msg = {"role": "assistant", "content": "done"}
            return httpx.Response(200, json={"choices": [{"message": msg}]})
        if request.url.path == "/initialize":
            return httpx.Response(200, json={"output": {"instruction": "Update note",
                                                        "supervisor": {"email": "a@b.test"}}})
        if request.url.path == "/api_docs":
            spec = {"description": "doc", "parameters": []}
            return httpx.Response(200, json={
                "simple_note": {
                    "login": {"description": "login", "parameters": [
                        {"name": "username", "required": True}, {"name": "password", "required": True}]},
                    "search_notes": spec,
                    "show_note": spec,
                    "update_note": {"description": "update", "parameters": [
                        {"name": "note_id", "required": True}, {"name": "content", "required": False},
                        {"name": "access_token", "required": True}]},
                },
                "supervisor": {
                    "show_account_passwords": spec,
                    "complete_task": {"description": "done", "parameters": [{"name": "status", "required": False}]},
                },
            })
        if request.url.path == "/execute":
            code = json.loads(request.content)["code"]
            if "show_account_passwords" in code:
                return httpx.Response(200, json={"output": '[{"account_name": "simple_note", "password": "pw"}]'})
            if "simple_note.login" in code:
                return httpx.Response(200, json={"output": '{"access_token": "tok"}'})
            if "update_note" in code:
                writes.append(code)
                return httpx.Response(200, json={"output": '{"note_id": 318, "content": "done"}'})
            if "complete_task" in code:
                completed = True
                return httpx.Response(200, json={"output": '{"success": true}'})
        if request.url.path == "/task_completed":
            return httpx.Response(200, json={"output": completed})
        if request.url.path == "/evaluate":
            return httpx.Response(200, json={"output": {"success": True, "passes": [1], "num_tests": 1}})
        return httpx.Response(200, json={"output": None})

    original = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(serve), **kwargs))
    assert main(["--db", str(db), "submit", NOTE, "--executor", "online",
                 "--write-approval", "preauthorized", *world_args]) == 0
    run_id = json.loads(capsys.readouterr().out)["run_id"]
    assert main(["--db", str(db), "worker", "--online", "--once"]) == 0
    record, = json.loads(capsys.readouterr().out)
    assert record["run_id"] == run_id and record["status"] == "completed"
    assert record["online_config"]["write_approval"] == "preauthorized"
    assert record["result"]["stop_reason"] == "task_completed"
    assert completed and len(writes) == 1


@contextmanager
def local_model(choose):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != "Bearer local-test":
                self.send_error(400)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(request["model"])
            message = choose(request["messages"])
            raw = json.dumps({"choices": [{"message": message}], "usage": {"prompt_tokens": 11, "completion_tokens": 4}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", calls
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.skipif(not os.getenv("AGENTOS_TEST_WORLD_OUTPUTS"), reason="requires real AppWorld request logs")
@pytest.mark.parametrize("task", [NOTE, QUERY])
def test_real_appworld_through_local_model_service(tmp_path, task):
    dataset(tmp_path)
    app = "simple_note" if task == NOTE else "spotify"

    def choose(messages):
        seen = [m for m in messages if m["role"] == "tool"]
        if not seen:
            return call_tool("list_apis", app=app)
        if len(seen) == 1:
            assert "login" in seen[0]["content"] and "delete_account" not in seen[0]["content"]
            return call_tool("describe_api", app=app, api="login")
        if task == NOTE:
            return replay_decision(messages[:2] + messages[6:])[0]
        if len(seen) == 2:
            return call_tool("call_api", app="supervisor", api="show_account_passwords", params={})
        if len(seen) == 3:
            email = json.loads(messages[1]["content"])["supervisor"]["email"]
            account, = json.loads(seen[-1]["content"])
            assert account["account_name"] == app
            return call_tool("call_api", app=app, api="login", params={"username": email, "password": account["password"]})
        if len(seen) == 4:
            token = json.loads(seen[-1]["content"])["access_token"]
            return call_tool("call_api", app=app, api="show_playlist_library", params={"access_token": token})
        # Deliberately submit a wrong answer to verify that an official failure is retained.
        return call_tool("call_api", app="supervisor", api="complete_task", params={"status": "success", "answer": "fixture"})

    cmd = [str(Path(sys.executable).with_name("agentos.exe" if os.name == "nt" else "agentos")), "--db", str(tmp_path / "run.db")]
    with local_model(choose) as (url, calls):
        env = {**os.environ, "LLM_BASE_URL": url, "LLM_MODEL_ID": "local-fixture", "LLM_API_KEY": "local-test",
               "NO_PROXY": "127.0.0.1,localhost", "PYTHONIOENCODING": "utf-8"}

        def cli(*args, parse=True):
            proc = subprocess.run([*cmd, *args], capture_output=True, encoding="utf-8", env=env, timeout=120)
            assert proc.returncode == 0, proc.stderr
            return json.loads(proc.stdout) if parse else None

        run = cli("submit", task, "--root", str(tmp_path), "--world-url", os.environ["AGENTOS_TEST_WORLD_URL"],
                  "--executor", "online")["run_id"]
        record, = cli("worker", "--online", "--once")
        if task == NOTE:
            pending = record["result"]
            assert pending["stop_reason"] == "needs_approval"
            cli("approve", run, pending["operation_id"], json.loads(pending["detail"])["digest"], parse=False)
            assert cli("status", run)["status"] == "queued"
            record, = cli("worker", "--online", "--once")
            assert record["result"]["restored"] and pending["stats"]["model_calls"] == 7
            writes = []
            for part in record["segments"]:
                log = Path(os.environ["AGENTOS_TEST_WORLD_OUTPUTS"]) / part["experiment"] / "tasks" / task / "logs" / "api_calls.jsonl"
                rows = [json.loads(s) for s in log.read_text(encoding="utf-8").splitlines()]
                writes.append([urlsplit(r["url"]).path for r in rows if r["method"].upper() == "PATCH"])
            assert writes == [[], ["/simple_note/notes/318"]]
            assert record["result"]["score"] == {"success": True, "passed": 8, "total": 8}
            assert record["result"]["remaining"]["model_calls"] == 9
        else:
            assert record["result"]["score"]["success"] is False and record["result"]["score"]["total"] == 2
        assert record["run_id"] == run and record["status"] == "completed"
        stats = record["result"]["stats"]
        assert len(calls) == stats["model_calls"] == stats["usage_reported_calls"]
        assert stats["prompt_tokens"] == len(calls) * 11 and stats["completion_tokens"] == len(calls) * 4
        print(f"B2 local adapter task={task} run={run} official={record['result']['score']} calls={len(calls)}")
