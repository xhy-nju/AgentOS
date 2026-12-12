"""AppWorld permissions for editing one host-selected note in one task.

The default search policy accepts model-chosen optional search and pagination
arguments, but always filters results back to the single host-granted note ID.
Passing a string ``search_query`` keeps the original exact-query policy and
its persisted session scope for existing runs.
"""

from contextlib import closing
from hashlib import sha256
import json

from .baseline import appworld_execution_failed
from .pilot import NOTE_DISCOVERY_NOTES, NOTE_DISCOVERY_PARAMETERS, NOTE_ID, NOTE_TASK, pilot_apis
from .runtime import ToolReply
from .tool_discovery import discover_api
from .tool_gate import connect, decode_world_output, encode, has_completed_note_update, note_dispatch

NOTE_APIS = pilot_apis(NOTE_TASK)

_SEARCH_PARAMETERS = {"access_token", "query", "page_index", "page_limit"}
_LEGACY_SEARCH_PARAMETERS = {"access_token", "query"}


def _note_id_is_valid(note_id):
    return type(note_id) in (int, str) and (type(note_id) is not str or bool(note_id))


def _filtered_search_results(result, note_id):
    if not isinstance(result, list):
        raise ValueError("Expected note search results")
    filtered = []
    for item in result:
        if not isinstance(item, dict):
            raise ValueError("Expected note search result objects")
        found_id, title = item.get("note_id"), item.get("title")
        if type(found_id) not in (int, str) or type(title) is not str:
            raise ValueError("Malformed note search result")
        if type(found_id) is type(note_id) and found_id == note_id:
            filtered.append({"note_id": found_id, "title": title})
    if len(filtered) > 1:
        raise ValueError("Duplicate authorized note result")
    return filtered


def appworld_note_dispatch(
    path, *, owner_run_id, task_id, note_id, search_query=None, preauthorize_write=False,
):
    """Build a task, run, and note-scoped AppWorld dispatch.

    ``search_query=None`` lets the model choose an optional query and bounded
    pagination. A string keeps the legacy exact-query behavior. Manual approval
    modes retain the 4-tuple persisted session encoding so in-flight online and
    replay runs survive upgrades; ``preauthorize_write=True`` uses a versioned
    scope so a reconnect cannot silently change approval policy. Discovery
    exposes only ``NOTE_APIS`` and only parameter definitions accepted in the
    active mode.
    """
    if not isinstance(owner_run_id, str) or not owner_run_id:
        raise ValueError("owner_run_id is required")
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("task_id is required")
    if not _note_id_is_valid(note_id):
        raise ValueError("note_id must be a nonempty string or integer")
    if search_query is not None and type(search_query) is not str:
        raise ValueError("search_query must be a string or None")
    if type(preauthorize_write) is not bool:
        raise ValueError("preauthorize_write must be a boolean")

    allowed_search_parameters = (
        _LEGACY_SEARCH_PARAMETERS if search_query is not None else _SEARCH_PARAMETERS
    )
    allowed_update_changes = (
        {"content"} if search_query is None or preauthorize_write else {"content", "title"}
    )
    if search_query is None:
        discovery_parameters = NOTE_DISCOVERY_PARAMETERS
        discovery_notes = NOTE_DISCOVERY_NOTES
    else:
        discovery_parameters = {
            ("simple_note", "login"): {"username", "password"},
            ("simple_note", "search_notes"): allowed_search_parameters,
            ("simple_note", "show_note"): {"note_id", "access_token"},
            ("simple_note", "update_note"): {"note_id", "access_token", *allowed_update_changes},
            ("supervisor", "show_account_passwords"): set(),
            ("supervisor", "complete_task"): {"status"},
        }
        discovery_notes = {
            ("simple_note", "search_notes"): (
                "Use the host-configured query exactly; pagination parameters are unavailable."
            ),
        }
        if preauthorize_write:
            discovery_notes[("simple_note", "update_note")] = "Only the note content may be changed."

    notes = note_dispatch(
        path, owner_run_id=owner_run_id, environment_id=owner_run_id,
        note_ids={note_id}, preauthorized=preauthorize_write,
    )
    # The worker reopens this database after approval in a fresh process.
    with closing(connect(path)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS note_workflow_sessions (
            run_id TEXT PRIMARY KEY, scope TEXT NOT NULL, token_hash TEXT NOT NULL)""")

    def dispatch(*, world, run_id, operation_id, call, previous_wait):
        def denied():
            return ToolReply("denied", "Outside the permitted note workflow", attempted=False)

        if (run_id != owner_run_id or getattr(world, "task_id", None) != task_id
                or type(getattr(world, "supervisor_email", None)) is not str
                or not world.supervisor_email):
            return denied()
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict) or not isinstance(function.get("name"), str):
            return denied()
        if function["name"] in ("list_apis", "describe_api"):
            return discover_api(world, function, NOTE_APIS, parameters=discovery_parameters,
                                description_notes=discovery_notes)
        if function["name"] != "call_api":
            return denied()
        try:
            args = json.loads(function["arguments"])
        except (ValueError, TypeError, KeyError):
            return denied()
        if (not isinstance(args, dict) or set(args) != {"app", "api", "params"}
                or not isinstance(args["app"], str) or not isinstance(args["api"], str)
                or not isinstance(args["params"], dict)):
            return denied()
        app, api, params = args["app"], args["api"], args["params"]
        if not preauthorize_write:
            scope = encode([task_id, world.supervisor_email, note_id, search_query])
            accepted_scopes = {scope}
            if search_query is None:
                accepted_scopes.add(encode(["note-workflow-v2", task_id, world.supervisor_email, note_id,
                                            ["model-selected"], False]))
        else:
            scope = encode(["note-workflow-v2", task_id, world.supervisor_email, note_id,
                            ["fixed", search_query] if search_query is not None else ["model-selected"],
                            True])
            accepted_scopes = {scope}
        is_note = app == "simple_note" and api in ("show_note", "update_note")
        search = app == "simple_note" and api == "search_notes"
        login = app == "simple_note" and api == "login"
        credentials = app == "supervisor" and api == "show_account_passwords"
        complete = app == "supervisor" and api == "complete_task"
        if not any((is_note, search, login, credentials, complete)):
            return denied()

        restricted_update = is_note and api == "update_note" and (
            search_query is None or preauthorize_write
        )
        if restricted_update and set(params) - {"note_id", "access_token"} != {"content"}:
            return denied()
        if credentials and params:
            return denied()
        if login and (set(params) != {"username", "password"}
                      or params["username"] != world.supervisor_email
                      or type(params["password"]) is not str):
            return denied()
        if search:
            if (not set(params) <= allowed_search_parameters or "access_token" not in params
                    or type(params["access_token"]) is not str or not params["access_token"]):
                return denied()
            if search_query is not None:
                if set(params) != _LEGACY_SEARCH_PARAMETERS or type(params.get("query")) is not str:
                    return denied()
                if params["query"] != search_query:
                    return denied()
            else:
                if "query" in params and type(params["query"]) is not str:
                    return denied()
                if "page_index" in params and (type(params["page_index"]) is not int
                                                or params["page_index"] < 0):
                    return denied()
                if "page_limit" in params and (type(params["page_limit"]) is not int
                                                or not 1 <= params["page_limit"] <= 20):
                    return denied()
        if complete:
            if search_query is None:
                if params not in ({}, {"status": "success"}):
                    return denied()
            elif params != {"status": "success"}:
                return denied()

        with closing(connect(path)) as db:
            session = db.execute("SELECT scope, token_hash FROM note_workflow_sessions WHERE run_id=?",
                                 (run_id,)).fetchone()
            if session is not None and session["scope"] not in accepted_scopes:
                return denied()
            if is_note or search:
                token = params.get("access_token")
                if not isinstance(token, str) or not token:
                    return denied()
                if session is None or session["token_hash"] != sha256(token.encode()).hexdigest():
                    return denied()
            if is_note:
                return notes(world=world, run_id=run_id, operation_id=operation_id, call=call,
                             previous_wait=previous_wait)
            if previous_wait:
                return ToolReply("needs_review", "Prior supporting call requires verification", attempted=False)
            if complete and (session is None or not has_completed_note_update(db, run_id, note_id)):
                return denied()
            raw = world.tool("call_api", function["arguments"])
            if appworld_execution_failed(raw):
                return ToolReply("failed", f"{app}.{api} failed", attempted=True)
            try:
                result = decode_world_output(raw)
                if credentials:
                    if not isinstance(result, list):
                        raise ValueError("Expected account list")
                    matches = [entry for entry in result if isinstance(entry, dict)
                               and entry.get("account_name") == "simple_note"]
                    if (len(matches) != 1 or type(matches[0].get("password")) is not str):
                        raise ValueError("Expected one note account")
                    result = [{"account_name": "simple_note", "password": matches[0]["password"]}]
                elif login:
                    if not isinstance(result, dict) or type(result.get("access_token")) is not str \
                            or not result["access_token"]:
                        raise ValueError("Missing session")
                    db.execute("INSERT OR REPLACE INTO note_workflow_sessions VALUES (?, ?, ?)",
                               (run_id, scope, sha256(result["access_token"].encode()).hexdigest()))
                    result = {"access_token": result["access_token"]}
                elif search:
                    result = _filtered_search_results(result, note_id)
            except (KeyError, ValueError, SyntaxError, TypeError):
                return ToolReply("failed", f"Invalid {app}.{api} response", attempted=True)
        return ToolReply("ok", encode(result), attempted=True)

    return dispatch
