"""AppWorld permissions for editing one host-selected note in one task."""

from contextlib import closing
from hashlib import sha256
import json

from .baseline import appworld_execution_failed
from .pilot import NOTE_TASK
from .runtime import ToolReply
from .tool_gate import connect, decode_world_output, encode, has_completed_note_update, note_dispatch

NOTE_ID = 318  # Host-selected authorization for the training note.


def appworld_note_dispatch(path, *, owner_run_id, task_id, note_id, search_query):
    """Extend the approval gateway with the scoped setup and completion calls."""
    return scoped_app_dispatch(path, owner_run_id=owner_run_id, task_id=task_id, app_name="simple_note",
                               note_id=note_id, search_query=search_query)


def scoped_app_dispatch(path, *, owner_run_id, task_id, app_name, note_id=None, search_query=None, read_apis=()):
    """Bind the selected simulated account, its issued session and permitted business operations."""
    notes = (note_dispatch(path, owner_run_id=owner_run_id, environment_id=owner_run_id, note_ids={note_id})
             if note_id is not None else None)
    # The worker reopens this database after approval in a fresh process.
    with closing(connect(path)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS note_workflow_sessions (
            run_id TEXT PRIMARY KEY, scope TEXT NOT NULL, token_hash TEXT NOT NULL)""")

    def dispatch(*, world, run_id, operation_id, call, previous_wait):
        def denied():
            return ToolReply("denied", "Outside the permitted task scope", attempted=False)

        if run_id != owner_run_id or world.task_id != task_id or not world.supervisor_email:
            return denied()
        function = call["function"]
        if function["name"] != "call_api":
            return denied()
        try:
            args = json.loads(function["arguments"])
        except (ValueError, TypeError):
            return denied()
        if not isinstance(args, dict) or set(args) != {"app", "api", "params"} or not isinstance(args["params"], dict):
            return denied()
        app, api, params = args["app"], args["api"], args["params"]
        scope = encode([task_id, world.supervisor_email, note_id, search_query])
        if app_name != "simple_note":
            scope = encode([task_id, world.supervisor_email, app_name, sorted(read_apis)])
        is_note = notes is not None and app == "simple_note" and api in ("show_note", "update_note")
        search = notes is not None and app == "simple_note" and api == "search_notes"
        read = (app == app_name and api in read_apis and
                world.docs.get(app, {}).get(api, {}).get("method") == "GET")
        login = app == app_name and api == "login"
        credentials = app == "supervisor" and api == "show_account_passwords"
        complete = app == "supervisor" and api == "complete_task"
        if not any((is_note, search, read, login, credentials, complete)):
            return denied()
        if credentials and params:
            return denied()
        if login and (set(params) != {"username", "password"} or params["username"] != world.supervisor_email
                      or not isinstance(params["password"], str)):
            return denied()
        if (search and search_query is not None
                and (set(params) != {"query", "access_token"} or params["query"] != search_query)):
            return denied()
        if complete and search_query is not None and params != {"status": "success"}:
            return denied()
        if complete and (params.get("status", "success") != "success" or
                         not set(params) <= ({"status"} if notes else {"status", "answer"})):
            return denied()
        with closing(connect(path)) as db:
            session = db.execute("SELECT scope, token_hash FROM note_workflow_sessions WHERE run_id=?",
                                 (run_id,)).fetchone()
            if session is not None and session["scope"] != scope:
                return denied()
            if read and session is None:
                return denied()
            if is_note or search or (read and "access_token" in params):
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
            if complete and (session is None or (notes and not has_completed_note_update(db, run_id, note_id))):
                return denied()
            raw = world.tool("call_api", function["arguments"])
            if appworld_execution_failed(raw):
                return ToolReply("failed", f"{app}.{api} failed", attempted=True)
            try:
                result = decode_world_output(raw)
                if credentials:
                    matches = [entry for entry in result if entry["account_name"] == app_name]
                    if len(matches) != 1 or not isinstance(matches[0]["password"], str):
                        raise ValueError("Expected one matching account")
                    result = [{"account_name": app_name, "password": matches[0]["password"]}]
                elif login:
                    token = result["access_token"]
                    if not isinstance(token, str) or not token:
                        raise ValueError("Missing session")
                    db.execute("INSERT OR REPLACE INTO note_workflow_sessions VALUES (?, ?, ?)",
                               (run_id, scope, sha256(token.encode()).hexdigest()))
                    result = {"access_token": token}
                elif search:
                    if not isinstance(result, list):
                        raise ValueError("Expected note search results")
                    result = [{"note_id": item["note_id"], "title": item["title"]}
                              for item in result if item["note_id"] == note_id]
            except (KeyError, ValueError, SyntaxError, TypeError):
                return ToolReply("failed", f"Invalid {app}.{api} response", attempted=True)
        return ToolReply("ok", encode(result), attempted=True)

    return dispatch
