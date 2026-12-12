import csv
from contextlib import closing
import json
import sqlite3

import pytest

from agentos.desktop_conversations import result_text
from agentos.local_files import LocalWorld, initialize, search_workspace
from agentos.queue import Claim
from agentos.tool_gate import approve


@pytest.fixture
def world(tmp_path):
    root = tmp_path / "工作区"
    root.mkdir()
    db = tmp_path / "desktop.sqlite3"
    initialize(db)
    return LocalWorld(db, Claim("run", "本地事务", root=str(root)))


def call(world, name, args, *, resume=False):
    return world.dispatch(
        run_id=world.run_id,
        operation_id="sample-write",
        call={"function": {"name": name, "arguments": json.dumps(args)}},
        previous_wait="needs_approval" if resume else "",
    )


def confirm(world, pending):
    assert pending.kind == "needs_approval"
    assert approve(world.db, world.run_id, "sample-write", json.loads(pending.content)["digest"])


def result(world):
    with closing(sqlite3.connect(world.db)) as db:
        return json.loads(
            db.execute("SELECT payload FROM local_results WHERE run_id=?", (world.run_id,)).fetchone()[
                0
            ]
        )


def test_literal_search_locations_and_refresh_at_delivery(world):
    folder = world.root / "纪要"
    folder.mkdir()
    (folder / "a.md").write_bytes(b"first\rSecond C++ meeting\r")
    (folder / "b.txt").write_bytes(b"C++\xff")
    (world.root / "outside.csv").write_bytes(b"C++")
    assert call(world, "search_workspace", {"query": "c++", "folder": "纪要"}).kind == "ok"
    assert not world.post("/task_completed")
    (folder / "c.txt").write_text("C++".lower(), encoding="utf-8")
    assert call(world, "finish_readonly", {"path": "."}).kind == "ok"
    out = result(world)
    assert (out["count"], out["scanned"], out["skipped"], out["matched_files"]) == (2, 2, 1, 2)
    assert [(x["source"], x["line"]) for x in out["citations"]] == [("纪要/a.md", 2), ("纪要/c.txt", 1)]
    assert "Second C++ meeting" in result_text(out)
    assert call(world, "search_workspace", {"query": "C++", "folder": ".."}).kind == "failed"


def test_search_reports_limits_and_empty_matches(world):
    for i in range(201):
        (world.root / f"{i:03}.txt").write_text("needle", encoding="utf-8")
    hits = search_workspace(world.root, "needle", ".")
    assert hits["capped"] and hits["count"] == 200 and len(hits["citations"]) == 50
    empty = search_workspace(world.root, "missing", ".")
    assert empty["count"] == 0 and not empty["citations"]


def test_group_stats_use_all_rows_and_exact_decimals(world):
    path = world.root / "费用.csv"
    path.write_bytes(("类别,金额\n" + "材料,0.10\n" * 108 + "文具,1.23\n").encode())
    world.read(path.name)
    args = dict(path=path.name, filters=[], group_by="类别", sum_column="金额", deliver=False)
    assert call(world, "aggregate_csv", args).kind == "ok"
    assert not world.post("/task_completed")
    assert call(world, "finish_readonly", {"path": path.name}).kind == "ok"
    out = result(world)
    assert out["matched"] == 109 and out["total"] == 109
    assert {g["label"]: (g["rows"], g["sum"]) for g in out["groups"]} == {
        "材料": (108, "10.80"),
        "文具": (1, "1.23"),
    }
    assert "10.80" in result_text(out)
    args.update(group_by="", filters=[{"column": "类别", "values": ["无"]}], deliver=True)
    assert call(world, "aggregate_csv", args).kind == "ok"
    assert result(world)["groups"] == [{"label": "全部", "rows": 0, "sum": "0"}]
    path.write_bytes("类别,金额\n材料,NaN".encode())
    world.read(path.name)
    assert call(world, "aggregate_csv", {**args, "filters": []}).kind == "failed"


def test_export_keeps_all_matching_rows_quotes_newlines_and_no_overwrite(world):
    src, dest = world.root / "明细.csv", world.root / "导出.csv"
    data = "姓名,备注\r\n" + 'A,"带,逗号\n和换行"\r\n' * 103 + "B,其他\r\n"
    src.write_bytes(data.encode("utf-8-sig"))
    world.read(src.name)
    args = dict(
        source=src.name,
        path=dest.name,
        filters=[{"column": "姓名", "values": ["A"]}],
        sort_by="",
        descending=False,
    )
    pending = call(world, "export_csv", args)
    assert not dest.exists()
    confirm(world, pending)
    assert call(world, "export_csv", args, resume=True).kind == "ok"
    with dest.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert rows == [{"姓名": "A", "备注": "带,逗号\n和换行"}] * 103
    assert result(world)["metadata"]["count"] == 103 and src.read_bytes() == data.encode("utf-8-sig")
    with pytest.raises(ValueError, match="已存在"):
        world.proposal("export_csv", args)
    src.write_text("数量\n10\n2\n-5\n0.2", encoding="utf-8")
    world.read(src.name)
    args.update(path="按数值排序.csv", filters=[], sort_by="数量")
    assert world.proposal("export_csv", args)["after"].splitlines() == ["数量", "-5", "0.2", "2", "10"]
    args["filters"] = [{"column": "数量", "values": ["0"]}]
    assert world.proposal("export_csv", args)["after"].splitlines() == ["数量"]


@pytest.mark.parametrize("changed", ["source", "destination"])
def test_export_checks_source_and_destination_again_after_approval(world, changed):
    src, dest = world.root / "原表.csv", world.root / "新表.csv"
    src.write_bytes(b"a\nx\n")
    world.read(src.name)
    args = dict(path=dest.name, source=src.name, filters=[], sort_by="", descending=False)
    confirm(world, call(world, "export_csv", args))
    (src if changed == "source" else dest).write_bytes(b"external")
    assert call(world, "export_csv", args, resume=True).kind == "failed"
    if changed == "destination":
        assert dest.read_bytes() == b"external"
    else:
        assert not dest.exists()


def test_append_preserves_bytes_and_replaying_approval_is_idempotent(world):
    path = world.root / "notes.txt"
    original = "a\r\nb".encode("utf-8-sig")
    path.write_bytes(original)
    args = dict(path=path.name, mode="append", content="c\nd")
    assert call(world, "write_note", args).kind == "failed"  # Must observe this version.
    world.read(path.name)
    pending = call(world, "write_note", args)
    assert path.read_bytes() == original
    confirm(world, pending)
    for _ in range(2):
        assert call(world, "write_note", args, resume=True).kind == "ok"
        assert path.read_bytes() == original + b"\r\nc\r\nd"
    assert result(world)["metadata"]["mode"] == "append"


def test_create_requires_confirmation_and_rejects_existing_or_external_target(world):
    dest = world.root / "备忘.md"
    create = dict(path=dest.name, mode="create", content="新正文")
    pending = call(world, "write_note", create)
    assert not dest.exists()
    confirm(world, pending)
    assert call(world, "write_note", create, resume=True).kind == "ok"
    assert dest.read_text(encoding="utf-8") == "新正文"
    with pytest.raises(ValueError, match="已存在"):
        world.proposal("write_note", create)
    with pytest.raises(ValueError):
        world.proposal("write_note", {**create, "path": "../越界.md"})
