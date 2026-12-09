"""Run one B2 revision on one frozen dev task. Append only metrics to a shared local ledger."""

import argparse
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from compare_online_pilot import run_trial
from agentos import online
from agentos.baseline import TOOLS
from agentos.benchmark import benchmark_catalog
from agentos.pilot import MAX_OUTPUT_TOKENS


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--online", action="store_true", required=True, help="使用已配置的 DeepSeek 官方接口")
    parser.add_argument("--label", required=True, choices=["before", "after", "before-fast", "after-fast",
                                                         "compact-fast", "b0-fast", "final-fast", "program"])
    parser.add_argument("--task", required=True, choices=list(benchmark_catalog()["dev"]))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--budget-cny", type=Decimal, default=Decimal("5"))
    args = parser.parse_args()
    if not args.budget_cny.is_finite() or args.budget_cny <= 0:
        parser.error("budget must be positive")
    model, base, _ = online.current_model(needs_key=True)
    if model != "deepseek-flash" or base != "https://api.deepseek.com":
        parser.error("This experiment's prices cover only the official deepseek-flash endpoint")
    args.output.mkdir(exist_ok=True, parents=True)
    ledger = args.output / "runs.jsonl"
    # One process at a time. Keep an interrupted/unsettled request visible on restart.
    lock = args.output / "inflight"
    with lock.open("x") as stream:
        stream.write(f"{args.label} {args.task}\n")
    rows = [json.loads(line) for line in ledger.read_text().splitlines()] if ledger.exists() else []
    if any((r["task_id"], r["revision"]) == (args.task, args.label) for r in rows):
        lock.unlink()
        parser.error("This task and revision already have a result")
    # Comparison rates in CNY per M tokens, all input at peak cache-miss rate.
    used = sum(Decimal(r["upper_cost_cny"]) for r in rows)
    billed = Decimal(0)
    cache_hits = []
    decide = online.decide
    budget_stop = False

    def metered(client, model, messages, **model_options):
        nonlocal used, billed, budget_stop
        # Conservative preflight allowance: serialized UTF-8 bytes plus framing and capped output.
        size = len(json.dumps([messages, model_options.get("tools", TOOLS)], ensure_ascii=False).encode()) + 4096
        allowance = Decimal(2 * size + 8 * MAX_OUTPUT_TOKENS) / 1_000_000
        if used + allowance > args.budget_cny:
            budget_stop = True
            raise RuntimeError("comparison budget reached")
        used += allowance
        billed += allowance
        if args.label in {"before-fast", "b0-fast"}:
            # The frozen baseline has no CLI switch. Change only this provider field on the wire.
            original_post = client.post

            def without_thinking(url, *, json):
                return original_post(url, json={**json, "thinking": {"type": "disabled"}})

            with patch.object(client, "post", without_thinking):
                message, usage = decide(client, model, messages)
        else:
            message, usage = decide(client, model, messages, **model_options)
        if not all(type(usage.get(k)) is int and usage[k] >= 0 for k in ("prompt_tokens", "completion_tokens")):
            raise RuntimeError("missing usage; retained allowance")
        cost = Decimal(2 * usage["prompt_tokens"] + 8 * usage["completion_tokens"]) / 1_000_000
        billed += cost - allowance
        used += cost - allowance
        cache_hits.append(usage.get("prompt_cache_hit_tokens"))
        return message, usage

    settings = SimpleNamespace(root=Path(".appworld"), world_url="http://127.0.0.1:8901", extended=True,
                               online=True, preauthorize_note=False, approve_note_completion=False,
                               input_cny=Decimal(2), output_cny=Decimal(8),
                               no_thinking=args.label in {"after-fast", "compact-fast", "final-fast", "program"},
                               program=args.label == "program",
                               compact_reads=args.label == "compact-fast" and hasattr(online.OnlineConfig, "compact_reads"))
    row = dict(task_id=args.task, mode="b0" if args.label == "b0-fast" else "b2", revision=args.label,
               split="dev", model=model)
    sources = Path(online.__file__).resolve().parent
    fingerprint = sha256()
    for path in sorted(sources.glob("*.py")):
        fingerprint.update(path.name.encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n"))
    row["source_sha256"] = fingerprint.hexdigest()
    from agentos import baseline
    with patch.object(online, "decide", metered), patch.object(baseline, "decide", metered):
        run_trial(row, settings, args.output / f"{uuid4().hex}.sqlite3")
    row.update(upper_cost_cny=str(billed), budget_stop=budget_stop,
               cache_hit_tokens=sum(cache_hits) if cache_hits and all(type(n) is int for n in cache_hits) else None)
    with ledger.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row) + "\n")
    lock.unlink()
    print(json.dumps({k: row.get(k) for k in ("revision", "task_id", "success", "passed", "total",
                                             "stop_reason", "model_calls", "tool_calls", "upper_cost_cny")}), flush=True)
    return int(bool(row["environment_error"] or budget_stop))


if __name__ == "__main__":
    raise SystemExit(main())
