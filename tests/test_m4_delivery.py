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
