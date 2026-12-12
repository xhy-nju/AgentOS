"""运行 M4 两题或十二题三模式联调，导出 AppWorld 评分与用量。"""

import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import csv
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sqlite3
from threading import Thread
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from langgraph.checkpoint.sqlite import SqliteSaver

from agentos.baseline import select_task
from agentos.benchmark import benchmark_apis, benchmark_catalog
from agentos.cli import main as cli
from agentos.note_replay import checked_content, replay_decision
from agentos.note_workflow import NOTE_ID
from agentos.online import current_model
from agentos.pilot import MAX_OUTPUT_TOKENS, MAX_STEPS, MAX_TOOLS, NOTE_TASK, TASK_APPS, pilot_apis
from agentos.runtime import checkpoint_path
from agentos.tool_gate import decode_world_output


MODES = ("b0", "b1", "b2")
SPLIT = "train"
B2_SECONDS = 180
FIXTURE_MODEL = "m4-local-fixture"
ENVIRONMENT_STOPS = {"error", "executor_error", "model_error", "world_error", "snapshot_error", "invalid_token_bound"}


def spotify_fixture(messages):
    seen = [decode_world_output(decode_world_output(msg["content"]))
            for msg in messages if msg["role"] == "tool"]
    step = len(seen)
    if step == 0:
        app, api, params = "supervisor", "show_account_passwords", {}
    elif step == 1:
        email = json.loads(messages[1]["content"])["supervisor"]["email"]
        account, = [entry for entry in seen[0] if entry["account_name"] == "spotify"]
        app, api, params = "spotify", "login", {"username": email, "password": account["password"]}
    elif step == 2:
        app, api, params = "spotify", "show_playlist_library", {"access_token": seen[1]["access_token"]}
    else:
        # 用固定错答验证评分失败仍进入逐次结果。
        app, api, params = "supervisor", "complete_task", {"status": "success", "answer": "fixture"}
    arguments = json.dumps(dict(app=app, api=api, params=params))
    return {"role": "assistant", "tool_calls": [{"id": f"step-{step + 1}", "type": "function",
                                                "function": {"name": "call_api", "arguments": arguments}}]}


@contextmanager
def local_model(*, extended=False):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path != "/v1/chat/completions" or request["model"] != FIXTURE_MODEL:
                self.send_error(400)
                return
            messages = request["messages"]
            if extended:
                # One real environment read followed by a stop; no task solution or write is scripted.
                if len(messages) == 2:
                    message = {"role": "assistant", "tool_calls": [{"id": "read", "type": "function",
                               "function": {"name": "call_api", "arguments": json.dumps({
                                   "app": "supervisor", "api": "show_account_passwords", "params": {}})}}]}
                else:
                    message = {"role": "assistant", "content": "End of local integration check."}
            else:
                message = replay_decision(messages)[0] if "simple_note" in messages[0]["content"] else spotify_fixture(messages)
            body = json.dumps({"choices": [{"message": message}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = {"LLM_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                   "LLM_MODEL_ID": FIXTURE_MODEL, "LLM_API_KEY": "local-fixture", "NO_PROXY": "*"}
            with patch.dict(os.environ, env):
                yield FIXTURE_MODEL
        finally:
            server.shutdown()
            thread.join()


def command(db, *args, allow_failure=False, parse=True):
    with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()):
        code = cli(["--db", str(db), *args])
    if code and not allow_failure:
        raise RuntimeError(f"{args[0]}_exit_{code}")
    return json.loads(output.getvalue()) if parse else None


def verified_note_completion(db, run_id, pending, request):
    with SqliteSaver.from_conn_string(str(checkpoint_path(db, run_id))) as saver:
        checkpoint = saver.get({"configurable": {"thread_id": run_id, "checkpoint_id": pending["checkpoint_id"]}})
    if checkpoint is None:
        return False
    messages = checkpoint["channel_values"]["messages"]
    for message in reversed(messages):
        if message["role"] != "tool":
            continue
        try:
            note = decode_world_output(decode_world_output(message["content"]))
        except (ValueError, SyntaxError):
            continue
        if isinstance(note, dict) and note.get("note_id") == NOTE_ID and isinstance(note.get("content"), str):
            try:
                expected = checked_content(note)
            except ValueError:
                return False
            return request["changes"]["content"] == expected
    return False


def run_trial(row, args, db):
    task, mode = row["task_id"], row["mode"]
    world = ["--root", str(args.root), "--world-url", args.world_url]
    limits = ["--split", row["split"], "--max-steps", str(MAX_STEPS), "--max-tools", str(MAX_TOOLS)]
    started = perf_counter()
    row.update(attempted=True, status="started", run_db=db.name)
    try:
        if mode == "b2":
            approval_options = ["--write-approval", "preauthorized"] if (
                args.preauthorize_note and task == NOTE_TASK
            ) else []
            submitted = command(db, "submit", task, "--executor", "online", *world, *limits,
                                "--max-seconds", str(B2_SECONDS), *approval_options,
                                *(["--no-thinking"] if getattr(args, "no_thinking", False) else []),
                                *(["--compact-reads"] if getattr(args, "compact_reads", False) else []),
                                *(["--program"] if getattr(args, "program", False) else []),
                                *(["--extended"] if args.extended else []))
            row["run_id"] = submitted["run_id"]
            command(db, "worker", "--online", "--once")
            record = command(db, "status", row["run_id"])
            pending = record["result"] or {}
            if pending.get("stop_reason") == "needs_approval" and (not args.online or args.approve_note_completion):
                request = json.loads(pending["detail"])
                expected_scope = (task == NOTE_TASK and request["api"] == "simple_note.update_note"
                                  and request["note_id"] == NOTE_ID and set(request["changes"]) == {"content"})
                if expected_scope and verified_note_completion(db, row["run_id"], pending, request):
                    command(db, "approve", row["run_id"], pending["operation_id"], request["digest"], parse=False)
                    command(db, "worker", "--online", "--once")
                    record = command(db, "status", row["run_id"])
            experiments = [segment["experiment"] for segment in record["segments"] if segment.get("experiment")]
        else:
            record = command(db, "baseline", "--extended" if args.extended else "--pilot", "--task-id", task, "--mode", mode,
                             *world, *limits, allow_failure=True)
            row["run_id"] = record["id"]
            experiments = (record["result"] or {}).get("segments", [])
        result = record["result"] or {}
        if not experiments and result.get("experiment"):
            experiments = [result["experiment"]]
        stats, score = result.get("stats", {}), result.get("score") or {}
        reason = result.get("stop_reason") or record.get("stop_reason") or "execution_error"
        errors = [result[name] for name in ("error", "error_type", "evaluation_error", "cleanup_error")
                  if result.get(name)]
        if not result:
            errors.append("MissingResult")
        elif reason in ENVIRONMENT_STOPS and not errors:
            errors.append(reason)
        row.update(status=record["status"], stop_reason=reason, success=score.get("success"),
                   passed=score.get("passed"), total=score.get("total"), error="|".join(errors),
                   environment_error=bool(errors
                                          or (not score and reason not in {"needs_approval", "needs_review"})),
                   model_calls=stats.get("model_calls"), tool_calls=stats.get("tool_calls"),
                   usage_reported_calls=stats.get("usage_reported_calls"),
                   elapsed_seconds=round(result["elapsed_seconds"], 3) if "elapsed_seconds" in result else None,
                   logs="|".join(f"{name}/tasks/{task}/logs/api_calls.jsonl" for name in experiments))
        if stats.get("usage_reported_calls"):
            row.update(prompt_tokens=stats["prompt_tokens"], completion_tokens=stats["completion_tokens"])
        if not args.online:
            row["actual_cost_cny"] = "0"
        elif args.input_cny is not None and row["model_calls"] and row["model_calls"] == row["usage_reported_calls"]:
            estimate = (row["prompt_tokens"] * args.input_cny + row["completion_tokens"] * args.output_cny)
            row["estimated_cost_cny"] = str(estimate / 1_000_000)
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        row.update(status="error", stop_reason="runner_error", environment_error=True, error=type(exc).__name__)
    row["wall_seconds"] = round(perf_counter() - started, 3)


def summarize(rows):
    groups = {}
    for mode in MODES:
        planned = [row for row in rows if row["mode"] == mode]
        attempted = [row for row in planned if row["attempted"]]
        successful = sum(row["success"] is True for row in attempted)
        groups[mode] = dict(planned=len(planned), attempted=len(attempted), unstarted=len(planned) - len(attempted),
                            scored=sum(row["success"] is not None for row in attempted), successes=successful,
                            success_rate=successful / len(attempted) if attempted else None,
                            environment_errors=sum(row["environment_error"] for row in attempted))
    return groups


def export(directory, rows, config):
    tmp = directory / "runs.tmp"
    with tmp.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(directory / "runs.csv")
    tmp = directory / "summary.tmp"
    tmp.write_text(json.dumps({**config, "modes": summarize(rows)}, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    tmp.replace(directory / "summary.json")


def git(*args):
    repo = Path(__file__).resolve().parents[1]
    return subprocess.check_output(["git", *args], cwd=repo, encoding="utf-8").strip()


def price(value):
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError("请输入有效金额") from exc
    if not amount.is_finite() or amount < 0:
        raise argparse.ArgumentTypeError("金额须为有限非负数")
    return amount


def run_batch(args, model):
    directory = args.output / uuid4().hex
    directory.mkdir(parents=True)
    tasks = benchmark_catalog() if args.extended else {SPLIT: {task: pilot_apis(task) for task in TASK_APPS}}
    approval = "fixture_only" if not args.online else "manual"
    if args.preauthorize_note:
        approval = "preauthorized"
    elif args.online and args.approve_note_completion:
        approval = "verify_note_completion"
    config = dict(experiment="paid_integration" if args.online else "local_fixture_with_official_appworld",
                  batch_id=directory.name, suite="extended" if args.extended else "pilot",
                  tasks_by_split={split: list(catalog) for split, catalog in tasks.items()},
                  comparable=False, git_commit=git("rev-parse", "HEAD"),
                  working_tree_dirty=bool(git("status", "--porcelain")),
                  runner_sha256=sha256(Path(__file__).read_bytes()).hexdigest(), split=None if args.extended else SPLIT,
                  task_ids=[task for catalog in tasks.values() for task in catalog],
                  tool_catalog={task: apis for catalog in tasks.values() for task, apis in catalog.items()},
                  model=model, max_steps=MAX_STEPS, max_tools=MAX_TOOLS,
                  max_output_tokens=MAX_OUTPUT_TOKENS, b2_max_seconds=B2_SECONDS,
                  b2_approval="per-task AppWorld grants" if args.extended else approval,
                  estimated_cost_cny_known_subtotal="0" if args.online and args.input_cny is not None else None,
                  actual_cost_cny=None if args.online else "0",
                  budget_cny=str(args.budget_cny) if args.budget_cny is not None else None,
                  input_cny_per_million=str(args.input_cny) if args.input_cny is not None else None,
                  output_cny_per_million=str(args.output_cny) if args.output_cny is not None else None,
                  price_source=args.price_source)
    rows = [dict(task_id=task, split=split, mode=mode, attempt=1, model=model,
                 attempted=False, status="unstarted", stop_reason="not_started", run_id=None, run_db=None,
                 success=None, passed=None, total=None, environment_error=False, error="", model_calls=None,
                 tool_calls=None, usage_reported_calls=None, prompt_tokens=None, completion_tokens=None,
                 elapsed_seconds=None, wall_seconds=None, estimated_cost_cny=None, actual_cost_cny=None, logs="")
            for split, catalog in tasks.items() for task in catalog for mode in MODES]
    export(directory, rows, config)
    cost = Decimal(0)
    for index, row in enumerate(rows, 1):
        run_trial(row, args, directory / f"run-{index}.sqlite3")
        if args.online:
            estimate = row["estimated_cost_cny"]
            if estimate is not None:
                cost += Decimal(estimate)
                config["estimated_cost_cny_known_subtotal"] = str(cost)
            stop = None
            if row["environment_error"]:
                stop = "environment_error"
            elif row["success"] is None:
                stop = row["stop_reason"]
            elif args.budget_cny is not None and estimate is None:
                stop = "cost_or_usage_unknown"
            elif args.budget_cny is not None and cost >= args.budget_cny:
                stop = "estimated_budget_reached"
            if stop:
                config["batch_stop_reason"] = stop
                for remaining in rows[index:]:
                    remaining["stop_reason"] = stop
        export(directory, rows, config)
        if config.get("batch_stop_reason"):
            break
    print(directory)
    complete = all(row["attempted"] and not row["environment_error"] and row["success"] is not None for row in rows)
    return 0 if complete else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(".appworld"))
    parser.add_argument("--world-url", default="http://127.0.0.1:8901")
    parser.add_argument("--output", type=Path, default=Path(".agentos/online-pilot"))
    parser.add_argument("--online", action="store_true", help="显式使用已配置的真实模型，可能产生费用")
    parser.add_argument("--extended", action="store_true", help="使用 6 道 train 和 6 道 dev 的扩展评测清单")
    parser.add_argument("--budget-cny", type=price, help="每次任务结束后检查累计估算费用，单次运行可能超出剩余额度")
    parser.add_argument("--input-cny", type=price, help="每百万输入 token 的估算单价")
    parser.add_argument("--output-cny", type=price, help="每百万输出 token 的估算单价")
    parser.add_argument("--price-source", help="收费方与单价日期")
    approval_options = parser.add_mutually_exclusive_group()
    approval_options.add_argument("--preauthorize-note", action="store_true", help="使用宿主预授权的笔记正文写入")
    approval_options.add_argument("--approve-note-completion", action="store_true", help="核对笔记原文后批准仅勾选目标事项的写入")
    args = parser.parse_args()
    pricing = (args.input_cny is not None, args.output_cny is not None, bool((args.price_source or "").strip()))
    if any(pricing) and not all(pricing):
        parser.error("核算费用需要两项单价和单价来源")
    if args.budget_cny is not None and (not args.budget_cny or not all(pricing)):
        parser.error("按费用停止需要正数上限以及完整单价信息")
    if args.online and args.budget_cny is None:
        parser.error("在线批次需登记 --budget-cny 和两项单价及其来源")
    if args.extended and (args.preauthorize_note or args.approve_note_completion):
        parser.error("扩展清单不含首轮笔记题，请移除其审批选项")
    try:
        tasks = benchmark_catalog() if args.extended else {SPLIT: TASK_APPS}
        for split, catalog in tasks.items():
            for task in catalog:
                select_task(args.root, split, task)
                if args.extended:
                    benchmark_apis(task, split, args.world_url)
        if args.online:
            model, _, _ = current_model(needs_key=True)
            return run_batch(args, model)
        with local_model(extended=args.extended) as model:
            return run_batch(args, model)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
