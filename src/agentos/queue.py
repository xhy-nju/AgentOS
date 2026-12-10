"""SQLite 队列。调度事务与模型或工具执行分开。"""

import json
import sqlite3
from contextlib import ExitStack, closing
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from time import time
from uuid import uuid4

from .pilot import MAX_STEPS, MAX_TOOLS

EXECUTION_STATUSES = {"paused", "completed", "stopped", "cancelled", "failed", "denied"}


@dataclass(frozen=True)
class Claim:
    run_id: str
    task_id: str
    checkpoint_id: str | None = None
    root: str | None = None
    world_url: str | None = None
    online_config: dict | None = None


def wake_approved(db, run_id):
    """Called in the transaction that records approval or publishes the pause."""
    row = db.execute("""SELECT result FROM queue_runs WHERE run_id=? AND executor IN ('note-replay','online','local-files')
                        AND status='paused' AND stop_reason='needs_approval'
                        AND cancel_requested_at IS NULL""", (run_id,)).fetchone()
    if not row:
        return
    result = json.loads(row["result"])
    if not result.get("checkpoint_id"):
        return
    digest = json.loads(result["detail"])["digest"]
    db.execute("""UPDATE queue_runs SET status='queued', stop_reason=NULL, ready_at=?,
                  ready_order=(SELECT MAX(ready_order)+1 FROM queue_runs)
                  WHERE run_id=? AND EXISTS (
                      SELECT 1 FROM tool_operations WHERE run_id=? AND op_id=? AND digest=? AND state='approved'
                  )""", (time(), run_id, run_id, result["operation_id"], digest))


class TaskQueue:
    def __init__(self, path: Path):
        self.path = path
        self._claims = {}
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
            # Upgrade the first-week database atomically, including existing wait times.
            with db:
                db.execute("BEGIN IMMEDIATE")
                fields = {row["name"] for row in db.execute("PRAGMA table_info(queue_runs)")}
                if "online_config" not in fields:
                    db.execute("ALTER TABLE queue_runs ADD COLUMN online_config TEXT")
                if "executor" not in fields:
                    for declaration in ("executor TEXT NOT NULL DEFAULT 'simulate'", "root TEXT", "world_url TEXT",
                                        "ready_order INTEGER", "ready_at REAL", "wait_seconds REAL",
                                        "managed INTEGER NOT NULL DEFAULT 0"):
                        db.execute(f"ALTER TABLE queue_runs ADD COLUMN {declaration}")
                    db.execute("""UPDATE queue_runs SET ready_order=sequence, ready_at=queued_at,
                                  wait_seconds=MAX(0, claimed_at-queued_at)""")
                if "conversation_id" not in fields:
                    db.execute("ALTER TABLE queue_runs ADD COLUMN conversation_id TEXT")
                    db.execute("UPDATE queue_runs SET conversation_id=run_id WHERE executor='local-files'")
                db.execute("""CREATE INDEX IF NOT EXISTS queue_conversation_turns
                              ON queue_runs(conversation_id, sequence) WHERE executor='local-files'""")
                db.execute("""CREATE TABLE IF NOT EXISTS queue_segments (
                    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, result TEXT NOT NULL)""")
                db.execute("CREATE INDEX IF NOT EXISTS queue_segments_run ON queue_segments(run_id, id)")
                if "executor" not in fields:
                    db.execute("""INSERT INTO queue_segments(run_id, result)
                                  SELECT run_id, result FROM queue_runs WHERE result IS NOT NULL""")

    def _connect(self):
        db = sqlite3.connect(self.path, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    def submit(self, task_id: str, *, executor="simulate", root=None, world_url=None, split="train",
               max_steps=MAX_STEPS, max_tools=MAX_TOOLS, max_seconds=180, write_approval="manual", extended=False,
               no_thinking=False, compact_reads=False, program=False, full_suite=False, after_run=None) -> str:
        if not task_id.strip():
            raise ValueError("任务 ID 不能为空")
        online_config = None
        if executor == "online":
            from .online import OnlineConfig
            if not root or not world_url:
                raise ValueError("在线执行需要 AppWorld 地址及本地目录")
            root = str(Path(root).resolve())
            config = OnlineConfig.for_task(task_id, root, split, max_steps, max_tools, max_seconds,
                                           write_approval=write_approval, extended=extended, world_url=world_url,
                                           no_thinking=no_thinking, compact_reads=compact_reads,
                                           program=program, full_suite=full_suite)
            online_config = json.dumps(asdict(config), allow_nan=False)
        elif executor == "note-replay":
            from .note_replay import TASK
            if task_id != TASK or not root or not world_url:
                raise ValueError(f"笔记回放需要任务 {TASK}、AppWorld 地址及本地目录")
            root = str(Path(root).resolve())
        elif executor == "local-files":
            if not root or not Path(root).is_dir():
                raise ValueError("请选择存在的工作目录")
            root = str(Path(root).resolve())
        elif executor != "simulate":
            raise ValueError("未知执行器")
        run_id = uuid4().hex
        if after_run is not None and executor != "local-files":
            raise ValueError("只有桌面任务支持追加对话")
        conversation = run_id if executor == "local-files" else None
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if after_run is not None:
                prior = db.execute("""SELECT conversation_id FROM queue_runs
                    WHERE run_id=? AND executor='local-files' AND root=?""", (after_run, root)).fetchone()
                if not prior:
                    raise ValueError("当前工作目录中没有这段对话")
                conversation = prior["conversation_id"]
                latest = db.execute("""SELECT run_id, status FROM queue_runs
                    WHERE conversation_id=? AND executor='local-files' ORDER BY sequence DESC LIMIT 1""",
                    (conversation,)).fetchone()
                if latest["run_id"] != after_run:
                    raise ValueError("对话已有新消息，请查看最新一轮后再发送")
                if latest["status"] in {"queued", "running", "paused"}:
                    raise ValueError("请先完成或取消上一轮，再继续对话")
            db.execute("""
                INSERT INTO queue_runs (run_id, task_id, status, queued_at, ready_at, ready_order,
                                        executor, root, world_url, online_config, conversation_id)
                SELECT :run, :task, 'queued', :now, :now, COALESCE(MAX(ready_order), 0)+1,
                       :executor, :root, :url, :config, :conversation FROM queue_runs
            """, dict(run=run_id, task=task_id, now=time(), executor=executor, root=root, url=world_url,
                      config=online_config, conversation=conversation))
        return run_id

    def status(self, run_id: str) -> dict | None:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            row = db.execute("""
                SELECT queued.*,
                    CASE WHEN queued.status = 'queued' THEN (
                        SELECT COUNT(*) FROM queue_runs
                        WHERE status = 'queued' AND ready_order <= queued.ready_order
                    ) END AS queue_position
                FROM queue_runs AS queued WHERE queued.run_id = ?
            """, (run_id,)).fetchone()
            segments = [json.loads(item[0]) for item in db.execute(
                "SELECT result FROM queue_segments WHERE run_id=? ORDER BY id", (run_id,))]
        if row is None:
            return None
        record = dict(row)
        if record["online_config"] is not None:
            record["online_config"] = json.loads(record["online_config"])
        if record["result"] is not None:
            record["result"] = json.loads(record["result"])
        record["segments"] = segments
        record["queue_wait_seconds"] = record.pop("wait_seconds")
        record.pop("managed")
        return record

    def workspace_runs(self, root):
        with closing(self._connect()) as db:
            return [dict(row) for row in db.execute("""
                SELECT run_id, conversation_id, task_id, status, stop_reason, queued_at,
                       MAX(queued_at, COALESCE(claimed_at,0), COALESCE(finished_at,0),
                           COALESCE(ready_at,0), COALESCE(cancel_requested_at,0)) AS updated_at FROM queue_runs
                WHERE executor='local-files' AND root=? ORDER BY sequence DESC
            """, (str(Path(root).resolve()),))]

    def cancel(self, run_id: str) -> dict | None:
        now = time()
        with closing(self._connect()) as db:
            db.execute("""
                UPDATE queue_runs SET
                    cancel_requested_at = COALESCE(cancel_requested_at, :now),
                    finished_at = CASE WHEN status != 'running' THEN :now ELSE finished_at END,
                    stop_reason = CASE WHEN status != 'running' THEN 'cancelled' ELSE stop_reason END,
                    status = CASE WHEN status != 'running' THEN 'cancelled' ELSE status END
                WHERE run_id = :run_id AND status IN ('queued', 'running', 'paused')
            """, {"now": now, "run_id": run_id})
        return self.status(run_id)

    def is_cancelled(self, run_id: str) -> bool:
        with closing(self._connect()) as db:
            row = db.execute("""
                SELECT cancel_requested_at FROM queue_runs WHERE run_id = ?
            """, (run_id,)).fetchone()
        return row is not None and row["cancel_requested_at"] is not None

    def _owner_lock(self, run_id):
        directory = self.path.with_name(self.path.name + ".queue-locks")
        directory.mkdir(exist_ok=True)
        lock_name = sha256(run_id.encode()).hexdigest() + ".db"
        lock = sqlite3.connect(directory / lock_name, timeout=0)
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.Error:
            lock.close()
            raise
        return lock

    def _recover(self, db, legacy_exited=None):
        recovered = []
        rows = db.execute("""SELECT run_id, task_id, result FROM queue_runs WHERE status='running'
                             AND (managed=1 OR run_id=?)""", (legacy_exited,)).fetchall()
        for row in rows:
            try:
                lock = self._owner_lock(row["run_id"])
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    continue
                raise
            with closing(lock):
                # An interrupted external write may already have taken effect.
                previous = json.loads(row["result"]) if row["result"] else {}
                # A reconciliation worker may die between the terminal graph
                # checkpoint and the queue commit. Keep its original review anchor.
                anchor = previous if previous.get("stop_reason") == "needs_review" else {}
                result = {**anchor, "run_id": row["run_id"], "task_id": row["task_id"],
                          "status": "paused", "stop_reason": "needs_review", "detail": "worker_exited"}
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='tool_operations'").fetchone():
                    result["operations"] = [dict(op) for op in db.execute(
                        "SELECT op_id, state FROM tool_operations WHERE run_id=? ORDER BY op_id", (row["run_id"],))]
                self._record(db, result)
                recovered.append(row["run_id"])
        return recovered

    def recover(self, *, legacy_exited=None):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if legacy_exited and not db.execute("""SELECT 1 FROM queue_runs WHERE run_id=?
                    AND status='running' AND managed=0""", (legacy_exited,)).fetchone():
                raise ValueError("该 ID 没有旧版 worker 遗留的 running 记录")
            return self._recover(db, legacy_exited)

    def reconcile(self, run_id: str, checkpoint_id: str) -> dict:
        """Schedule one checked note recovery, or adopt a previously verified terminal graph."""
        from .runtime import inspect_review_checkpoint

        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT task_id, result FROM queue_runs WHERE run_id=? AND status='paused'
                AND stop_reason='needs_review' AND executor IN ('note-replay','online')
                AND cancel_requested_at IS NULL""", (run_id,)).fetchone()
            pause = json.loads(row["result"]) if row else {}
            if (not row or pause.get("run_id") != run_id or pause.get("task_id") != row["task_id"]
                    or not checkpoint_id or pause.get("checkpoint_id") != checkpoint_id
                    or not pause.get("world_state_id") or not pause.get("operation_id")):
                raise ValueError("任务当前没有匹配的待核查暂停点")
            has_ops = db.execute("SELECT 1 FROM sqlite_master WHERE name='tool_operations'").fetchone()
            op = db.execute("""SELECT state, result, request FROM tool_operations
                WHERE run_id=? AND op_id=? AND observed_difference=1""",
                (run_id, pause["operation_id"])).fetchone() if has_ops else None
            request = json.loads(op["request"]) if op else {}
            if request.get("api") != "simple_note.update_note" or "note_id" not in request:
                raise ValueError("缺少可供核验的笔记写入记录")
            verified = op["state"] == "done" and json.loads(op["result"] or "null") == {
                "verified": True, "note_id": request["note_id"]}
            if op["state"] != "in_flight" and not verified:
                raise ValueError("写入记录不支持核验恢复")
            terminal = inspect_review_checkpoint(self.path, pause, verified=verified)
            if terminal is None:
                db.execute("""UPDATE queue_runs SET status='queued', stop_reason=NULL, ready_at=?,
                    ready_order=(SELECT MAX(ready_order)+1 FROM queue_runs) WHERE run_id=?""", (time(), run_id))
            else:
                self._record(db, terminal, from_status="paused")
        return self.status(run_id)

    def claim(self, max_concurrency: int, *, executor="simulate", model_identity=None) -> Claim | None:
        """Hold a raw reservation on this queue instance; run_one also records its outcome."""
        reservation = self._claim(max_concurrency, executor, model_identity)
        if reservation:
            claim, lock = reservation
            self._claims[claim.run_id] = lock
            return claim
        return None

    def _claim(self, max_concurrency, executor, model_identity=None):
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
            self._recover(db)
            row = db.execute("""
                SELECT run_id, task_id, root, world_url, result, online_config FROM queue_runs
                WHERE status='queued' AND executor=:executor
                  AND (:executor!='online' OR (json_extract(online_config,'$.model')=:model
                       AND json_extract(online_config,'$.base_url')=:base))
                  AND (SELECT COUNT(*) FROM queue_runs WHERE status='running') < :limit
                  AND (:executor='simulate' OR NOT EXISTS (
                      SELECT 1 FROM queue_runs WHERE status='running' AND executor IN ('note-replay','online')))
                ORDER BY ready_order LIMIT 1
            """, {"executor": executor, "limit": limit, "model": model_identity[0] if model_identity else None,
                  "base": model_identity[1] if model_identity else None}).fetchone()
            if row is None:
                return None
            run_id = row["run_id"]
            checkpoint = json.loads(row["result"])["checkpoint_id"] if row["result"] else None
            lock = self._owner_lock(run_id)
            try:
                db.execute("""UPDATE queue_runs SET status='running', claimed_at=:now, managed=1,
                              wait_seconds=COALESCE(wait_seconds, 0)+MAX(0,:now-ready_at)
                              WHERE run_id=:run""", {"now": time(), "run": run_id})
                db.commit()
            except BaseException:
                lock.close()
                raise
            config = json.loads(row["online_config"]) if row["online_config"] else None
            return Claim(run_id, row["task_id"], checkpoint, row["root"], row["world_url"], config), lock

    @staticmethod
    def _record(db, result, *, from_status="running"):
        status, reason, run_id = result["status"], result["stop_reason"], result["run_id"]
        payload = json.dumps(result, ensure_ascii=False, allow_nan=False)
        updated = db.execute("""UPDATE queue_runs SET status=?, stop_reason=?, result=?, finished_at=?, managed=0
                      WHERE run_id=? AND status=?""",
                   (status, reason, payload, None if status == "paused" else time(), run_id, from_status))
        if updated.rowcount != 1:
            raise ValueError("队列状态已变化，无法记录执行结果")
        db.execute("INSERT INTO queue_segments(run_id, result) VALUES (?, ?)", (run_id, payload))

    def _execute(self, claim, execute, executor):
        try:
            result = execute(claim, self.is_cancelled)
            status = result["status"]
            reason = result["stop_reason"]
            if (result["run_id"] != claim.run_id or result["task_id"] != claim.task_id
                    or status not in EXECUTION_STATUSES or not isinstance(reason, str)):
                raise ValueError("执行结果与领取记录不匹配")
            json.dumps(result, allow_nan=False)
            return result
        except Exception as exc:
            review = executor in {"note-replay", "online"}
            return {"run_id": claim.run_id, "task_id": claim.task_id, "status": "paused" if review else "failed",
                    "stop_reason": "needs_review" if review else "executor_error", "error_type": type(exc).__name__}

    def run_one(self, execute, *, max_concurrency: int, executor="simulate", model_identity=None) -> dict | None:
        """领取一项，传入持久取消查询，并保存执行层返回的完整结果。"""
        reservation = self._claim(max_concurrency, executor, model_identity)
        if reservation is None:
            return None
        claim, lock = reservation
        with ExitStack() as ownership:
            ownership.callback(lock.close)
            result = self._execute(claim, execute, executor)
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if claim.checkpoint_id and result.get("error_type") and result["stop_reason"] == "needs_review":
                    previous = json.loads(db.execute("SELECT result FROM queue_runs WHERE run_id=?",
                                                     (claim.run_id,)).fetchone()[0])
                    if previous["stop_reason"] == "needs_review":
                        result = {**previous, **result}
                self._record(db, result)
                if result["status"] == "paused":
                    db.execute("""UPDATE queue_runs SET status='cancelled', stop_reason='cancelled', finished_at=?
                                  WHERE run_id=? AND cancel_requested_at IS NOT NULL""", (time(), claim.run_id))
                    if result["stop_reason"] == "needs_approval":
                        wake_approved(db, claim.run_id)
                # Release before the queue commit makes the resumed run claimable.
                ownership.close()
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
