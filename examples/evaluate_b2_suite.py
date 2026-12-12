"""Run blind, paired dev validation or a frozen AppWorld test_normal suite on isolated local servers."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import csv
from decimal import Decimal
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from threading import Event
from time import sleep
from uuid import uuid4

import httpx

from agentos import online
from agentos.baseline import model_client
from agentos.benchmark import benchmark_catalog
from agentos.queue import TaskQueue


NORMAL_SHA = "c3af41497b6f2f0860a2ff8c09b335dca527e2cf48e59b4aabdb301b6b68db8f"
SCALE = 100_000_000  # integer units of 0.00000001 CNY


@contextmanager
def transaction(path):
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        yield db


class Meter:
    """Reserve at peak cache-miss rates before sending; settle from actual usage at peak rates."""

    def __init__(self, client, ledger, cap, prior, trial, stop):
        self.client, self.ledger, self.cap, self.prior = client, ledger, cap, prior
        self.trial, self.stop = trial, stop

    def reserve(self, reserve):
        key = uuid4().hex
        while not self.stop.is_set():
            with transaction(self.ledger) as db:
                spent, pending = db.execute(
                    "SELECT COALESCE(SUM(amount),0), COUNT(*) FILTER (WHERE pending=1) FROM requests").fetchone()
                if spent + self.prior + reserve <= self.cap:
                    db.execute("INSERT INTO requests VALUES (?,?,?,1,NULL,NULL,NULL)", (key, self.trial, reserve))
                    return key
                if not pending:
                    self.stop.set()
                    raise RuntimeError("campaign budget exhausted")
            sleep(0.15)
        raise RuntimeError("campaign stopped")

    def post(self, endpoint, *, json):
        from json import dumps
        size = len(dumps(json, ensure_ascii=False).encode()) + 4096
        reserve = 200 * size + 800 * json["max_tokens"]
        try:
            for attempt in range(3):
                key = self.reserve(reserve)
                try:
                    response = self.client.post(endpoint, json=json)
                    response.raise_for_status()
                    break
                except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                    # Keep the full reservation for unconfirmed billing. Only repeat
                    # a model request; the client has not dispatched a world action.
                    with transaction(self.ledger) as db:
                        db.execute("UPDATE requests SET pending=0 WHERE id=?", (key,))
                    retryable = isinstance(exc, httpx.TransportError) or exc.response.status_code in {429, 502, 503, 504}
                    if not retryable or attempt == 2:
                        raise
                    sleep(2 ** attempt)
            usage = response.json()["usage"]
            prompt, output = usage["prompt_tokens"], usage["completion_tokens"]
            hit = usage.get("prompt_cache_hit_tokens", 0)
            if not all(type(n) is int and n >= 0 for n in (prompt, output, hit)) or hit > prompt:
                raise ValueError("incomplete usage")
            cost = 200 * (prompt - hit) + 4 * hit + 800 * output
            with transaction(self.ledger) as db:
                db.execute("UPDATE requests SET amount=?, pending=0, prompt=?, hit=?, output=? WHERE id=?",
                           (cost, prompt, hit, output, key))
            if cost > reserve:
                raise RuntimeError("usage exceeded reservation")
            return response
        except Exception:
            self.stop.set()
            raise


def fingerprint():
    digest = sha256()
    package = Path(online.__file__).resolve().parent
    for path in sorted([*package.glob("*.py"), *package.glob("*.json")]):
        digest.update(path.name.encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()


def suite(root, stage):
    split = "test_normal" if stage == "test_normal" else "dev"
    manifest = (root / "data/datasets" / f"{split}.txt").read_bytes()
    ids = manifest.decode().splitlines()
    if stage == "test_normal":
        if sha256(manifest).hexdigest() != NORMAL_SHA or len(set(ids)) != 168 or len(ids) != 168:
            raise ValueError("Official test_normal manifest mismatch")
        return split, ids
    if stage == "discovery":
        return split, list(benchmark_catalog()["dev"])
    if stage == "validation":
        return split, [task for task in ids if task.endswith("_2")]
    # Distinct, unopened scenarios following the original six; fix the IDs before running either arm.
    variants = [task for task in ids if task.endswith("_1")]
    return split, variants[12:] if stage == "confirm" else variants[6:12]


def evaluate(args):
    root, out = args.root.resolve(), args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    model, base, key = online.current_model(needs_key=True)
    if (base, model) != ("https://api.deepseek.com", "deepseek-flash"):
        raise ValueError("This meter requires the official deepseek-flash endpoint.")
    split, ids = suite(root, args.stage)
    program = args.mode == "program"
    ledger = out / "ledger.sqlite3"
    label = args.stage + "-" + args.mode
    if args.round:
        label += "-" + args.round
    directory = out / label
    directory.mkdir(exist_ok=True)
    frozen = dict(source_sha256=fingerprint(), runner_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
                  bridge_sha256=sha256(Path("scripts/agentos_appworld.py").read_bytes()).hexdigest(),
                  manifest_sha256=sha256((root / f"data/datasets/{split}.txt").read_bytes()).hexdigest(),
                  appworld_version="0.1.3.post1", reasoning_effort="low" if args.low_thinking else None,
                  lock_sha256=sha256(Path("uv.lock").read_bytes()).hexdigest(), model=model, split=split,
                  task_ids=ids, no_thinking=not args.low_thinking, program=program, full_suite=args.stage != "discovery",
                  max_steps=18, max_tools=args.max_tools, max_output_tokens=2048, max_seconds=86400 if split=="test_normal" else 300,
                  prior_cny=str(args.prior_cny), budget_cny=str(args.budget_cny))
    config = directory / "config.json"
    if config.exists() and json.loads(config.read_text()) != frozen:
        raise ValueError("Frozen configuration changed")
    config.write_text(json.dumps(frozen, indent=2)+"\n", encoding="utf-8")
    cap, prior = int(args.budget_cny*SCALE), int(args.prior_cny*SCALE)
    with transaction(ledger) as db:
        db.execute("CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, trial TEXT, amount INTEGER, pending INTEGER, prompt INTEGER, hit INTEGER, output INTEGER)")
        db.execute("CREATE TABLE IF NOT EXISTS trials (label TEXT, task TEXT, trial TEXT UNIQUE, result TEXT, PRIMARY KEY(label,task))")
        if db.execute("SELECT count(*) FROM requests WHERE pending=1").fetchone()[0]:
            raise RuntimeError("Unsettled provider request; reconcile usage before resuming.")
        if db.execute("SELECT count(*) FROM trials WHERE label=? AND result IS NULL",(label,)).fetchone()[0]:
            raise RuntimeError("A previous trial was interrupted; retain it for review.")
    stop = Event()

    def worker(index, url):
        # Each server owns one world; separate queue databases and locks prevent cross-world restores.
        world_root = out / ("world-" + str(index))
        datasets = world_root / "data/datasets"
        datasets.mkdir(parents=True, exist_ok=True)
        (datasets / f"{split}.txt").write_bytes((root / f"data/datasets/{split}.txt").read_bytes())
        db_path = directory / f"worker-{index}.sqlite3"
        queue = TaskQueue(db_path)
        with model_client(base, key) as client:
            for task in ids[index::len(args.world_urls)]:
                if stop.is_set():
                    return
                trial = uuid4().hex
                with transaction(ledger) as db:
                    inserted = db.execute("INSERT OR IGNORE INTO trials VALUES (?,?,?,NULL)", (label,task,trial))
                    if not inserted.rowcount:
                        continue
                meter = Meter(client, ledger, cap, prior, trial, stop)
                run_id = queue.submit(task, executor="online", root=world_root, world_url=url, split=split,
                                      extended=not frozen["full_suite"], full_suite=frozen["full_suite"],
                                      max_seconds=frozen["max_seconds"], max_tools=frozen["max_tools"],
                                      no_thinking=frozen["no_thinking"], program=program)
                execute = partial(online.execute_online, db=db_path, client=meter, model=model, base=base)
                record = queue.run_one(execute, max_concurrency=1, executor="online", model_identity=(model,base))
                if not record or record["run_id"] != run_id:
                    raise RuntimeError("Unexpected queue claim")
                result = record["result"] or {}
                score, stats = result.get("score") or {}, result.get("stats") or {}
                reason = result.get("stop_reason", record.get("status"))
                with transaction(ledger) as db:
                    cost, hits = db.execute("SELECT COALESCE(sum(amount),0), COALESCE(sum(hit),0) FROM requests WHERE trial=?",
                                            (trial,)).fetchone()
                    summary = dict(task_id=task, run_id=run_id, success=score.get("success"), passed=score.get("passed"),
                                   total=score.get("total"), stop=reason, model_calls=stats.get("model_calls",0),
                                   tool_calls=stats.get("tool_calls",0), prompt=stats.get("prompt_tokens",0),
                                   output=stats.get("completion_tokens",0), cache_hits=hits, cost_cny=str(Decimal(cost)/SCALE))
                    db.execute("UPDATE trials SET result=? WHERE trial=?", (json.dumps(summary),trial))
                    count = db.execute("SELECT count(*) FROM trials WHERE label=? AND result IS NOT NULL",(label,)).fetchone()[0]
                if score.get("success") is None or reason in {"model_error","world_error","snapshot_error","executor_error"}:
                    stop.set()
                if count % 6 == 0 or stop.is_set():
                    print(f"{label}: {count}/{len(ids)} recorded; stopped={stop.is_set()}", flush=True)
    with ThreadPoolExecutor(max_workers=len(args.world_urls)) as pool:
        futures = [pool.submit(worker,i,url) for i,url in enumerate(args.world_urls)]
        try:
            for future in futures:
                future.result()
        except BaseException:
            stop.set()
            raise
    with transaction(ledger) as db:
        records = {t:json.loads(r) for t,r in db.execute(
            "SELECT task,result FROM trials WHERE label=? AND result IS NOT NULL",(label,))}
        spent = Decimal(db.execute("SELECT COALESCE(sum(amount),0) FROM requests").fetchone()[0]+prior)/SCALE
    rows = [records[t] for t in ids if t in records]
    if rows:
        with (directory/"runs.csv").open("w",encoding="utf-8",newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    successes = sum(r["success"] is True for r in rows)
    print(f"{label}: {successes}/{len(rows)} successful, {len(ids)} planned; campaign estimate {spent} CNY",flush=True)
    return int(len(rows)!=len(ids) or stop.is_set())


if __name__ == "__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--online",action="store_true",required=True)
    p.add_argument("--stage",choices=["discovery","holdout","confirm","validation","test_normal"],required=True)
    p.add_argument("--mode",choices=["control","program"],required=True)
    p.add_argument("--round",default="",choices=["","2","3","4","5","6"])
    p.add_argument("--max-tools",type=int,default=32)
    p.add_argument("--low-thinking",action="store_true")
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--root",type=Path,default=Path(".appworld"))
    p.add_argument("--world-urls",nargs="+",default=["http://127.0.0.1:8901"])
    p.add_argument("--budget-cny",type=Decimal,required=True)
    p.add_argument("--prior-cny",type=Decimal,required=True)
    a=p.parse_args()
    if a.stage == "test_normal" and a.round:
        p.error("Use one frozen arm for the formal suite")
    if a.low_thinking and a.mode != "program":
        p.error("Low reasoning effort requires the notebook profile")
    if len(set(a.world_urls))!=len(a.world_urls) or not (0 <= a.prior_cny < a.budget_cny):
        p.error("distinct local servers and a valid positive budget are required")
    raise SystemExit(evaluate(a))
