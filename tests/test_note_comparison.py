import csv
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def test_missing_independent_log_keeps_scored_run_unverified(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(EXAMPLES))
    import compare_note_replay as comparison

    def baseline(config, run_id, *, replay):
        return {"experiment": "missing-log", "score": {"success": True, "passed": 8, "total": 8},
                "stop_reason": "task_completed", "stats": {"model_calls": 7, "tool_calls": 7, "usage_reported_calls": 0}}

    monkeypatch.setattr(comparison, "run_baseline", baseline)
    row = comparison.run_trial("b0", 1, tmp_path / "runs.db", tmp_path, "", tmp_path)
    assert row["success"] is True and row["verified"] is False and row["error"] == "FileNotFoundError"
    assert row["updates_per_segment"] == "" and row["prompt_tokens"] is None


@pytest.mark.skipif(not os.getenv("AGENTOS_TEST_WORLD_OUTPUTS"), reason="requires local AppWorld request logs")
def test_three_mode_export(tmp_path):
    command = [sys.executable, str(EXAMPLES / "compare_note_replay.py"), "--world-outputs",
               os.environ["AGENTOS_TEST_WORLD_OUTPUTS"], "--world-url",
               os.getenv("AGENTOS_TEST_WORLD_URL", "http://127.0.0.1:8901"), "--output", str(tmp_path), "--repeats", "1"]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr or result.stdout
    directory = Path(json.loads(result.stdout)["directory"])
    summary = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    with (directory / "runs.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [row["mode"] for row in rows] == ["b0", "b1", "b2"]
    assert len({row["run_id"] for row in rows}) == 3
    assert all(summary["modes"][row["mode"]]["verified"] == 1 for row in rows)
    assert [json.loads(row["updates_per_segment"]) for row in rows] == [[1], [1], [0, 1]]
    assert all(row["passed"] == row["total"] == "8" and row["api_cost_cny"] == "0" for row in rows)
