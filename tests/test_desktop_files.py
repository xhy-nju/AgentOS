import json
from contextlib import closing
import sqlite3
from time import monotonic, sleep

import pytest

from agentos.desktop_service import DesktopService, prepare_sample
from agentos.local_files import LocalWorld, initialize, safe_path
from agentos.queue import Claim
from agentos.tool_gate import approve


def call(name, **args):
    return {"id": name, "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def wait(service, run_id, statuses):
    end = monotonic() + 12
    while monotonic() < end:
        record = service.details(run_id)
        if record["status"] in statuses:
            return record
        sleep(.03)
    pytest.fail(f"Unexpected queue state {service.details(run_id)['status']}: {service.last_error}")


def test_approved_edit_after_restart_preserves_original_bytes(tmp_path):
    workspace = prepare_sample(tmp_path)
    path = workspace / "临时.md"
    original = "\ufeff# 购物\r\n- [ ] 茶叶\r\n- [x] 牛奶\r\n"
    path.write_bytes(original.encode("utf-8"))
    def model(messages):
        assert "把茶叶勾上" in messages[1]["content"]
        action = call("read_file", path=path.name)
        if any(m["role"] == "tool" for m in messages):
            action = call("edit_note", path=path.name, old_line="- [ ] 茶叶", new_line="- [x] 茶叶")
        return {"role": "assistant", "tool_calls": [action]}, {}
    storage = tmp_path / "storage"
    service = DesktopService(storage, model_call=model)
    try:
        run_id = service.submit(workspace, "把茶叶勾上")
        pause = wait(service, run_id, {"paused", "failed"})
        assert pause["stop_reason"] == "needs_approval"
        assert path.read_bytes() == original.encode("utf-8")
        p = pause["proposal"]
        assert p["diff"] and p["path"] == path.name
    finally:
        service.close()
        service.thread.join(5)
    service = DesktopService(storage, model_call=lambda _: pytest.fail("Approval must resume the saved action"))
    try:
        assert service.queue.workspace_runs(workspace)[0]["run_id"] == run_id
        with pytest.raises(ValueError):
            service.confirm(run_id, p["op_id"], "old-digest")
        service.confirm(run_id, p["op_id"], p["digest"])
        done = wait(service, run_id, {"completed", "failed"})
        assert done["status"] == "completed" and done["result"]["restored"]
        assert path.read_bytes() == original.replace("[ ]", "[x]").encode("utf-8")
        assert done["output"]["preview"] == original.lstrip("\ufeff").replace("[ ]", "[x]")
        assert done["result"]["stats"]["model_calls"] == 2
    finally:
        service.close()
        service.thread.join(5)


@pytest.fixture
def world(tmp_path):
    ws = prepare_sample(tmp_path)
    db = tmp_path / "test.db"
    initialize(db)
    return LocalWorld(db, Claim("run", "test instruction", root=str(ws)))


def dispatch(world, name, args, op="edit", wait=""):
    return world.dispatch(run_id=world.run_id, operation_id=op, previous_wait=wait, call=call(name, **args))


@pytest.mark.parametrize("name", ["../other.md", ".git/config.md", "/tmp/file.md", "C:/temp/note.md",
                                 "src/note.md:stream", "con.txt", "doc.py", "a\\b.md"])
def test_workspace_paths_reject_external_and_unsupported_targets(tmp_path, name):
    with pytest.raises(ValueError):
        safe_path(tmp_path, name)


def test_changed_file_is_not_overwritten_by_stale_approval(world):
    args = dict(path="购物清单.md", old_line="- [ ] 牛奶", new_line="- [x] 牛奶")
    world.read(args["path"])
    pending = dispatch(world, "edit_note", args)
    digest = json.loads(pending.content)["digest"]
    assert approve(world.db, world.run_id, "edit", digest)
    target = world.root / args["path"]
    target.write_text("外部编辑", encoding="utf-8")
    assert dispatch(world, "edit_note", args, wait="needs_approval").kind == "failed"
    assert target.read_text(encoding="utf-8") == "外部编辑"


def test_changed_source_stops_summary_and_invalid_reference_never_gets_approved(world):
    name = "会议纪要/工程同步.md"
    world.read(name)
    args = dict(path="行动.md", title="下周", items=[{"source": name, "line": 300}])
    assert dispatch(world, "write_summary", args).kind == "failed"
    args["items"][0]["line"] = 7
    row = dispatch(world, "write_summary", args)
    assert approve(world.db, world.run_id, "edit", json.loads(row.content)["digest"])
    (world.root / name).write_text("替换纪要", encoding="utf-8")
    assert dispatch(world, "write_summary", args, wait="needs_approval").kind == "failed"
    assert not (world.root / "行动.md").exists()


def test_csv_uses_actual_headers_quoted_values_and_dates(world):
    path = world.root / "jobs.csv"
    path.write_bytes('Owner,Title,Due\n"A,B",later,2026/11/2\n"A,B",earlier,2026/2/1\nC,skip,2026/1/1'.encode("utf-8-sig"))
    assert world.read(path.name)["columns"] == ["Owner", "Title", "Due"]
    args = {"path": path.name, "filters": [{"column": "Owner", "values": ["a,b"]}], "sort_by": "Due"}
    assert dispatch(world, "filter_csv", args).kind == "ok"
    assert not world.post("/task_completed")
    assert dispatch(world, "finish_readonly", {"path": path.name}).kind == "ok"
    with closing(sqlite3.connect(world.db)) as db:
        result = json.loads(db.execute("SELECT payload FROM local_results").fetchone()[0])
    assert [r["Title"] for r in result["rows"]] == ["earlier", "later"]


def test_note_query_returns_only_original_matching_lines(world):
    name = "购物清单.md"
    original = (world.root / name).read_bytes()
    world.read(name)
    assert dispatch(world, "show_note_lines", {"path": name, "lines": [999]}).kind == "failed"
    assert dispatch(world, "show_note_lines", {"path": name, "lines": [5]}).kind == "ok"
    assert not world.post("/task_completed")
    assert dispatch(world, "finish_readonly", {"path": name}).kind == "ok"
    with closing(sqlite3.connect(world.db)) as db:
        result = json.loads(db.execute("SELECT payload FROM local_results").fetchone()[0])
        assert db.execute("SELECT count(*) FROM tool_operations").fetchone()[0] == 0
    assert result["preview"] == "第 5 行　- [x] 燕麦片"
    assert (world.root / name).read_bytes() == original


def test_excerpts_from_two_minutes_do_not_complete_a_requested_file(world):
    names = ["会议纪要/产品讨论.md", "会议纪要/工程同步.md"]
    for name in names:
        world.read(name)
        assert dispatch(world, "show_note_lines", {"path": name, "lines": [7, 8]}).kind == "ok"
    assert not world.post("/task_completed")
    refs = [{"source": name, "line": 7} for name in names]
    args = {"path": "行动清单.md", "title": "行动清单", "items": refs}
    intent = dispatch(world, "write_summary", args)
    assert intent.kind == "needs_approval" and not world.post("/task_completed")
    assert not (world.root / args["path"]).exists()
    assert approve(world.db, world.run_id, "edit", json.loads(intent.content)["digest"])
    assert dispatch(world, "write_summary", args, wait="needs_approval").kind == "ok"
    assert world.post("/task_completed") and (world.root / args["path"]).is_file()
