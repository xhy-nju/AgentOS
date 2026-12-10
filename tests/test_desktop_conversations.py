from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
from threading import Barrier
from time import monotonic, sleep

import pytest

from agentos.desktop import DesktopBridge
from agentos.desktop_conversations import conversation_turns, recent_conversations
from agentos.desktop_service import DesktopService, prepare_sample
from agentos.local_files import initialize
from agentos.queue import TaskQueue


def test_conversation_context_survives_restart_and_each_write_needs_approval(tmp_path):
    root = prepare_sample(tmp_path)
    note = root / "购物清单.md"
    original = note.read_bytes()
    history = []

    def model(messages):
        data = json.loads(messages[1]["content"])
        history[:] = data.get("conversation_history", [])
        if data["instruction"] == "把下一项叫作牛奶":
            assert not history
            return {"role": "assistant", "content": "好的，这段对话里下一项指牛奶。"}, {}
        assert history[0]["assistant"].endswith("指牛奶。")
        if data["instruction"] == "那就勾上它":
            if messages[-1]["role"] != "tool":
                action, args = "read_file", {"path": note.name}
            else:
                action, args = "edit_note", {
                    "path": note.name,
                    "old_line": "- [ ] 牛奶",
                    "new_line": "- [x] 牛奶",
                }
            return {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": action,
                        "type": "function",
                        "function": {"name": action, "arguments": json.dumps(args)},
                    }
                ],
            }, {}
        assert history[-1]["status"] == "cancelled"
        return {"role": "assistant", "content": "你取消了刚才的修改。"}, {}

    def wait(service, run, status):
        deadline = monotonic() + 12
        while monotonic() < deadline:
            record = service.details(run)
            if record["status"] == status:
                return record
            sleep(0.03)
        pytest.fail(str(service.details(run)))

    service = DesktopService(tmp_path, model_call=model)
    try:
        first = service.submit(root, "把下一项叫作牛奶")
        assert wait(service, first, "completed")["output"]["kind"] == "message"
    finally:
        service.close()
        service.thread.join(5)
    service = DesktopService(tmp_path, model_call=model)
    try:
        bridge = DesktopBridge(service, root)
        second = bridge.submit("那就勾上它", str(root), first)
        assert wait(service, second, "paused")["proposal"]
        assert note.read_bytes() == original
        with pytest.raises(ValueError, match="先完成或取消"):
            bridge.submit("继续", str(root), second)
        bridge.cancel(second)
        third = bridge.submit("上一轮成功了吗？", str(root), second)
        assert "取消" in wait(service, third, "completed")["output"]["text"]
        snap = bridge.snapshot(first)
        assert [t["run_id"] for t in snap["turns"]] == [first, second, third]
        assert snap["record"]["run_id"] == first
        assert [r["run_id"] for r in snap["recent"]] == [third]
        assert note.read_bytes() == original
    finally:
        service.close()
        service.thread.join(5)


def test_concurrent_replies_share_one_tail_and_recent_limit_keeps_history(tmp_path):
    queue = TaskQueue(tmp_path / "queue.db")
    roots = []
    for i in range(23):
        run = queue.submit(f"对话 {i}", executor="local-files", root=tmp_path)
        queue.cancel(run)
        roots.append(run)
    barrier = Barrier(2)

    def reply():
        barrier.wait()
        try:
            return queue.submit("继续第一段", executor="local-files", root=tmp_path, after_run=roots[0])
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        submitted = [f.result() for f in [pool.submit(reply), pool.submit(reply)]]
    assert submitted.count(None) == 1
    newest = next(r for r in submitted if r)
    rows = queue.workspace_runs(tmp_path)
    recent = recent_conversations(rows)
    assert len(rows) == 24 and len(recent) == 20
    assert [r["run_id"] for r in recent] == [newest, *roots[-1:-20:-1]]
    assert recent[0]["task_id"] == "对话 0"
    other = tmp_path / "另一个目录"
    other.mkdir()
    with pytest.raises(ValueError, match="当前工作目录"):
        queue.submit("跨目录追加", executor="local-files", root=other, after_run=newest)


def test_old_runs_become_independent_conversations(tmp_path):
    db_path = tmp_path / "old.db"
    queue = TaskQueue(db_path)
    old = queue.submit("旧版笔记", executor="local-files", root=tmp_path)
    queue.cancel(old)
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("DROP INDEX queue_conversation_turns")
        db.execute("ALTER TABLE queue_runs DROP COLUMN conversation_id")
        db.commit()
    queue = TaskQueue(db_path)
    initialize(db_path)
    new = queue.submit("继续", executor="local-files", root=tmp_path, after_run=old)
    assert [t["run_id"] for t in conversation_turns(db_path, new)] == [old, new]
