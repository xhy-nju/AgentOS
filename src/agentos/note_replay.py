"""Fixed seven-decision AppWorld note workflow used for repeatable local experiments."""

from hashlib import sha256
import json

from agentos.appworld_runtime import execute_appworld_claim
from agentos.note_workflow import NOTE_ID, NOTE_TASK as TASK, appworld_note_dispatch
from agentos.runtime import Limits
from agentos.tool_gate import decode_world_output


QUERY = "Bucket List"
# Identify the line in the locally installed fixture without bundling its text.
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


def run_segment(db, root, world_url, run_id, checkpoint_id=None, *, is_cancelled=lambda _: False):
    db.parent.mkdir(parents=True, exist_ok=True)
    root.mkdir(parents=True, exist_ok=True)
    return execute_appworld_claim(
        run_id=run_id, db=db, root=root, task_id=TASK, world_url=world_url,
        limits=LIMITS, model_call=replay_decision,
        dispatch=appworld_note_dispatch(db, owner_run_id=run_id, task_id=TASK, note_id=NOTE_ID,
                                        search_query=QUERY),
        checkpoint_id=checkpoint_id, is_cancelled=is_cancelled,
    )
