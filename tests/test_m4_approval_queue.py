from itertools import count
from pathlib import Path
from runpy import run_path

import pytest

from agentos import queue


@pytest.mark.parametrize(("failed_call", "task"), [(2, "B"), (3, "C")])
def test_demo_rejects_failed_intermediate_task(tmp_path, monkeypatch, failed_call, task):
    simulate = queue.simulate
    calls = count(1)

    def fail_one(claim, is_cancelled):
        result = simulate(claim, is_cancelled)
        if next(calls) == failed_call:
            result.update(status="failed", stop_reason="simulated_failure")
        return result

    monkeypatch.setattr(queue, "simulate", fail_one)
    demo = Path(__file__).resolve().parents[1] / "examples" / "m4_approval_queue.py"
    with pytest.raises(RuntimeError, match=f"任务 {task} 未"):
        run_path(str(demo))["run"](tmp_path / "demo")
