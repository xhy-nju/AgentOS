"""AppWorld permissions for editing one host-selected note in one task."""

from contextlib import closing
from hashlib import sha256
import json

from .baseline import appworld_execution_failed
from .runtime import ToolReply
from .tool_gate import connect, decode_world_output, encode, has_completed_note_update, note_dispatch


def appworld_note_dispatch(path, *, owner_run_id, task_id, note_id, search_query):
    """Extend the approval gateway with the scoped setup and completion calls."""
    notes = note_dispatch(path, owner_run_id=owner_run_id, environment_id=owner_run_id, note_ids={note_id})
    # The worker reopens this database after approval in a fresh process.
    with closing(connect(path)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS note_workflow_sessions (
            run_id TEXT PRIMARY KEY, scope TEXT NOT NULL, token_hash TEXT NOT NULL)""")

    def dispatch(*, world, run_id, operation_id, call, previous_wait):
        def denied():
            return ToolReply("denied", "Outside the permitted note workflow", attempted=False)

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
        is_note = app == "simple_note" and api in ("show_note", "update_note")
        search = app == "simple_note" and api == "search_notes"
        login = app == "simple_note" and api == "login"
        credentials = app == "supervisor" and api == "show_account_passwords"
        complete = app == "supervisor" and api == "complete_task"
        if not any((is_note, search, login, credentials, complete)):
            return denied()
        if credentials and params:
            return denied()
        if login and (set(params) != {"username", "password"} or params["username"] != world.supervisor_email
                      or not isinstance(params["password"], str)):
            return denied()
        if search and (set(params) != {"query", "access_token"} or params["query"] != search_query):
            return denied()
        if complete and params != {"status": "success"}:
            return denied()
        with closing(connect(path)) as db:
            session = db.execute("SELECT scope, token_hash FROM note_workflow_sessions WHERE run_id=?",
                                 (run_id,)).fetchone()
            if session is not None and session["scope"] != scope:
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
                    matches = [entry for entry in result if entry["account_name"] == "simple_note"]
                    if len(matches) != 1 or not isinstance(matches[0]["password"], str):
                        raise ValueError("Expected one note account")
                    result = [{"account_name": "simple_note", "password": matches[0]["password"]}]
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
