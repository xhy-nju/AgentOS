from contextlib import closing
from email import policy
from email.parser import BytesParser
import json
from zipfile import ZipFile

import pytest

from agentos.local_files import LocalWorld, initialize
from agentos.office_files import file_preview
from agentos.queue import Claim
from agentos.task_board import board_rows
from agentos.tool_gate import approve, connect


@pytest.fixture
def workspace(tmp_path):
    db = tmp_path / "state.sqlite3"
    initialize(db)
    root = tmp_path / "workspace"
    root.mkdir()
    return lambda run: LocalWorld(db, Claim(run, "本地事务", root=str(root)))


def invoke(w, name, args, *, resume=False):
    return w.dispatch(run_id=w.run_id, operation_id="op", previous_wait="needs_approval" if resume else "",
                      call={"function": {"name": name, "arguments": json.dumps(args)}})


def pending(w, name, args):
    reply = invoke(w, name, args)
    assert reply.kind == "needs_approval", reply.content
    assert approve(w.db, w.run_id, "op", json.loads(reply.content)["digest"])
    return lambda: invoke(w, name, args, resume=True)


def rows(w):
    with closing(connect(w.db)) as db:
        return board_rows(db, w.root)


def test_board_persistence_source_dedup_and_concurrent_approval(workspace):
    w = workspace("import")
    note = w.root / "纪要.md"
    note.write_text("行动项\n王嘉乐核对数据并发送报告", encoding="utf-8")
    batch = {"items": [dict(title=t, owner="王嘉乐", source=note.name, line=2)
                       for t in ("核对数据", "发送报告")]}
    assert invoke(w, "update_tasks", batch).kind == "failed"
    w.read(note.name)
    apply = pending(w, "update_tasks", batch)
    assert not rows(w) and apply().kind == "ok" and apply().kind == "ok"
    assert [(r["id"], r["line"]) for r in rows(w)] == [(1, 2), (2, 2)]
    w = workspace("reimport")
    w.read(note.name)
    assert invoke(w, "update_tasks", batch).kind == "ok" and len(rows(w)) == 2
    a, b = workspace("edit"), workspace("stale")
    update = pending(a, "update_tasks", {"items": [dict(id=1, status="进行中", due="2026-12-23")]})
    stale = pending(b, "update_tasks", {"items": [dict(id=1, owner="李明")]})
    assert update().kind == "ok" and stale().kind == "failed"
    query = workspace("query")
    reply = invoke(query, "list_tasks", dict(owner="王嘉乐", due_before="2026-12-23", deliver=False))
    assert [r["id"] for r in json.loads(reply.content)["items"]] == [1]
    assert not query.post("/task_completed")
    assert invoke(query, "list_tasks", dict(status="待办", deliver=True)).kind == "ok"
    assert query.post("/task_completed")
    other = w.root.parent / "another"
    other.mkdir()
    assert not rows(LocalWorld(w.db, Claim("another", "check", root=str(other))))


def test_approval_refuses_changed_source_for_files_and_import(workspace):
    w = workspace("pack")
    note = w.root / "note.md"
    note.write_text("v1", encoding="utf-8")
    apply = pending(w, "pack_zip", dict(path="bundle.zip", files=["note.md"]))
    importer = workspace("import")
    importer.read(note.name)
    save = pending(importer, "update_tasks", {"items": [dict(title="核对", source=note.name, line=1)]})
    note.write_text("v2", encoding="utf-8")
    assert apply().kind == save().kind == "failed"
    assert not (w.root / "bundle.zip").exists() and not rows(importer)


def test_reworded_import_preserves_manually_edited_task(workspace):
    w = workspace("first")
    (w.root / "纪要.md").write_text("下周复查数据表。", encoding="utf-8")
    w.read("纪要.md")
    item = dict(title="复查数据", source="纪要.md", line=1)
    assert pending(w, "update_tasks", {"items": [item]})().kind == "ok"
    assert pending(workspace("assign"), "update_tasks", {"items": [dict(id=1, owner="小李")]})().kind == "ok"
    w = workspace("again")
    w.read("纪要.md")
    reply = invoke(w, "update_tasks", {"items": [dict(item, title="再次检查数据表")]})
    assert reply.kind == "ok" and [(r["title"], r["owner"]) for r in rows(w)] == [("复查数据", "小李")]


def test_pack_list_extract_and_organize_preserve_bytes(workspace):
    w = workspace("pack")
    root = w.root
    (root / "材料").mkdir()
    files = {"材料/图.png": bytes(range(255)), "清单.csv": b"col\r\nx\r\n"}
    for n, data in files.items():
        (root / n).write_bytes(data)
    assert pending(w, "pack_zip", dict(path="材料.zip", files=list(files)))().kind == "ok"
    with ZipFile(root / "材料.zip") as z:
        assert {n:z.read(n) for n in z.namelist()} == files
    w = workspace("extract")
    names = invoke(w, "list_zip", dict(path="材料.zip", deliver=False))
    assert set(json.loads(names.content)["files"]) == files.keys() and not w.post("/task_completed")
    args = dict(path="提取", source="材料.zip", members=["材料/图.png"])
    run = pending(w, "extract_zip", args)
    assert not (root / "提取").exists() and run().kind == "ok"
    assert (root / "提取/材料/图.png").read_bytes() == files["材料/图.png"]
    assert not (root / "提取/清单.csv").exists()
    assert invoke(workspace("existing"), "extract_zip", args).kind == "failed"
    assert pending(workspace("sort"), "organize_files", dict(path="归档", files=list(files)))().kind == "ok"
    for name, folder in zip(files, ["图片", "表格"]):
        assert (root / "归档" / folder / name).read_bytes() == (root / name).read_bytes()


@pytest.mark.parametrize("members", [
    ["../外部.txt"], ["/absolute.txt"], ["A.txt", "a.txt"], ["x.txt", "x.txt/sub.md"], ["run.exe"]
])
def test_malformed_or_unsupported_archive_has_no_partial_output(workspace, members):
    w = workspace("extract")
    with ZipFile(w.root / "input.zip", "w") as archive:
        for name in ["ok.md", *members]:
            archive.writestr(name, "data")
    reply = invoke(w, "extract_zip", dict(path="out", source="input.zip", members=[]))
    assert reply.kind == "failed" and not (w.root / "out").exists()


def test_calendar_and_draft_are_interoperable(workspace):
    w = workspace("ics")
    title = "进度同步，" * 12
    args = dict(path="日程.ics", events=[dict(title=title, start="2026-12-20T10:00:00+08:00",
                                            remind_minutes=15), dict(title="全天", start="2026-12-21")])
    assert pending(w, "export_calendar", args)().kind == "ok"
    raw = (w.root / "日程.ics").read_bytes()
    assert max(map(len, raw.split(b"\r\n"))) <= 75
    unfolded = raw.replace(b"\r\n ", b"").decode()
    for expected in (title, "DTSTART:20261220T020000Z", "DTEND:20261220T030000Z",
                     "TRIGGER:-PT15M", "DTEND;VALUE=DATE:20261222"):
        assert expected in unfolded
    mail = dict(path="邀请.eml", to=["team@example.org"], subject="邀请", body="请核对日程。",
                attachments=["日程.ics"])
    send = pending(workspace("mail"), "draft_email", mail)
    assert not (w.root / mail["path"]).exists() and send().kind == "ok"
    msg = BytesParser(policy=policy.default).parsebytes((w.root / mail["path"]).read_bytes())
    assert (msg["X-Unsent"], str(msg["To"]), str(msg["Subject"])) == ("1", "team@example.org", "邀请")
    attachment, = msg.iter_attachments()
    assert attachment.get_filename() == "日程.ics" and attachment.get_payload(decode=True) == raw
    assert "请核对日程。" in file_preview(w.root, mail["path"])["text"]
    invalid = dict(mail, path="bad.eml", to=["someone\nCc: abc@example.org"])
    assert invoke(workspace("bad"), "draft_email", invalid).kind == "failed"


def test_calendar_refuses_changed_task_or_ambiguous_time(workspace):
    w = workspace("add")
    assert pending(w, "update_tasks", {"items": [dict(title="确认", due="2026-12-20")]})().kind == "ok"
    make = pending(workspace("ics"), "export_calendar", dict(path="due.ics", events=[dict(task_id=1)]))
    assert pending(workspace("edit"), "update_tasks", {"items": [dict(id=1, due="2026-12-22")]})().kind == "ok"
    assert make().kind == "failed" and not (w.root / "due.ics").exists()
    assert invoke(workspace("ambiguous"), "export_calendar", dict(
        path="local.ics", events=[dict(title="sync", start="2026-12-22T09:00:00")])).kind == "failed"
