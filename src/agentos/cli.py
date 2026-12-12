"""Run a local example or an AppWorld task and inspect its persisted outcome."""

import argparse
from contextlib import ExitStack, closing
import json
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from .pilot import MAX_STEPS, MAX_TOOLS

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


def run_queue_command(args: argparse.Namespace) -> int:
    from .queue import TaskQueue, simulate

    if args.command in {"status", "cancel", "reconcile"} and not args.db.is_file():
        print(f"找不到队列运行记录 {args.id}", file=sys.stderr)
        return 1
    try:
        queue = TaskQueue(args.db)
        if args.command == "submit":
            options = dict(root=args.root, world_url=args.world_url) if args.executor != "simulate" else {}
            for name in ("split", "max_steps", "max_tools", "max_seconds", "write_approval", "extended",
                         "no_thinking", "compact_reads", "program", "full_suite"):
                if hasattr(args, name):
                    if args.executor != "online":
                        raise ValueError("提交时的集合与预算选项需要 --executor online")
                    options[name] = getattr(args, name)
            result = {"run_id": queue.submit(args.task_id, executor=args.executor, **options)}
        elif args.command == "worker":
            with ExitStack() as resources:
                identity = None
                if args.executor == "online":
                    from .online import online_worker
                    execute, identity = resources.enter_context(online_worker(args.db))
                elif args.executor == "note-replay":
                    from .note_replay import run_segment

                    def execute(claim, is_cancelled):
                        return run_segment(args.db, Path(claim.root), claim.world_url, claim.run_id,
                                           claim.checkpoint_id, is_cancelled=is_cancelled)
                else:
                    execute = simulate
                result = []
                while (record := queue.run_one(execute, max_concurrency=args.max_concurrency,
                                               executor=args.executor, model_identity=identity)) is not None:
                    result.append(record)
                    if args.once:
                        break
        elif args.command == "recover":
            result = {"needs_review": queue.recover(legacy_exited=args.legacy_exited)}
        elif args.command == "reconcile":
            result = queue.reconcile(args.id, args.checkpoint_id)
        else:
            result = queue.cancel(args.id) if args.command == "cancel" else queue.status(args.id)
            if result is None:
                print(f"找不到队列运行记录 {args.id}", file=sys.stderr)
                return 1
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="日常事务 AgentOS 课程项目")
    parser.add_argument("--db", type=Path, default=Path(".agentos/runs.sqlite3"), help="运行记录数据库")
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="读取待办 CSV 并汇总未完成项")
    demo.add_argument("source", type=Path)
    show = commands.add_parser("show", help="按 ID 查看运行记录")
    show.add_argument("id")
    submit = commands.add_parser("submit", help="将任务持久化入队并返回运行 ID")
    submit.add_argument("task_id")
    submit.add_argument("--executor", choices=["simulate", "note-replay", "online"], default="simulate")
    submit.add_argument("--split", choices=["train", "dev", "test_normal"], default=argparse.SUPPRESS)
    catalogs = submit.add_mutually_exclusive_group()
    catalogs.add_argument("--extended", action="store_true", default=argparse.SUPPRESS, help="使用本机 12 题扩展评测清单")
    catalogs.add_argument("--full-suite", action="store_true", default=argparse.SUPPRESS, help="使用正式本地评测的冻结工具目录")
    submit.add_argument("--program", action="store_true", default=argparse.SUPPRESS, help="启用带工具网关的持久 Python 笔记本")
    submit.add_argument("--no-thinking", action="store_true", default=argparse.SUPPRESS,
                        help="关闭 DeepSeek Flash 思考以减少逐轮输出，随任务保存")
    submit.add_argument("--compact-reads", action="store_true", default=argparse.SUPPRESS,
                        help="实验选项：普通扩展任务以列名和数据行返回符合条件的只读列表")
    submit.add_argument("--max-steps", type=int, default=argparse.SUPPRESS, help="在线模型请求上限，默认 18")
    submit.add_argument("--max-tools", type=int, default=argparse.SUPPRESS, help="在线工具请求上限，默认 32")
    submit.add_argument("--max-seconds", type=float, default=argparse.SUPPRESS, help="在线任务累计执行时限，默认 180 秒")
    submit.add_argument("--write-approval", choices=["manual", "preauthorized"], default=argparse.SUPPRESS,
                        help="笔记写入授权方式：manual（默认人工审批）或 preauthorized（标准对照预授权）")
    submit.add_argument("--root", type=Path, default=Path(".appworld"), help="AppWorld 共用的本地环境锁目录")
    submit.add_argument("--world-url", default="http://127.0.0.1:8901")
    status = commands.add_parser("status", help="按运行 ID 查询队列状态")
    status.add_argument("id")
    cancel = commands.add_parser("cancel", help="取消排队任务或向运行中任务请求取消")
    cancel.add_argument("id")
    recover = commands.add_parser("recover", help="释放已退出工作进程的名额，将中断的任务送交核查")
    recover.add_argument("--legacy-exited", metavar="RUN_ID", help="确认旧版 worker 已退出，释放该旧记录")
    reconcile = commands.add_parser("reconcile", help="将待核查的笔记交给 worker 核验，或同步已核实的历史终态")
    reconcile.add_argument("id", help="运行 ID")
    reconcile.add_argument("checkpoint_id", help="status 返回的当前待核查检查点 ID")
    worker = commands.add_parser("worker", help="顺序领取指定执行器的任务，队列为空时退出")
    mode = worker.add_mutually_exclusive_group(required=True)
    mode.add_argument("--simulate", dest="executor", action="store_const", const="simulate", help="领取离线模拟任务")
    mode.add_argument("--appworld-note", dest="executor", action="store_const", const="note-replay", help="回放 AppWorld 笔记任务")
    mode.add_argument("--online", dest="executor", action="store_const", const="online", help="使用当前配置的模型领取匹配任务")
    worker.add_argument("--max-concurrency", type=int, default=1, help="同一数据库的工作并发上限")
    worker.add_argument("--once", action="store_true", help="至多执行一项")
    baseline = commands.add_parser("baseline", help="运行 AppWorld 训练或开发任务并取得官方评分")
    baseline.add_argument("--split", choices=["train", "dev"], default="train")
    baseline.add_argument("--task-id", help="默认选用该集合第一项")
    baseline.add_argument("--root", type=Path, default=Path(".appworld"))
    baseline.add_argument("--world-url", default="http://127.0.0.1:8901")
    catalog = baseline.add_mutually_exclusive_group()
    catalog.add_argument("--pilot", action="store_true", help="使用首轮两题与 B2 共用的工具目录及默认调用上限")
    catalog.add_argument("--extended", action="store_true", help="使用本机 12 题扩展评测清单")
    baseline.add_argument("--max-steps", type=int, help="模型请求上限，默认 12，--pilot 和 --extended 默认 18；0 用于无密钥判分")
    baseline.add_argument("--max-tools", type=int, default=MAX_TOOLS)
    baseline.add_argument("--mode", choices=["b0", "b1"], default="b0")
    baseline.add_argument("--pause-after-api", metavar="APP.API", help="B1 首次成功执行指定 API 后保存并暂停")
    resume = commands.add_parser("resume", help="从已配对的图检查点和应用快照恢复 B1")
    resume.add_argument("id")
    approval = commands.add_parser("approve", help="按运行、操作和请求摘要批准 B2 笔记写入")
    approval.add_argument("run_id")
    approval.add_argument("op_id")
    approval.add_argument("digest", help="工具返回 pending 时显示的请求摘要")
    args = parser.parse_args(argv)
    if args.command in {"submit", "status", "cancel", "worker", "recover", "reconcile"}:
        return run_queue_command(args)
    if args.command == "approve":
        from .tool_gate import approve
        if args.db.is_file() and approve(args.db, args.run_id, args.op_id, args.digest):
            print("审批已记录")
            return 0
        print("未找到匹配的待审批操作", file=sys.stderr)
        return 1
    if args.command == "baseline":
        if args.max_steps is None:
            args.max_steps = MAX_STEPS if args.pilot or args.extended else 12
        if args.max_steps < 0 or args.max_tools < 1:
            parser.error("max-steps 应大于等于 0，max-tools 应大于等于 1")
    if args.command == "baseline" and args.pause_after_api and args.mode != "b1":
        parser.error("--pause-after-api 需要 --mode b1")

    if args.command in {"show", "resume"} and not args.db.is_file():
        print("尚无运行记录，请先运行 demo 或 baseline。", file=sys.stderr)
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

        previous = None
        if args.command == "resume":
            run_id = args.id
            claimed = db.execute("UPDATE runs SET status='running', error=NULL WHERE id=? AND status='paused'"
                                 " RETURNING result", (run_id,)).fetchall()
            if not claimed:
                print("运行记录不存在或当前状态不可恢复。", file=sys.stderr)
                return 1
            previous = json.loads(claimed[0]["result"])
            args.mode = "b1"
            args.pilot = previous.get("pilot", False)
            args.extended = previous.get("extended", False)
            args.root = Path(previous["root"])
            for field in ("split", "task_id", "world_url", "max_steps", "max_tools"):
                setattr(args, field, previous[field])
            args.pause_after_api = previous["checkpoint"]["after_api"]
        else:
            run_id = uuid4().hex
            source = (str(args.source) if args.command == "demo" else
                      f"appworld/{args.split}/{args.task_id or 'first'}")
            db.execute("INSERT INTO runs(id, source, status) VALUES (?, ?, 'running')",
                       (run_id, source))
        try:
            if args.command == "demo":
                from .demo import run_demo

                result = run_demo(args.source)
                success = True
            else:
                from .baseline import run_baseline
                result = run_baseline(args, run_id, previous)
                if result["stop_reason"] == "paused":
                    db.execute("UPDATE runs SET status='paused', result=? WHERE id=?",
                               (json.dumps(result, ensure_ascii=False), run_id))
                    print_record(db, run_id)
                    return 0
                success = bool(result["score"] and result["score"]["success"])
        except Exception as exc:
            if previous:
                db.execute("UPDATE runs SET status='paused', error=? WHERE id=?", (str(exc), run_id))
            else:
                db.execute("UPDATE runs SET status='failed', finished_at=CURRENT_TIMESTAMP, error=? WHERE id=?",
                           (str(exc), run_id))
            print_record(db, run_id)
            return 1
        db.execute("UPDATE runs SET status=?, finished_at=CURRENT_TIMESTAMP, result=? WHERE id=?",
                   ("succeeded" if success else "failed", json.dumps(result, ensure_ascii=False), run_id))
        print_record(db, run_id)
        return 0 if success else 1
