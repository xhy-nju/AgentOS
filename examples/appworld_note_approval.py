"""Replay the seven decisions of the course's wishlist task with a real approval."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from agentos.appworld_runtime import execute_appworld_claim
from agentos.note_workflow import appworld_note_dispatch
from agentos.runtime import Limits
from agentos.tool_gate import decode_world_output


TASK = "cf6abd2_1"
NOTE_ID = 318  # Host-selected scope for this training fixture.
QUERY = "Bucket List"
ITEM_SHA256 = "77e6f178d6c489e84b7923ebc9c06b2ed68e6c025833733e0f0c49a1d8da483b"
LIMITS = Limits(max_steps=7, max_tools=8, max_seconds=120)


def checked_content(note):
    matches = [line for line in note["content"].splitlines()
               if sha256(line.encode("utf-8")).hexdigest() == ITEM_SHA256]
    if note["note_id"] != NOTE_ID or len(matches) != 1:
        raise ValueError("Expected one unchecked cooking item in the authorized note")
    return "".join(line.replace("[ ]", "[x]", 1) if line.rstrip("\r\n") == matches[0] else line
                   for line in note["content"].splitlines(keepends=True))


def replay_decision(messages):
    # The baseline serializes the world's printed output; the gateway returns decoded JSON.
    seen = [decode_world_output(decode_world_output(m["content"])) for m in messages if m["role"] == "tool"]
    step = len(seen)
    if step == 0:
        app, api, params = "supervisor", "show_account_passwords", {}
    elif step == 1:
        email = json.loads(messages[1]["content"])["supervisor"]["email"]
        account, = [a for a in seen[0] if a["account_name"] == "simple_note"]
        app, api, params = "simple_note", "login", {"username": email, "password": account["password"]}
    elif step == 2:
        app, api, params = "simple_note", "search_notes", {"access_token": seen[1]["access_token"], "query": QUERY}
    elif step in (3, 4, 5):
        if sum(row["note_id"] == NOTE_ID for row in seen[2]) != 1:
            raise ValueError("Authorized note missing from search results")
        app, api, params = "simple_note", "show_note", {"note_id": NOTE_ID, "access_token": seen[1]["access_token"]}
        if step == 4:
            api = "update_note"
            params["content"] = checked_content(seen[3])
    elif step == 6 and seen[5]["note_id"] == NOTE_ID and seen[5]["content"] == checked_content(seen[3]):
        app, api, params = "supervisor", "complete_task", {"status": "success"}
    else:
        raise ValueError("Could not verify the approved change")
    arguments = json.dumps({"app": app, "api": api, "params": params})
    call = {"id": f"step-{step + 1}", "type": "function", "function": {"name": "call_api", "arguments": arguments}}
    return {"role": "assistant", "tool_calls": [call]}, {}


def run_segment(db, root, world_url, run_id, checkpoint_id=None):
    db.parent.mkdir(parents=True, exist_ok=True)
    root.mkdir(parents=True, exist_ok=True)
    return execute_appworld_claim(
        run_id=run_id, db=db, root=root, task_id=TASK, world_url=world_url,
        limits=LIMITS, model_call=replay_decision,
        dispatch=appworld_note_dispatch(db, owner_run_id=run_id, task_id=TASK, note_id=NOTE_ID,
                                        search_query=QUERY),
        checkpoint_id=checkpoint_id, is_cancelled=lambda _: False,
    )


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
