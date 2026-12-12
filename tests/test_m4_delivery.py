import csv
from decimal import Decimal
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from agentos.baseline import AppWorldSession
from agentos.benchmark import benchmark_apis
from agentos.pilot import SPOTIFY_TASK
from agentos.task_tools import build_task_tools


def test_extended_grant_is_bound_to_local_task_and_worker(tmp_path):
    task, url = "692c77d_1", "http://LOCALHOST:80/"
    apis = benchmark_apis(task, "train", url)
    for split, endpoint in [("dev", url), ("train", "https://example.org"), ("train", "http://user@localhost")]:
        with pytest.raises(ValueError):
            benchmark_apis(task, split, endpoint)
    grant = dict(profile="local-benchmark", split="train", world_url=url, apis=apis)
    db = tmp_path / "run.db"
    dispatch, _ = build_task_tools(db, run_id="owner", task_id=task, tool_grants={task: grant})
    world = Mock(task_id=task)
    world.client.base_url = httpx.URL("http://localhost/")
    world.tool.return_value = "[]"

    def ask(api, owner="owner", previous=""):
        call = {"id": "one", "function": {"name": "call_api", "arguments": json.dumps(
            {"app": "spotify", "api": api, "params": {}})}}
        return dispatch(world=world, run_id=owner, call=call, previous_wait=previous)

    assert ask("show_song").kind == "ok"
    assert ask("show_song", owner="other").kind == "denied"
    assert ask("show_song", previous="needs_review").kind == "needs_review"
    assert ask("delete_account").kind == "denied"
    world.client.base_url = httpx.URL("http://localhost:8902")
    assert ask("show_song").kind == "denied"
    world.tool.assert_called_once()
    with pytest.raises(ValueError):
        build_task_tools(db, run_id="owner", task_id=task, tool_grants={task: dict(grant, apis={})})
    with pytest.raises(ValueError):
        build_task_tools(db, run_id="other", task_id=SPOTIFY_TASK, tool_grants={
            SPOTIFY_TASK: dict(grant, apis=benchmark_apis(SPOTIFY_TASK, "train", url))})


def test_extended_observation_limits_simulated_accounts():
    world = AppWorldSession(Mock(), "692c77d_1")
    world.docs = {"supervisor": {"show_account_passwords": {"parameters": []}}}
    world.credential_apps = {"spotify", "supervisor"}
    world.post = Mock(return_value=json.dumps([{"account_name": name} for name in ("spotify", "gmail")]))
    args = json.dumps({"app": "supervisor", "api": "show_account_passwords", "params": {}})
    assert world.tool("call_api", args) == [{"account_name": "spotify"}]


def test_read_argument_feedback_only_before_dispatch_on_authorized_get(tmp_path):
    url, task = "http://localhost:8901", "692c77d_1"
    grant = dict(profile="local-benchmark", split="train", world_url=url, apis=benchmark_apis(task, "train", url))
    dispatch, _ = build_task_tools(tmp_path / "db", run_id="r", task_id=task, tool_grants={task: grant})
    world = AppWorldSession(Mock(base_url=httpx.URL(url)), task)
    param = [{"name": "song_id", "required": True}]
    world.docs = {"spotify": {"show_song": {"method": "GET", "parameters": param},
                              "login": {"method": "POST", "parameters": param}}}
    world.post = Mock(return_value="Execution failed: server-side error")

    def ask(api, params):
        args = json.dumps({"app": "spotify", "api": api, "params": params})
        return dispatch(world=world, run_id="r", previous_wait="", call={
            "id": "c", "function": {"name": "call_api", "arguments": args}})

    for invalid in ({}, [], {"song_id": 3, "other": "private-value"}):
        reply = ask("show_song", invalid)
        assert reply.kind == "invalid_read_params" and reply.attempted
        assert "song_id" in reply.content and "private-value" not in reply.content
    assert ask("delete_account", {}).kind == "denied"
    assert ask("login", {}).kind == "failed"
    world.post.assert_not_called()
    assert ask("show_song", {"song_id": 3}).kind == "failed"
    assert world.post.call_count == 1


def test_compact_read_table_preserves_values_and_refuses_partial_or_untyped_tables():
    from agentos.baseline import compact_read_table

    spec = {"method": "GET", "response_schemas": {"success": "```json\n- song_id: 1\n```"}}
    world = SimpleNamespace(docs={"music": {"library": spec}})
    fn = {"name": "call_api", "arguments": json.dumps({"app": "music", "api": "library"})}
    rows = [{"present_even_if_null": None, "artists_on_song": [{"name": "河"}], "song_identifier": i}
            for i in range(12)]
    rows[1] = dict(reversed(list(rows[1].items())))
    table = json.loads(compact_read_table(world, fn, json.dumps(rows)))
    assert [dict(zip(table["columns"], row, strict=True)) for row in table["rows"]] == rows
    assert compact_read_table(world, fn, json.dumps([*rows, {"different": 1}])) is None
    assert compact_read_table(world, fn, json.dumps([{"k": "x" * 5000}] * 3)) is None
    assert compact_read_table(world, fn, "a user's plain text") is None
    spec["method"] = "POST"
    assert compact_read_table(world, fn, json.dumps(rows)) is None
    spec.update(method="GET", response_schemas={"success": "string"})
    assert compact_read_table(world, fn, json.dumps(rows)) is None


@pytest.mark.parametrize("estimate,scored,reason", [
    ("0.5", False, "needs_approval"), (None, True, "cost_or_usage_unknown"),
    ("1.25", True, "estimated_budget_reached"),
])
def test_paid_batch_stops_and_exports_remaining_rows(tmp_path, monkeypatch, estimate, scored, reason):
    script = Path(__file__).resolve().parents[1] / "examples" / "compare_online_pilot.py"
    run_batch = runpy.run_path(str(script))["run_batch"]
    args = SimpleNamespace(extended=True, online=True, preauthorize_note=False, approve_note_completion=False,
                           output=tmp_path, budget_cny=Decimal(1), input_cny=Decimal(2), output_cny=Decimal(8),
                           price_source="test")

    def trial(row, args, db):
        row.update(attempted=True, success=False if scored else None, stop_reason="model_stopped" if scored else reason,
                   estimated_cost_cny=estimate)

    monkeypatch.setitem(run_batch.__globals__, "run_trial", trial)
    assert run_batch(args, "local-test") == 1
    batch, = tmp_path.iterdir()
    summary = json.loads((batch / "summary.json").read_text(encoding="utf-8"))
    with (batch / "runs.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 36 and rows[0]["attempted"] == "True"
    assert all(r["attempted"] == "False" and r["stop_reason"] == reason for r in rows[1:])
    assert summary["batch_stop_reason"] == reason
    assert Decimal(summary["estimated_cost_cny_known_subtotal"]) == Decimal(estimate or "0")
    assert summary["actual_cost_cny"] is None
