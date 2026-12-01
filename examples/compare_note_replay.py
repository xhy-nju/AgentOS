"""Compare B0/B1/B2 on one fixed training trajectory without using a model API."""

import argparse
import csv
import json
from pathlib import Path
import subprocess
import time
from urllib.parse import urlsplit
from uuid import uuid4

from agentos.baseline import run_baseline
from agentos.tool_gate import approve
from appworld_note_approval import LIMITS, NOTE_ID, TASK, replay_decision, run_segment


MODES = ("b0", "b1", "b2")


def updates(outputs, segment):
    log = outputs / segment / "tasks" / TASK / "logs" / "api_calls.jsonl"
    with log.open(encoding="utf-8") as stream:
        paths = []
        for line in stream:
            entry = json.loads(line)
            path = urlsplit(entry["url"]).path
            if entry["method"].upper() == "PATCH" and path.startswith("/simple_note/notes/"):
                paths.append(path)
    return paths


def run_trial(mode, repeat, db, root, world_url, outputs):
    run_id = uuid4().hex
    row = dict(repeat=repeat, mode=mode, run_id=run_id, task_id=TASK, stop_reason="", success=None,
               passed=None, total=None, model_calls=None, tool_calls=None, usage_reported_calls=None,
               prompt_tokens=None, completion_tokens=None, api_cost_cny=0,
               elapsed_seconds=None, segment_ids="", updates_per_segment="", verified=False, error="")
    segments = []
    started = time.perf_counter()
    try:
        if mode in ("b0", "b1"):
            config = argparse.Namespace(mode=mode, root=root, split="train", task_id=TASK, db=db,
                                        world_url=world_url, max_steps=LIMITS.max_steps,
                                        max_tools=LIMITS.max_tools, pause_after_api=None)
            result = run_baseline(config, run_id, replay=replay_decision)
        else:
            result = run_segment(db, root, world_url, run_id)
            if result["stop_reason"] == "needs_approval":
                segments.append(result["experiment"])
                request = json.loads(result["detail"])
                if (request["api"] != "simple_note.update_note" or request["note_id"] != NOTE_ID
                        or set(request["changes"]) != {"content"}):
                    raise ValueError("Unexpected fixture approval")
                if not approve(db, run_id, result["operation_id"], request["digest"]):
                    raise ValueError("Fixture approval failed")
                result = run_segment(db, root, world_url, run_id, result["checkpoint_id"])
        segments.append(result["experiment"])
        row["elapsed_seconds"] = round(time.perf_counter() - started, 3)
        score = result["score"] or {}
        stats = result["stats"]
        row.update(stop_reason=result["stop_reason"], success=score.get("success"), passed=score.get("passed"),
                   total=score.get("total"), model_calls=stats["model_calls"], tool_calls=stats["tool_calls"],
                   usage_reported_calls=stats["usage_reported_calls"],
                   error=result.get("error") or result.get("evaluation_error", ""))
        if stats["usage_reported_calls"]:
            row.update(prompt_tokens=stats["prompt_tokens"], completion_tokens=stats["completion_tokens"])
        paths = [updates(outputs, segment) for segment in segments]
        row["updates_per_segment"] = json.dumps([len(part) for part in paths])
        expected = [[f"/simple_note/notes/{NOTE_ID}"]]
        if mode == "b2":
            expected.insert(0, [])
        row["verified"] = (row["stop_reason"] == "task_completed" and row["success"] is True
                           and row["passed"] == row["total"] == 8 and paths == expected
                           and row["model_calls"] == 7 and row["tool_calls"] == (8 if mode == "b2" else 7))
    except Exception as exc:
        # Keep an incomplete run in the denominator and avoid exporting transcripts or credentials.
        row["error"] = type(exc).__name__
    row["segment_ids"] = json.dumps(segments)
    if row["elapsed_seconds"] is None:
        row["elapsed_seconds"] = round(time.perf_counter() - started, 3)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--world-outputs", required=True, type=Path, help="AppWorld experiments/outputs directory")
    parser.add_argument("--world-url", default="http://127.0.0.1:8901")
    parser.add_argument("--root", type=Path, default=Path(".appworld"))
    parser.add_argument("--output", type=Path, default=Path(".agentos/comparisons"))
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1 or not args.world_outputs.is_dir():
        parser.error("A positive repeat count and a readable AppWorld output directory are required")
    directory = args.output / uuid4().hex
    directory.mkdir(parents=True)
    db = directory / "runs.db"
    repo = Path(__file__).resolve().parents[1]
    version = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                             capture_output=True, text=True)
    changes = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True)
    summary = dict(task_id=TASK, split="train", model="fixed-action-replay", repeats=args.repeats,
                   max_steps=LIMITS.max_steps, max_tools=LIMITS.max_tools, api_cost_cny=0,
                   git_commit=version.stdout.strip() or None,
                   working_tree_dirty=bool(changes.stdout.strip()) if changes.returncode == 0 else None, modes={})
    rows = []
    with (directory / "runs.csv").open("w", newline="", encoding="utf-8") as stream:
        for i in range(args.repeats):
            order = MODES[i % 3:] + MODES[:i % 3]
            for mode in order:
                row = run_trial(mode, i + 1, db, args.root, args.world_url, args.world_outputs)
                if not rows:
                    writer = csv.DictWriter(stream, fieldnames=row.keys())
                    writer.writeheader()
                writer.writerow(row)
                stream.flush()
                rows.append(row)
    for mode in MODES:
        trials = [r for r in rows if r["mode"] == mode]
        summary["modes"][mode] = dict(runs=len(trials), scored=sum(r["success"] is not None for r in trials),
                                      successes=sum(r["success"] is True for r in trials),
                                      verified=sum(r["verified"] for r in trials))
    (directory / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"directory": str(directory), **summary}, indent=2))
    return 0 if all(r["verified"] for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
