import csv
from pathlib import Path
from runpy import run_path
from time import monotonic, sleep

import pytest

from agentos import baseline, desktop, desktop_service


trial = run_path(str(Path(__file__).resolve().parents[1] / "examples/try_desktop.py"))


@pytest.fixture
def demo(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("The offline trial must not read .env or contact a model.")

    monkeypatch.setattr(baseline, "load_dotenv", unexpected)
    monkeypatch.setattr(desktop_service, "model_client", unexpected)
    batch, root = trial["prepare"](tmp_path)
    service = desktop_service.DesktopService(batch, model_call=trial["replay"], trial=True)
    try:
        yield desktop.DesktopBridge(service, root), root
    finally:
        service.close()
        service.thread.join(5)


def test_trial_requires_offline_callback(tmp_path):
    with pytest.raises(ValueError, match="离线"):
        desktop_service.DesktopService(tmp_path, trial=True)


def wait(bridge, run_id, expected="completed"):
    deadline = monotonic() + 15
    while monotonic() < deadline:
        row = bridge.snapshot(run_id)["record"]
        if row["status"] not in {"queued", "running"}:
            assert row["status"] == expected, row
            return row
        sleep(.04)
    pytest.fail("Timed out waiting for the desktop worker")


@pytest.mark.parametrize("index", [0, 1], ids=["short", "video"])
def test_offline_stats_and_approved_export(demo, index):
    bridge, root = demo
    source, target = root / trial["SOURCE"], root / trial["TARGET"]
    original = source.read_bytes()
    first = bridge.submit(trial["STATS"][index], str(root))
    stats = wait(bridge, first)["output"]
    assert stats["matched"] == 3
    assert {g["label"]: (g["rows"], g["sum"]) for g in stats["groups"]} == {
        "读书会": (2, "5"), "分享会": (1, "5"),
    }
    second = bridge.submit(trial["EXPORT"][index], str(root), first)
    plan = wait(bridge, second, "paused")["proposal"]
    assert plan["action"] == "export_csv" and not target.exists()
    bridge.confirm(second, plan["op_id"], plan["digest"])
    assert wait(bridge, second)["output"]["metadata"]["count"] == 3
    with target.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    assert [r["日期"] for r in rows] == ["2026-12-06", "2026-12-07", "2026-12-08"]
    assert source.read_bytes() == original
    _, other = trial["prepare"](root.parent.parent)
    assert root != other and not (other / target.name).exists()


def test_demo_cannot_switch_workspace_or_export_without_stats(demo):
    bridge, root = demo
    assert bridge.snapshot()["trial"] is True
    assert "离线" in bridge.snapshot()["model"]["name"]
    with pytest.raises(ValueError, match="离线"):
        bridge.pick_folder()
    with pytest.raises(ValueError, match="离线"):
        bridge.use_folder(str(root.parent))
    for request in ("导出明细", "删除文件"):
        run_id = bridge.submit(request, str(root))
        assert "统计报名" in wait(bridge, run_id)["output"]["text"]
    assert bridge.files() == [trial["SOURCE"]]
