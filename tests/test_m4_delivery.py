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
from agentos.benchmark import benchmark_apis, benchmark_catalog
from agentos.pilot import SPOTIFY_TASK, pilot_apis
from agentos.task_tools import build_task_tools


RESULTS = Path(__file__).resolve().parents[1] / "docs" / "results"
EXTENDED = "2026-12-07-m4-delivery-extended"
PILOT = "2026-12-07-m4-integrated-pilot"


def test_dev_optimization_archive_contains_complete_pairs_and_verifiable_costs():
    with (RESULTS / "2026-12-09-b2-dev/runs.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    labels = {"before", "after", "before-fast", "after-fast", "compact-fast", "b0-fast", "final-fast"}
    expected = {(label, task) for label in labels for task in benchmark_catalog()["dev"]}
    assert {(r["revision"], r["task_id"]) for r in rows} == expected
    assert len({r["run_id"] for r in rows}) == len(rows) == len(expected)
    for r in rows:
        prompt, completion, hit = (int(r[k]) for k in ("prompt_tokens", "completion_tokens", "cache_hit_tokens"))
        assert 0 <= hit <= prompt
        upper = Decimal(2 * prompt + 8 * completion) / 1_000_000
        assert Decimal(r["upper_cost_cny"]) == upper
        assert Decimal(r["cache_adjusted_peak_cny"]) == upper - Decimal("1.96") * hit / 1_000_000
        assert (r["success"] == "True") == (int(r["passed"]) == int(r["total"]))


def test_frozen_suite_matches_all_official_tasks_and_the_cost_ledger():
    folder = RESULTS / "2026-12-09-b2-pass"
    config = json.loads((folder / "frozen-config.json").read_text(encoding="utf-8"))
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    with (folder / "test-normal-runs.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [r["task_id"] for r in rows] == config["task_ids"]
    assert len(rows) == len({r["run_id"] for r in rows}) == len(set(config["task_ids"])) == 168
    scenarios = {}
    for row in rows:
        passed = row["success"] == "True"
        assert row["success"] in {"True", "False"} and int(row["total"]) > 0
        assert passed == (int(row["passed"]) == int(row["total"]))
        assert int(row["model_calls"]) <= config["max_steps"] and int(row["tool_calls"]) <= config["max_tools"]
        scenarios.setdefault(row["task_id"].rsplit("_", 1)[0], []).append(passed)
    assert len(scenarios) == 56 and all(len(group) == 3 for group in scenarios.values())
    assert sum(all(group) for group in scenarios.values()) == summary["frozen"]["scenarios"]
    assert sum(r["success"] == "True" for r in rows) == summary["frozen"]["passed"]
    fee = sum(Decimal(r["cost_cny"]) for r in rows)
    assert fee == Decimal(summary["frozen"]["peak_cache_aware"])
    assert fee + Decimal(summary["settlement"]["dev"]) == Decimal(summary["settlement"]["total"])
    assert Decimal(summary["settlement"]["total"]) <= Decimal(config["budget_cny"])


@pytest.mark.parametrize("folder,successes", [
    (EXTENDED, [5, 3, 6]), (PILOT + "/deepseek", [1, 2, 2]), (PILOT + "/fixture", [1, 1, 1]),
])
def test_archived_runs_match_summary(folder, successes):
    directory = RESULTS / folder
    summary = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    with (directory / "runs.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    tasks = summary.get("tasks_by_split") or {summary["split"]: summary["task_ids"]}
    expected = {(split, task, mode) for split, ids in tasks.items() for task in ids for mode in ("b0", "b1", "b2")}
    assert {(r["split"], r["task_id"], r["mode"]) for r in rows} == expected
    assert len({r["run_id"] for r in rows}) == len(rows) == len(expected)
    for r in rows:
        assert r["attempted"] == "True" and r["environment_error"] == "False"
        assert 0 <= int(r["passed"]) <= int(r["total"]) and int(r["total"]) > 0
        assert (r["success"] == "True") == (r["passed"] == r["total"])
    for mode, count in zip(("b0", "b1", "b2"), successes):
        group = [r for r in rows if r["mode"] == mode]
        stats = summary["modes"][mode]
        assert sum(r["success"] == "True" for r in group) == count == stats["successes"]
        assert stats["scored"] == stats["attempted"] == stats["planned"] == len(group)
        assert stats["success_rate"] == count / len(group)
    if folder == EXTENDED:
        assert {split: list(catalog) for split, catalog in benchmark_catalog().items()} == tasks
        assert {task: apis for catalog in benchmark_catalog().values() for task, apis in catalog.items()} == summary["tool_catalog"]
        assert benchmark_catalog()["train"][SPOTIFY_TASK] == {k: list(v) for k, v in pilot_apis(SPOTIFY_TASK).items()}
        for r in rows:
            assert r["model_calls"] == r["usage_reported_calls"]
            cost = (int(r["prompt_tokens"]) * Decimal(summary["input_cny_per_million"])
                    + int(r["completion_tokens"]) * Decimal(summary["output_cny_per_million"])) / 1_000_000
            assert cost == Decimal(r["estimated_cost_cny"])
        assert sum(Decimal(r["estimated_cost_cny"]) for r in rows) == Decimal(summary["estimated_cost_cny_known_subtotal"])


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
    script = RESULTS.parents[1] / "examples" / "compare_online_pilot.py"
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
