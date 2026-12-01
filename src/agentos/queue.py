"""SQLite 队列。调度事务与模型或工具执行分开。"""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from time import time
from uuid import uuid4


EXECUTION_STATUSES = {"paused", "completed", "stopped", "cancelled", "failed", "denied"}


@dataclass(frozen=True)
class Claim:
    run_id: str
    task_id: str


class TaskQueue:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        # 队列记录单独存放，避免 B1 resume 领取 B2 的暂停任务。
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS queue_runs (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL UNIQUE,
                    task_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    queued_at REAL NOT NULL,
                    claimed_at REAL,
                    finished_at REAL,
                    cancel_requested_at REAL,
                    stop_reason TEXT,
                    result TEXT
                );
                CREATE INDEX IF NOT EXISTS queue_runs_status_sequence
                    ON queue_runs (status, sequence);
                CREATE TABLE IF NOT EXISTS queue_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    max_concurrency INTEGER NOT NULL CHECK (max_concurrency >= 1)
                );
            """)

    def _connect(self):
        db = sqlite3.connect(self.path, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    def submit(self, task_id: str) -> str:
        if not task_id.strip():
            raise ValueError("任务 ID 不能为空")
        run_id = uuid4().hex
        with closing(self._connect()) as db:
            db.execute("""
                INSERT INTO queue_runs (run_id, task_id, status, queued_at)
                VALUES (?, ?, 'queued', ?)
            """, (run_id, task_id, time()))
        return run_id

    def status(self, run_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("""
                SELECT queued.*,
                    CASE WHEN queued.status = 'queued' THEN (
                        SELECT COUNT(*) FROM queue_runs
                        WHERE status = 'queued' AND sequence <= queued.sequence
                    ) END AS queue_position
                FROM queue_runs AS queued WHERE queued.run_id = ?
            """, (run_id,)).fetchone()
        if row is None:
            return None
        record = dict(row)
        if record["result"] is not None:
            record["result"] = json.loads(record["result"])
        claimed_at = record["claimed_at"]
        record["queue_wait_seconds"] = None if claimed_at is None else max(0, claimed_at - record["queued_at"])
        return record

    def cancel(self, run_id: str) -> dict | None:
        now = time()
        with closing(self._connect()) as db:
            db.execute("""
                UPDATE queue_runs SET
                    cancel_requested_at = COALESCE(cancel_requested_at, :now),
                    finished_at = CASE WHEN status = 'queued' THEN :now ELSE finished_at END,
                    stop_reason = CASE WHEN status = 'queued' THEN 'cancelled' ELSE stop_reason END,
                    status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE status END
                WHERE run_id = :run_id AND status IN ('queued', 'running')
            """, {"now": now, "run_id": run_id})
        return self.status(run_id)

    def is_cancelled(self, run_id: str) -> bool:
        with closing(self._connect()) as db:
            row = db.execute("""
                SELECT cancel_requested_at FROM queue_runs WHERE run_id = ?
            """, (run_id,)).fetchone()
        return row is not None and row["cancel_requested_at"] is not None

    def claim(self, max_concurrency: int) -> Claim | None:
        if type(max_concurrency) is not int or max_concurrency < 1:
            raise ValueError("并发上限必须是正整数")
        with closing(self._connect()) as db, db:
            # 两个工作进程不能同时看到同一个空名额。
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                INSERT INTO queue_settings (id, max_concurrency) VALUES (1, ?)
                ON CONFLICT (id) DO NOTHING
            """, (max_concurrency,))
            limit = db.execute("SELECT max_concurrency FROM queue_settings WHERE id = 1").fetchone()[0]
            if limit != max_concurrency:
                raise ValueError(f"此数据库的并发上限已设为 {limit}，各 worker 必须使用同一上限")
            rows = db.execute("""
                UPDATE queue_runs SET status = 'running', claimed_at = ?
                WHERE sequence = (
                    SELECT sequence FROM queue_runs WHERE status = 'queued' ORDER BY sequence LIMIT 1
                ) AND (SELECT COUNT(*) FROM queue_runs WHERE status = 'running') < ?
                RETURNING run_id, task_id
            """, (time(), limit)).fetchall()
        return Claim(**dict(rows[0])) if rows else None

    def run_one(self, execute, *, max_concurrency: int) -> dict | None:
        """领取一项，传入持久取消查询，并保存执行层返回的完整结果。"""
        claim = self.claim(max_concurrency)
        if claim is None:
            return None
        try:
            result = execute(claim, self.is_cancelled)
            status = result["status"]
            reason = result["stop_reason"]
            if (result["run_id"] != claim.run_id or result["task_id"] != claim.task_id
                    or status not in EXECUTION_STATUSES or not isinstance(reason, str)):
                raise ValueError("执行结果与领取记录不匹配")
            payload = json.dumps(result, ensure_ascii=False, allow_nan=False)
        except Exception as exc:
            status = "failed"
            reason = "executor_error"
            payload = json.dumps({
                "run_id": claim.run_id, "task_id": claim.task_id, "status": status,
                "stop_reason": reason, "error_type": type(exc).__name__,
            })
        # 暂停释放名额，保留检查点等执行结果，留待恢复流程接线。
        finished_at = None if status == "paused" else time()
        with closing(self._connect()) as db:
            db.execute("""
                UPDATE queue_runs SET status = ?, stop_reason = ?, result = ?, finished_at = ?
                WHERE run_id = ? AND status = 'running'
            """, (status, reason, payload, finished_at, claim.run_id))
        return self.status(claim.run_id)


def simulate(claim: Claim, is_cancelled) -> dict:
    cancelled = is_cancelled(claim.run_id)
    return {
        "run_id": claim.run_id,
        "task_id": claim.task_id,
        "mode": "simulation",
        "status": "cancelled" if cancelled else "completed",
        "stop_reason": "cancelled" if cancelled else "simulated_success",
    }
