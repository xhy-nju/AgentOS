"""Workspace-local personal tasks, independent of the agent's execution queue."""
from collections import Counter
from datetime import date
import unicodedata

from .tool_gate import encode
from .workspace_paths import checksum

STATES = ("待办", "进行中", "已完成")
BOARD_SCHEMA = """CREATE TABLE IF NOT EXISTS desktop_tasks (
    root TEXT NOT NULL, id INTEGER NOT NULL, title TEXT NOT NULL, owner TEXT NOT NULL,
    due TEXT NOT NULL, status TEXT NOT NULL, source TEXT NOT NULL, line INTEGER NOT NULL,
    quote TEXT NOT NULL, PRIMARY KEY(root,id))"""


def single_line(value, maximum=160, *, optional=False):
    if not isinstance(value, str) or len(value) > maximum or any(ord(c) < 32 for c in value):
        raise ValueError("字段需要单行文本，且不能超过长度限制")
    value = value.strip()
    if not value and not optional:
        raise ValueError("缺少必填内容")
    return value


def iso_day(value):
    if value and (not isinstance(value, str) or date.fromisoformat(value).isoformat() != value):
        raise ValueError("日期格式应为 YYYY-MM-DD")
    if not isinstance(value, str):
        raise ValueError("日期必须为文本")
    return value


def key(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def board_rows(db, root):
    return [dict(row) for row in db.execute(
        "SELECT id,title,owner,due,status,source,line,quote FROM desktop_tasks WHERE root=? ORDER BY id",
        (str(root),))]


def select_tasks(rows, filters):
    status = filters.get("status", "")
    owner = single_line(filters.get("owner", ""), optional=True)
    until = iso_day(filters.get("due_before", ""))
    if status and status not in STATES:
        raise ValueError("未知待办状态")
    return sorted((r for r in rows if (not status or r["status"] == status)
                   and (not owner or key(r["owner"]) == key(owner))
                   and (not until or r["due"] and r["due"] <= until)),
                  key=lambda r: (r["status"] == "已完成", r["due"] or "9999", r["id"]))


def describe(row):
    details = [f'#{row["id"]} {row["title"]}', row["status"], row["owner"], row["due"]]
    if row["source"]:
        details.append(f'{row["source"]} · 第 {row["line"]} 行')
    return " · ".join(item for item in details if item)


def board_plan(db, world, args):
    rows = board_rows(db, world.root)
    items = args["items"]
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValueError("每次可处理 1–100 个待办")
    cited = Counter((item.get("source"), item.get("line")) for item in items
                    if isinstance(item, dict) and "source" in item and item.get("id") is None)
    by_id = {r["id"]: r for r in rows}
    next_id = max(by_id, default=0) + 1
    changed, skipped, lines, sources, notes = [], 0, [], {}, {}
    for item in items:
        if not isinstance(item, dict) or set(item) - {"id", "title", "owner", "due", "status", "source", "line"}:
            raise ValueError("待办字段无效")
        number = item.get("id")
        existing = None
        if number is not None:
            if type(number) is not int or number not in by_id:
                raise ValueError("待办编号不存在，请先查看任务板")
            existing = by_id[number]
        row = dict(existing or dict(id=next_id, title="", owner="", due="", status="待办", source="", line=0, quote=""))
        for field in ("title", "owner", "due", "status"):
            if field in item:
                row[field] = single_line(item[field], optional=field in {"owner", "due"})
        iso_day(row["due"])
        if not row["title"] or row["status"] not in STATES:
            raise ValueError("待办需要标题及有效状态")
        if "source" in item or "line" in item:
            source, line = item["source"], item["line"]
            if source not in notes:
                _, note, sources[source] = world.observed(source, {".md", ".txt"})
                notes[source] = note.splitlines()
            if type(line) is not int or not 1 <= line <= len(notes[source]) or not notes[source][line-1].strip():
                raise ValueError("来源必须指向已读笔记中的非空行")
            row.update(source=source, line=line, quote=notes[source][line-1].strip())
        if not existing:
            duplicate = next((r for r in by_id.values()
                              if key(r["title"]) == key(row["title"])
                              and key(r["owner"]) == key(row["owner"])), None)
            # A model can paraphrase a re-import. Use a unique original line as
            # a second identity, but preserve distinct actions sharing one line.
            origin = (row["source"], row["line"])
            if not duplicate and row["source"] and cited[origin] == 1:
                matches = [r for r in rows if (r["source"], r["line"]) == origin and r["quote"] == row["quote"]]
                if len(matches) == 1:
                    duplicate = matches[0]
            if duplicate:
                skipped += 1
                lines.append("跳过已有 · " + describe(duplicate))
                continue
            next_id += 1
        if existing == row:
            skipped += 1
            lines.append("无需更改 · " + describe(row))
            continue
        if existing:
            lines.append("原记录 · " + describe(existing))
        lines.append(("更新 · " if existing else "新增 · ") + describe(row))
        by_id[row["id"]] = row
        changed.append(row)
    return dict(path="任务板", title="更新任务板", preview="\n".join(lines), changes=changed, skipped=skipped,
                original=checksum(encode(rows).encode()), sources=sources)


def save_tasks(db, root, rows):
    db.executemany("""INSERT OR REPLACE INTO desktop_tasks
        (root,id,title,owner,due,status,source,line,quote)
        VALUES (:root,:id,:title,:owner,:due,:status,:source,:line,:quote)""",
                   (dict(row, root=str(root)) for row in rows))
