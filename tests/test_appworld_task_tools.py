"""Opt-in M4 tool acceptance in AppWorld, with local decisions and no model API."""

import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from agentos.appworld_runtime import execute_appworld_claim
from agentos.note_replay import replay_decision
from agentos.runtime import Limits


def request(name, **arguments):
    return {"role": "assistant", "tool_calls": [{"id": uuid4().hex, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments)}}]}, {}


def api_call(app, api, **params):
    return request("call_api", app=app, api=api, params=params)


def note_model(messages):
    observations = [m for m in messages if m["role"] == "tool"]
    if not observations:
        return request("list_apis", app="simple_note")
    if len(observations) == 1:
        assert "search_notes" in json.loads(observations[0]["content"])
        return request("describe_api", app="simple_note", api="search_notes")
    # Use the existing note fixture after both discovery calls.
    return replay_decision([*messages[:2], *observations[2:]])


def spotify_model(messages):
    results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
    if not results:
        assert "Apps: spotify, supervisor." in messages[0]["content"]
        return request("list_apis", app="spotify")
    if len(results) == 1:
        assert "search_songs" in results[0] and "like_song" not in results[0]
        return request("describe_api", app="spotify", api="search_songs")
    if len(results) == 2:
        assert "sort_by" in {p["name"] for p in results[1]["parameters"]}
        return api_call("supervisor", "show_account_passwords")
    if len(results) == 3:
        [account] = results[-1]
        email = json.loads(messages[1]["content"])["supervisor"]["email"]
        return api_call("spotify", "login", username=email, password=account["password"])

    actions = [json.loads(call["function"]["arguments"]) for m in messages for call in m.get("tool_calls", [])]
    library_pages = sum(a.get("api") == "show_playlist_library" for a in actions)
    if not library_pages or (actions[-1].get("api") == "show_playlist_library" and len(results[-1]) == 20):
        return api_call("spotify", "show_playlist_library", access_token=results[3]["access_token"],
                        page_limit=20, page_index=library_pages)
    search_pages = sum(a.get("api") == "search_songs" and "params" in a for a in actions)
    if search_pages and results[-1]:
        return api_call("supervisor", "complete_task", answer=results[-1][0]["title"])
    return api_call("spotify", "search_songs", page_index=search_pages, page_limit=20, sort_by="-like_count")


@pytest.mark.skipif(not os.getenv("AGENTOS_TEST_WORLD_URL"), reason="requires local AppWorld")
@pytest.mark.parametrize("task_id,model,checks", [("cf6abd2_1", note_model, 8), ("82e2fac_1", spotify_model, 2)])
def test_granted_worker_in_real_appworld(tmp_path, task_id, model, checks):
    grants = json.loads((Path(__file__).parents[1] / "examples/m4_tool_grants.json").read_text())
    run_id = uuid4().hex
    result = execute_appworld_claim(
        run_id=run_id, task_id=task_id, db=tmp_path / "runs.db", root=Path(".appworld"),
        world_url=os.environ["AGENTOS_TEST_WORLD_URL"], limits=Limits(18, 32, 120),
        model_call=model, tool_grants=grants, is_cancelled=lambda _: False,
    )
    print(json.dumps({key: result.get(key) for key in ("task_id", "run_id", "experiment", "stop_reason",
                                                       "stats", "score")}))
    assert result["stop_reason"] == "task_completed", (result["stop_reason"], result.get("detail"))
    assert result["score"] == {"success": True, "passed": checks, "total": checks}


@pytest.mark.skipif(not os.getenv("AGENTOS_TEST_WORLD_OUTPUTS"), reason="requires local AppWorld request logs")
def test_authenticated_spotify_write_is_denied_before_appworld(tmp_path):
    from urllib.parse import urlsplit

    def request_write(messages):
        results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        if len(results) < 5:
            return spotify_model(messages)
        playlist = next(row for row in results[-1] if row["song_ids"])
        return api_call("spotify", "remove_song_from_playlist", playlist_id=playlist["playlist_id"],
                        song_id=playlist["song_ids"][0], access_token=results[3]["access_token"])

    task_id = "82e2fac_1"
    grants = json.loads((Path(__file__).parents[1] / "examples/m4_tool_grants.json").read_text())
    run_id = uuid4().hex
    result = execute_appworld_claim(
        run_id=run_id, task_id=task_id, db=tmp_path / "runs.db", root=Path(".appworld"),
        world_url=os.getenv("AGENTOS_TEST_WORLD_URL", "http://127.0.0.1:8901"), limits=Limits(18, 32, 120),
        model_call=request_write, tool_grants=grants, is_cancelled=lambda _: False,
    )
    log = Path(os.environ["AGENTOS_TEST_WORLD_OUTPUTS"]) / result["experiment"] / "tasks" / task_id / "logs/api_calls.jsonl"
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    requests = [(r["method"].upper(), urlsplit(r["url"]).path) for r in rows]
    assert result["stop_reason"] == "denied"
    assert requests == [("GET", "/supervisor/account_passwords"), ("POST", "/spotify/auth/token"),
                        ("GET", "/spotify/library/playlists")]
    print(f"Spotify write denied: run={run_id} experiment={result['experiment']} requests={len(rows)}")
