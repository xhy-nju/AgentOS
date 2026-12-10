import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from agentos.desktop import DesktopBridge, initial_workspace
from agentos.desktop_service import DesktopService
from agentos.tool_gate import connect, encode


@pytest.fixture
def desktop(tmp_path):
    root = initial_workspace(tmp_path, None)
    service = DesktopService(tmp_path)
    service.close()
    service.thread.join(5)
    return DesktopBridge(service, root), service, root


def test_directory_choice_and_old_run_keep_separate_scopes(desktop, tmp_path):
    bridge, service, first = desktop
    run_id = service.queue.submit("查看笔记", executor="local-files", root=first)
    other = tmp_path / "新的工作区"
    other.mkdir()
    (other / "购物清单.md").write_text("另一份笔记", encoding="utf-8")
    with pytest.raises(ValueError):
        bridge.use_folder(str(other))
    bridge._window = Mock()
    bridge._window.create_file_dialog.side_effect = [[str(other)], None]
    with patch.dict("sys.modules", webview=SimpleNamespace(FileDialog=SimpleNamespace(FOLDER=1))):
        assert bridge.pick_folder() == str(other)
        assert bridge.pick_folder() is None
    bridge.use_folder(str(other))
    assert initial_workspace(tmp_path, None) == other
    assert bridge.read("购物清单.md")["text"] == "另一份笔记"
    assert "牛奶" in bridge.read("购物清单.md", run_id)["text"]
    with pytest.raises(ValueError):
        bridge.submit("过期目录上的输入", str(first))
    with pytest.raises(ValueError):
        bridge.open_file("../外部.md", run_id)
    with patch("agentos.desktop.subprocess.Popen") as opener:
        bridge.open_file("购物清单.md", run_id)
        assert opener.call_args.args[0][-1] == str(first / "购物清单.md")


def test_old_summary_history_recovers_approved_source_without_rereading_files(desktop):
    bridge, service, root = desktop
    rid = service.queue.submit("整理下周事项", executor="local-files", root=root)
    ref = {"source": "会议纪要/工程同步.md", "line": 7}
    plan = dict(
        action="write_summary",
        path="旧版.md",
        args={"items": [ref, ref]},
        sources={ref["source"]: "abc"},
    )
    prior = {
        "kind": "file",
        "preview": "# 清单\n\n- [ ] 核对代码  （来源：[工程同步.md 第 7 行](source#L7)）\n",
    }
    with closing(connect(service.db)) as db:
        db.execute("INSERT INTO local_results VALUES (?,?)", (rid, encode(prior)))
        db.execute(
            "INSERT INTO tool_operations(run_id,op_id,state,request,digest) VALUES (?,?,?,?,?)",
            (rid, "one", "done", encode(plan), "old"),
        )
    record = bridge.snapshot(rid)["record"]
    assert record["output"]["citations"] == [{**ref, "text": "核对代码", "sha256": "abc"}]
    with pytest.raises(ValueError):
        bridge.confirm(rid, "one", "old")
    assert "LLM_API_KEY" not in json.dumps(bridge.snapshot())
