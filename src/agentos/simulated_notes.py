"""可重置的笔记故障环境；日志独立记录实际写入，供实验核验。"""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

import httpx


FAULT_POINT = "after_commit_before_response"


def _text(value, name, *, allow_empty=False):
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        expected = "a string" if allow_empty else "a non-empty string"
        raise ValueError(f"{name} must be {expected}.")


class SimulatedNotes:
    """打开持久环境，显式调用 reset 开始新实验。"""

    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS environment (
                    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                    environment_id TEXT NOT NULL,
                    drop_next_response INTEGER NOT NULL CHECK(drop_next_response IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS notes (
                    note_id TEXT PRIMARY KEY, content TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS write_log (
                    sequence INTEGER PRIMARY KEY,
                    environment_id TEXT NOT NULL, run_id TEXT NOT NULL,
                    operation_id TEXT NOT NULL, note_id TEXT NOT NULL,
                    before_content TEXT NOT NULL, after_content TEXT NOT NULL,
                    response_dropped INTEGER NOT NULL, fault_point TEXT,
                    committed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                );
            """)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _environment(db):
        row = db.execute("SELECT * FROM environment WHERE singleton = 1").fetchone()
        if row is None:
            raise RuntimeError("Call reset(notes) before using a new environment.")
        return row

    @property
    def environment_id(self):
        with closing(self._connect()) as db:
            return self._environment(db)["environment_id"]

    def reset(self, notes):
        """在同一事务中重置笔记、清空日志并关闭故障。"""
        for note_id, content in notes.items():
            _text(note_id, "note_id")
            _text(content, "content", allow_empty=True)
        environment_id = uuid4().hex
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM notes")
            db.execute("DELETE FROM write_log")
            db.executemany("INSERT INTO notes VALUES (?, ?)", notes.items())
            db.execute("INSERT OR REPLACE INTO environment VALUES (1, ?, 0)", (environment_id,))
        return environment_id

    def set_drop_response_once(self, enabled=True):
        """设置下一次有效更新的一次性丢响应开关。"""
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a bool.")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._environment(db)
            db.execute("UPDATE environment SET drop_next_response = ? WHERE singleton = 1", (int(enabled),))

    def show_note(self, note_id):
        _text(note_id, "note_id")
        with closing(self._connect()) as db:
            self._environment(db)
            row = db.execute("SELECT note_id, content FROM notes WHERE note_id = ?", (note_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown note: {note_id}")
        return dict(row)

    def update_note(self, note_id, content, *, run_id, operation_id):
        """先提交笔记和日志，再按开关模拟超时。"""
        for name, value in (("note_id", note_id), ("run_id", run_id), ("operation_id", operation_id)):
            _text(value, name)
        _text(content, "content", allow_empty=True)
        with closing(self._connect()) as db, db:
            # 串行写入，确保一次故障只由一个更新消耗。
            db.execute("BEGIN IMMEDIATE")
            environment = self._environment(db)
            note = db.execute("SELECT content FROM notes WHERE note_id = ?", (note_id,)).fetchone()
            if note is None:
                raise KeyError(f"Unknown note: {note_id}")
            dropped = bool(environment["drop_next_response"])
            db.execute("UPDATE notes SET content = ? WHERE note_id = ?", (content, note_id))
            db.execute("""
                INSERT INTO write_log (environment_id, run_id, operation_id, note_id,
                                       before_content, after_content, response_dropped, fault_point)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (environment["environment_id"], run_id, operation_id, note_id,
                  note["content"], content, int(dropped), FAULT_POINT if dropped else None))
            db.execute("UPDATE environment SET drop_next_response = 0 WHERE singleton = 1")
        # 提交后再报超时，避免事务回滚。
        if dropped:
            raise httpx.ReadTimeout("Simulated note response lost after commit.")
        return {"note_id": note_id, "content": content}

    def tool(self, name, arguments, *, run_id, operation_id):
        """通过 call_api 读取或更新笔记，不开放日志和故障开关。"""
        args = json.loads(arguments)
        if (
            name != "call_api" or not isinstance(args, dict)
            or set(args) != {"app", "api", "params"} or args["app"] != "simple_note"
        ):
            raise ValueError("Expected call_api for simple_note with app, api and params.")
        params = args["params"]
        if not isinstance(params, dict):
            raise ValueError("params must be an object.")
        if args["api"] == "show_note" and set(params) == {"note_id"}:
            return self.show_note(**params)
        if args["api"] == "update_note" and set(params) == {"note_id", "content"}:
            return self.update_note(**params, run_id=run_id, operation_id=operation_id)
        raise ValueError("Unknown API or invalid parameters.")

    @property
    def write_count(self):
        """按已提交日志统计实际写入次数。"""
        with closing(self._connect()) as db:
            return db.execute("SELECT COUNT(*) FROM write_log").fetchone()[0]

    def write_log(self):
        """返回供实验核验的日志副本。"""
        with closing(self._connect()) as db:
            return [dict(row) for row in db.execute("SELECT * FROM write_log ORDER BY sequence")]
