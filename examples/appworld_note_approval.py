"""Replay the seven decisions of the course's wishlist task with a real approval."""

import argparse
import json
from pathlib import Path
from uuid import uuid4

from agentos.note_replay import run_segment


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(".agentos/runs.sqlite3"))
    parser.add_argument("--root", type=Path, default=Path(".appworld"))
    parser.add_argument("--world-url", default="http://127.0.0.1:8901")
    parser.add_argument("--run-id", help="Resume the same run together with --checkpoint-id")
    parser.add_argument("--checkpoint-id")
    args = parser.parse_args()
    if bool(args.run_id) != bool(args.checkpoint_id):
        parser.error("Resume requires both --run-id and --checkpoint-id")
    run_id = args.run_id or uuid4().hex
    result = run_segment(args.db, args.root, args.world_url, run_id, args.checkpoint_id)
    if result["stop_reason"] == "needs_approval":
        result["approval"] = json.loads(result.pop("detail"))
    print(json.dumps(result, indent=2))
    completed = result["status"] == "completed" and (result["score"] or {}).get("success")
    return 0 if result["status"] == "paused" or completed else 1


if __name__ == "__main__":
    raise SystemExit(main())
