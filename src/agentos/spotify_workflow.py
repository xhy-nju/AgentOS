"""Read-only Spotify access scoped to one initialized AppWorld task."""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path

import httpx

from .baseline import appworld_execution_failed
from .pilot import (
    SPOTIFY_DISCOVERY_NOTES,
    SPOTIFY_DISCOVERY_PARAMETERS,
    SPOTIFY_READS,
    SPOTIFY_TASK,
    pilot_apis,
)
from .runtime import ToolReply
from .tool_discovery import discover_api
from .tool_gate import connect, decode_world_output, encode


# Spotify mutations are intentionally absent. Completing the active task is the
# only permitted write outside the read-only Spotify APIs.
SPOTIFY_APIS = pilot_apis(SPOTIFY_TASK)
_SEARCH_PARAMS = SPOTIFY_DISCOVERY_PARAMETERS[("spotify", "search_songs")]
_DISCOVERY_PARAMS = SPOTIFY_DISCOVERY_PARAMETERS
_DISCOVERY_NOTES = SPOTIFY_DISCOVERY_NOTES
_SESSION_SCHEMA = """CREATE TABLE IF NOT EXISTS spotify_workflow_sessions (
    run_id TEXT PRIMARY KEY, scope TEXT NOT NULL, token_hash TEXT NOT NULL
)"""
_IDS_SCHEMA = """CREATE TABLE IF NOT EXISTS spotify_workflow_ids (
    run_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('playlist', 'song')),
    item_id INTEGER NOT NULL CHECK(item_id > 0), PRIMARY KEY(run_id, kind, item_id)
)"""


def _positive_id(value):
    return type(value) is int and value > 0


def _token_hash(value):
    return sha256(value.encode("utf-8")).hexdigest()


def _decode_result(raw, app, api):
    if appworld_execution_failed(raw):
        return None, ToolReply("failed", f"{app}.{api} failed", attempted=True)
    try:
        return decode_world_output(raw), None
    except (SyntaxError, TypeError, ValueError):
        return None, ToolReply("failed", f"Invalid {app}.{api} response", attempted=True)


def _valid_params(app, api, params, email):
    if app == "supervisor" and api == "show_account_passwords":
        return not params
    if app == "supervisor" and api == "complete_task":
        answer = params.get("answer")
        return (set(params) <= {"answer", "status"} and isinstance(answer, str) and bool(answer.strip())
                and ("status" not in params or params["status"] == "success"))
    if app != "spotify":
        return False
    if api == "login":
        return (set(params) == {"username", "password"} and params["username"] == email
                and isinstance(params["password"], str) and bool(params["password"]))
    if api == "show_playlist_library":
        return (set(params) <= {"access_token", "page_index", "page_limit", "is_public"}
                and isinstance(params.get("access_token"), str) and bool(params["access_token"])
                and type(params.get("page_index", 0)) is int and params.get("page_index", 0) >= 0
                and type(params.get("page_limit", 5)) is int and 1 <= params.get("page_limit", 5) <= 20
                and ("is_public" not in params or params["is_public"] is None
                     or type(params["is_public"]) is bool))
    if api == "show_playlist":
        return (set(params) == {"playlist_id", "access_token"} and _positive_id(params.get("playlist_id"))
                and isinstance(params.get("access_token"), str) and bool(params["access_token"]))
    if api == "show_song":
        return set(params) == {"song_id"} and _positive_id(params.get("song_id"))
    if api == "search_songs":
        return (set(params) <= set(_SEARCH_PARAMS)
                and ("query" not in params or isinstance(params["query"], str))
                and ("sort_by" not in params or isinstance(params["sort_by"], str))
                and type(params.get("page_index", 0)) is int and params.get("page_index", 0) >= 0
                and type(params.get("page_limit", 5)) is int and 1 <= params.get("page_limit", 5) <= 20)
    return False


def _owned_library_rows(result, email):
    if not isinstance(result, list):
        raise ValueError("Expected playlist library")
    rows, playlist_ids, song_ids = [], set(), set()
    for item in result:
        if not isinstance(item, dict):
            continue
        owner = item.get("owner")
        if not isinstance(owner, dict) or owner.get("email") != email:
            continue
        ids = item.get("song_ids")
        playlist_id = item.get("playlist_id")
        if (not _positive_id(playlist_id) or not isinstance(ids, list)
                or any(not _positive_id(song_id) for song_id in ids)):
            raise ValueError("Invalid owned playlist identifiers")
        rows.append(item)
        playlist_ids.add(playlist_id)
        song_ids.update(ids)
    return rows, playlist_ids, song_ids


def appworld_spotify_dispatch(path, *, owner_run_id, task_id):
    """Build a persistent permission gate for one supervisor's Spotify data.

    Playlist and song IDs become eligible only after an authenticated page of
    the supervisor's own playlist library. The token hash and eligible IDs
    survive process restarts and remain bound to this run, task, and owner.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db:
        db.execute(_SESSION_SCHEMA)
        db.execute(_IDS_SCHEMA)

    def dispatch(*, world, run_id, operation_id, call, previous_wait):
        def denied():
            return ToolReply("denied", "Outside the permitted Spotify workflow", attempted=False)

        email = getattr(world, "supervisor_email", None)
        active_task = getattr(world, "task_id", None)
        if (run_id != owner_run_id or active_task != task_id
                or not isinstance(email, str) or not email):
            return denied()
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            return denied()
        scope = encode([task_id, email])

        # Scope-check catalog reads as well as API calls. A restored run cannot
        # reuse an old permission row after task or owner identity changes.
        with closing(connect(path)) as db:
            session = db.execute(
                "SELECT scope, token_hash FROM spotify_workflow_sessions WHERE run_id=?", (run_id,)
            ).fetchone()
            if session is not None and session["scope"] != scope:
                return denied()

            name = function.get("name")
            if name in ("list_apis", "describe_api"):
                return discover_api(world, function, SPOTIFY_APIS, parameters=_DISCOVERY_PARAMS,
                                    description_notes=_DISCOVERY_NOTES)
            if name != "call_api":
                return denied()
            try:
                request = json.loads(function["arguments"])
            except (KeyError, TypeError, ValueError):
                return denied()
            if (not isinstance(request, dict) or set(request) != {"app", "api", "params"}
                    or not isinstance(request.get("app"), str) or not isinstance(request.get("api"), str)
                    or not isinstance(request.get("params"), dict)):
                return denied()

            app, api, params = request["app"], request["api"], request["params"]
            if app not in SPOTIFY_APIS or api not in SPOTIFY_APIS[app] or not _valid_params(app, api, params, email):
                return denied()
            if app == "spotify" and api in SPOTIFY_READS:
                docs = getattr(world, "docs", None)
                app_docs = docs.get(app) if isinstance(docs, dict) else None
                spec = app_docs.get(api) if isinstance(app_docs, dict) else None
                if not isinstance(spec, dict) or spec.get("method") != "GET":
                    return denied()
            if previous_wait:
                return ToolReply("needs_review", "Prior call outcome requires verification", attempted=False)

            credentials = app == "supervisor" and api == "show_account_passwords"
            login = app == "spotify" and api == "login"
            if not (credentials or login):
                if session is None or not session["token_hash"]:
                    return denied()
                token_param = params.get("access_token")
                if api in ("show_playlist_library", "show_playlist"):
                    if not isinstance(token_param, str) or _token_hash(token_param) != session["token_hash"]:
                        return denied()
                if api in ("show_playlist", "show_song"):
                    kind, field = ("playlist", "playlist_id") if api == "show_playlist" else ("song", "song_id")
                    if db.execute("SELECT 1 FROM spotify_workflow_ids WHERE run_id=? AND kind=? AND item_id=?",
                                  (run_id, kind, params[field])).fetchone() is None:
                        return denied()
                if api == "search_songs" and db.execute(
                    "SELECT 1 FROM spotify_workflow_ids WHERE run_id=? AND kind='song' LIMIT 1", (run_id,)
                ).fetchone() is None:
                    return denied()

            try:
                raw = world.tool("call_api", function["arguments"])
            except (TimeoutError, httpx.TimeoutException):
                return ToolReply("needs_review", "AppWorld call outcome is unknown", attempted=True, timed_out=True)
            except Exception:
                return ToolReply("needs_review", "AppWorld call outcome is unknown", attempted=True)
            result, error = _decode_result(raw, app, api)
            if error:
                return error

            try:
                if credentials:
                    matches = [item for item in result if isinstance(item, dict)
                               and item.get("account_name") == "spotify"] if isinstance(result, list) else []
                    if len(matches) != 1 or not isinstance(matches[0].get("password"), str):
                        raise ValueError("Expected one Spotify account password")
                    result = [{"account_name": "spotify", "password": matches[0]["password"]}]
                elif login:
                    token = result.get("access_token") if isinstance(result, dict) else None
                    if not isinstance(token, str) or not token:
                        raise ValueError("Missing access token")
                    db.execute("INSERT OR REPLACE INTO spotify_workflow_sessions VALUES (?, ?, ?)",
                               (run_id, scope, _token_hash(token)))
                    result = {"access_token": token}
                elif api == "show_playlist_library":
                    rows, playlist_ids, song_ids = _owned_library_rows(result, email)
                    # The whole response is validated before any grant is added.
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        db.executemany("INSERT OR IGNORE INTO spotify_workflow_ids VALUES (?, 'playlist', ?)",
                                       [(run_id, item_id) for item_id in playlist_ids])
                        db.executemany("INSERT OR IGNORE INTO spotify_workflow_ids VALUES (?, 'song', ?)",
                                       [(run_id, item_id) for item_id in song_ids])
                        db.execute("COMMIT")
                    except Exception:
                        db.execute("ROLLBACK")
                        raise
                    result = rows
                elif api == "show_playlist":
                    if (not isinstance(result, dict) or type(result.get("playlist_id")) is not int
                            or result["playlist_id"] != params["playlist_id"]
                            or not isinstance(result.get("owner"), dict)
                            or result["owner"].get("email") != email):
                        raise ValueError("Playlist response is outside the owner scope")
                elif api == "show_song":
                    if (not isinstance(result, dict) or type(result.get("song_id")) is not int
                            or result["song_id"] != params["song_id"]):
                        raise ValueError("Song response does not match the requested ID")
                elif api == "search_songs":
                    if not isinstance(result, list):
                        raise ValueError("Expected song search results")
                    eligible = {row[0] for row in db.execute(
                        "SELECT item_id FROM spotify_workflow_ids WHERE run_id=? AND kind='song'", (run_id,)
                    )}
                    # Preserve catalog ordering; only remove rows outside the attested owner scope.
                    result = [item for item in result if isinstance(item, dict)
                              and type(item.get("song_id")) is int and item["song_id"] in eligible]
            except (KeyError, TypeError, ValueError):
                return ToolReply("failed", f"Invalid {app}.{api} response", attempted=True)

        return ToolReply("ok", encode(result), attempted=True)

    return dispatch
