"""Opt-in M2 acceptance test using the local M1 note trajectory and real AppWorld."""

import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit

import pytest


def actions_from(trace):
    actions = []
    for block in re.findall(r"```python\s*\n(.*?)\n```", trace.read_text(encoding="utf-8"), re.S):
        expression = ast.parse(block.strip(), mode="eval").body
        call = expression.args[0]
        actions.append({"app": call.func.value.attr, "api": call.func.attr,
                        "params": ast.literal_eval(call.keywords[0].value)})
    return actions


def replay_worker():
    from agentos import baseline, cli

    actions = actions_from(Path(os.environ["AGENTOS_M1_TRACE"]))

    def decide(_client, _model, messages):
        seen = [m for m in messages if m["role"] == "tool"]
        index = len(seen)
        action = actions[index]
        if "access_token" in action["params"]:
            # Bind subsequent reads/writes to THIS experiment's simulated login.
            login = json.loads(json.loads(seen[1]["content"]))
            action["params"]["access_token"] = login["access_token"]
        call = {"id": str(index), "type": "function", "function": {
            "name": "call_api", "arguments": json.dumps(action)}}
        return {"role": "assistant", "tool_calls": [call]}, {}

    baseline.decide = decide
    os.environ.update(LLM_MODEL_ID="m1-note-action-replay", LLM_BASE_URL="http://replay.invalid",
                      LLM_API_KEY="local-replay")
    return cli.main()


@pytest.mark.skipif(not os.getenv("AGENTOS_M1_TRACE"), reason="requires M1 trajectory and local AppWorld")
def test_real_world_across_cli_processes(tmp_path):
    trace = Path(os.environ["AGENTOS_M1_TRACE"])
    task_id = "cf6abd2_1"
    outputs = trace.parents[4]
    db = tmp_path / "runs.db"

    def run(*args):
        process = subprocess.run([sys.executable, __file__, "--db", str(db), *args],
                                 capture_output=True, text=True, check=True)
        return json.loads(process.stdout)

    args = ["baseline", "--mode", "b1", "--task-id", task_id, "--max-steps", "18", "--max-tools", "32"]
    normal = run(*args)
    paused = run(*args, "--pause-after-api", "simple_note.update_note")
    assert paused["status"] == "paused" and paused["result"]["score"] is None
    final = run("resume", paused["id"])
    assert final["id"] == paused["id"] and final["status"] == "succeeded"
    expected = {"success": True, "passed": 8, "total": 8}
    assert normal["result"]["score"] == final["result"]["score"] == expected
    assert normal["result"]["stats"] == final["result"]["stats"]
    def note_updates(segment):
        log = outputs / segment / "tasks" / task_id / "logs" / "api_calls.jsonl"
        requests = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        return sum(row["method"].upper() == "PATCH" and
                   urlsplit(row["url"]).path.startswith("/simple_note/notes/") for row in requests)

    assert note_updates(normal["result"]["experiment"]) == 1
    counts = [note_updates(segment) for segment in final["result"]["segments"]]
    assert counts == [1, 0]
    print(f"Replay normal={normal['id']} resumed={final['id']} writes={counts} score=8/8")


if __name__ == "__main__":
    raise SystemExit(replay_worker())
