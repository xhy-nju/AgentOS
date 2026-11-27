"""Offline handoff example: one model request must never turn into two."""

import argparse
import json
from pathlib import Path
from uuid import uuid4

from agentos.runtime import Limits, ToolReply, execute_claimed_run


class Notes:
    task_id = "offline-notes"
    docs = {"simple_note": {"show_note": {}}}


def run(db):
    run_id = uuid4().hex
    received = {"model_requests": 0, "tool_requests": 0}

    def model(messages):
        received["model_requests"] += 1
        call = {"id": "list", "type": "function", "function": {
            "name": "list_apis", "arguments": json.dumps({"app": "simple_note"})}}
        return {"role": "assistant", "tool_calls": [call]}, {"prompt_tokens": 8, "completion_tokens": 4}

    def dispatch(*, run_id, operation_id, call, previous_wait):
        received["tool_requests"] += 1
        app = json.loads(call["function"]["arguments"])["app"]
        return ToolReply("ok", json.dumps(list(Notes.docs[app])), attempted=True)

    result = execute_claimed_run(run_id=run_id, db=db, world=Notes(), task={"instruction": "查看可用的笔记工具"},
                                 experiment=f"agentos-{run_id}", limits=Limits(1, 4, 60),
                                 model_call=model, dispatch=dispatch, is_cancelled=lambda _: False)
    return {**result, "observed_by_adapters": received}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path(".agentos/runs.sqlite3"))
    print(json.dumps(run(parser.parse_args().db), ensure_ascii=False, indent=2))
