"""Submit an offline example and inspect its persisted outcome."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from .demo import run_demo


def print_record(db: sqlite3.Connection, run_id: str) -> int:
    row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        print(f"找不到运行记录 {run_id}", file=sys.stderr)
        return 1
    record = dict(row)
    if record["result"] is not None:
        record["result"] = json.loads(record["result"])
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="日常事务 AgentOS 课程项目")
    parser.add_argument("--db", type=Path, default=Path(".agentos/runs.sqlite3"), help="运行记录数据库")
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="读取待办 CSV 并汇总未完成项")
    demo.add_argument("source", type=Path)
    show = commands.add_parser("show", help="按 ID 查看运行记录")
    show.add_argument("id")
    args = parser.parse_args(argv)

    if args.command == "show" and not args.db.is_file():
        print("尚无运行记录，请先运行 demo。", file=sys.stderr)
        return 1
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.db, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, source TEXT NOT NULL, status TEXT NOT NULL,
                started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                finished_at TEXT, result TEXT, error TEXT
            )
        """)
        if args.command == "show":
            return print_record(db, args.id)

        run_id = uuid4().hex
        db.execute("INSERT INTO runs(id, source, status) VALUES (?, ?, 'running')",
                   (run_id, str(args.source)))
        try:
            result = run_demo(args.source)
        except Exception as exc:
            db.execute("UPDATE runs SET status='failed', finished_at=CURRENT_TIMESTAMP, error=? WHERE id=?",
                       (str(exc), run_id))
            print_record(db, run_id)
            return 1
        db.execute("UPDATE runs SET status='succeeded', finished_at=CURRENT_TIMESTAMP, result=? WHERE id=?",
                   (json.dumps(result, ensure_ascii=False), run_id))
        return print_record(db, run_id)
