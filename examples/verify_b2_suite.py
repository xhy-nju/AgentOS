"""Regrade saved B2 AppWorld states offline, reporting only aggregate agreement."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3


def verify_task(item):
    from appworld import update_root
    from appworld.evaluator import evaluate_task

    root, task, experiment, expected = item
    try:
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            update_root(str(root))
            tracker = evaluate_task(task, experiment_name=experiment, suppress_errors=True, save_report=False)
            score = tracker.to_dict()
        actual = {"success": score["success"], "passed": len(score["passes"]), "total": score["num_tests"]}
        return "matched" if actual == expected else "different"
    except Exception as exc:
        return type(exc).__name__


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="run directory containing config.json and worker databases")
    parser.add_argument("--appworld-root", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    config = json.loads((args.directory / "config.json").read_text(encoding="utf-8"))
    expected = config["task_ids"]
    items = []
    for path in sorted(args.directory.glob("worker-*.sqlite3")):
        if not path.stem.removeprefix("worker-").isdecimal():
            continue
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            for task, raw in db.execute("SELECT task_id,result FROM queue_runs"):
                result = json.loads(raw)
                items.append((args.appworld_root.resolve(), task, result["experiment"], result["score"]))
    if len(items) != len(set(expected)) or {item[1] for item in items} != set(expected):
        parser.error("tasks in the local queues must match the frozen manifest exactly")
    # AppWorld retains model collections between evaluations. Recycle children
    # periodically to keep a long suite within the same memory as a short batch.
    tally = Counter()
    batch_size = 5 * args.workers
    for start in range(0, len(items), batch_size):
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            tally.update(pool.map(verify_task, items[start:start + batch_size]))
    print(json.dumps({"expected": len(expected), **tally}, sort_keys=True))
    return int(tally != {"matched": len(expected)})


if __name__ == "__main__":
    raise SystemExit(main())
