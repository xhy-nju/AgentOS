"""B2 Simple Note permissions and durable write intents for a single-writer world."""

import ast
import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from functools import partial

import httpx

from .baseline import appworld_execution_failed


@dataclass(frozen=True)
class Outcome:
    status: str
    value: object = None
    attempted: bool = False
    timed_out: bool = False


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def decode_world_output(value):
    """AppWorld prints API results; local adapters may return already-decoded values."""
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return ast.literal_eval(value)


def connect(path):
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS tool_operations (
        run_id TEXT NOT NULL, op_id TEXT NOT NULL, digest TEXT NOT NULL,
        request TEXT NOT NULL, state TEXT NOT NULL, result TEXT, observed_difference INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (run_id, op_id))""")
    return db


def approve(path, run_id, op_id, digest):
    """Return whether this exact request has been approved (including on replay)."""
    from .queue import wake_approved

    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        has_queue = db.execute("SELECT 1 FROM sqlite_master WHERE name='queue_segments'").fetchone()
        if has_queue and db.execute("""SELECT 1 FROM queue_runs WHERE run_id=? AND executor IN ('note-replay','online','local-files')
                AND (cancel_requested_at IS NOT NULL OR stop_reason='needs_review')""", (run_id,)).fetchone():
            return False
        updated = db.execute("""UPDATE tool_operations SET state='approved'
                      WHERE run_id=? AND op_id=? AND digest=? AND state='pending'""",
                   (run_id, op_id, digest))
        if updated.rowcount and has_queue and db.execute(
            "SELECT 1 FROM queue_runs WHERE run_id=? AND executor='local-files'", (run_id,)
        ).fetchone():
            db.execute("INSERT INTO local_events(run_id,action,detail) VALUES (?,?,?)",
                       (run_id, "approved", op_id))
        matched = db.execute("""SELECT 1 FROM tool_operations WHERE run_id=? AND op_id=?
                             AND digest=? AND state!='pending'""", (run_id, op_id, digest)).fetchone() is not None
        if matched and has_queue:
            wake_approved(db, run_id)
        return matched


def has_completed_note_update(db, run_id, note_id):
    rows = db.execute("SELECT request, result FROM tool_operations WHERE run_id=? AND state='done'", (run_id,))
    for row in rows:
        request = json.loads(row["request"])
        if (request["api"] == "simple_note.update_note" and request["note_id"] == note_id
                and not appworld_execution_failed(json.loads(row["result"]))):
            return True
    return False


class NoteGate:
    """Bind trusted run scope and a persistent environment generation to a tool adapter."""

    def __init__(self, path, run_id, environment_id, note_ids, tool):
        if not run_id or not environment_id:
            raise ValueError("run_id and environment_id are required")
        self.path = path
        self.run_id = run_id
        self.environment_id = environment_id
        self.note_ids = frozenset(note_ids)
        self.tool = tool

    def _read(self, identity):
        return self.tool("call_api", encode({"app": "simple_note", "api": "show_note", "params": identity}))

    def _matches(self, identity, changes):
        """Observe the scoped note and separately report transport timeouts."""
        try:
            note = decode_world_output(self._read(identity))
        except (TimeoutError, httpx.TimeoutException):
            return None, True
        except Exception:
            return None, False
        if (not isinstance(note, dict) or type(note.get("note_id")) is not type(identity["note_id"])
                or note["note_id"] != identity["note_id"] or not changes.keys() <= note.keys()):
            return None, False
        return all(note[k] == v for k, v in changes.items()), False

    def execute(self, op_id, name, arguments, *, reconcile=False, preauthorized=False):
        """Reuse op_id on resume. Reconcile only after reclaiming an inactive worker."""
        try:
            args = json.loads(arguments)
        except (TypeError, ValueError):
            return Outcome("denied", "Invalid JSON arguments")
        if not isinstance(args, dict) or name != "call_api" or args.get("app") != "simple_note":
            return Outcome("denied", "Expected a Simple Note API call")
        params = args.get("params")
        if (not isinstance(params, dict) or type(params.get("note_id")) not in (int, str)
                or params["note_id"] not in self.note_ids):
            return Outcome("denied", "Note outside permitted scope")
        identity = {k: params[k] for k in ("note_id", "access_token") if k in params}
        if "access_token" in identity and not isinstance(identity["access_token"], str):
            return Outcome("denied", "Invalid access token")
        changes = {k: v for k, v in params.items() if k not in identity}
        if args.get("api") == "show_note" and not changes:
            result = self._read(identity)
            return Outcome("failed" if appworld_execution_failed(result) else "done", result, attempted=True)
        if (args.get("api") != "update_note" or not op_id or not changes
                or not changes.keys() <= {"title", "content"} or not all(isinstance(v, str) for v in changes.values())):
            return Outcome("denied", "Action or parameters outside permitted scope")

        binding = [self.run_id, op_id, self.environment_id, name, args]
        if preauthorized:
            binding.append("host-preauthorized")
        digest = hashlib.sha256(encode(binding).encode()).hexdigest()
        request = {"api": "simple_note.update_note", "note_id": params["note_id"], "changes": changes}
        key = (self.run_id, op_id)
        with closing(connect(self.path)) as db:
            lookup = "SELECT * FROM tool_operations WHERE run_id=? AND op_id=?"
            row = db.execute(lookup, key).fetchone()
            attempted = timed_out = False
            if row is None:
                if reconcile:
                    return Outcome("needs_review", "Missing write intent")
                # A preauthorized standard trial sends only the write. If its response
                # is lost there is no pre-write observation to justify automatic recovery.
                matches = None
                if not preauthorized:
                    matches, timed_out = self._matches(identity, changes)
                    attempted = True
                db.execute("""INSERT OR IGNORE INTO tool_operations
                              (run_id, op_id, digest, request, state, observed_difference)
                              VALUES (?, ?, ?, ?, ?, ?)""",
                           (*key, digest, encode(request), "approved" if preauthorized else "pending", matches is False))
                row = db.execute(lookup, key).fetchone()
                if not preauthorized and row["digest"] == digest:
                    return Outcome("pending", {**request, "digest": digest}, attempted, timed_out)
            if row["digest"] != digest:
                return Outcome("needs_review", "Operation bound to different request or environment", attempted, timed_out)
            if row["state"] in ("done", "failed"):
                state, result = row["state"], json.loads(row["result"])
                if state == "done" and appworld_execution_failed(result):
                    # Correct a failure cached by an older gateway without dispatching again.
                    state = "failed"
                    db.execute("UPDATE tool_operations SET state='failed' WHERE run_id=? AND op_id=?", key)
                return Outcome(state, result)
            if row["state"] == "pending":
                return Outcome("pending", {**request, "digest": digest})
            if row["state"] == "approved" and not reconcile:
                claimed = db.execute("""UPDATE tool_operations SET state='in_flight'
                                        WHERE run_id=? AND op_id=? AND state='approved'""", key)
                if claimed.rowcount:
                    try:
                        result = self.tool(name, encode(args))
                    except (TimeoutError, httpx.TimeoutException):
                        return Outcome("needs_review", "Write timed out", attempted=True, timed_out=True)
                    except Exception:
                        return Outcome("needs_review", "Write outcome unknown", attempted=True)
                    state = "failed" if appworld_execution_failed(result) else "done"
                    db.execute("UPDATE tool_operations SET state=?, result=? WHERE run_id=? AND op_id=?",
                               (state, encode(result), *key))
                    return Outcome(state, result, attempted=True)
            if reconcile and row["state"] == "in_flight" and row["observed_difference"]:
                matches, timed_out = self._matches(identity, changes)
                attempted = True
                if matches is True:
                    result = {"verified": True, "note_id": identity["note_id"]}
                    db.execute("UPDATE tool_operations SET state='done', result=? WHERE run_id=? AND op_id=?",
                               (encode(result), *key))
                    return Outcome("done", result, attempted=True)
            return Outcome("needs_review", "Write outcome unknown", attempted, timed_out)


def note_dispatch(path, *, owner_run_id, environment_id, note_ids, notes=None, preauthorized=False):
    """Build a runtime dispatch for one exclusively owned note scope.

    Supply SimulatedNotes for execute_claimed_run. execute_appworld_claim supplies
    the active AppWorldSession as world on each dispatch.
    """
    from .runtime import ToolReply

    scope = frozenset(note_ids)

    def dispatch(*, run_id, operation_id, call, previous_wait, world=None):
        if run_id != owner_run_id:
            return ToolReply("denied", "Run outside gateway scope", attempted=False)
        if notes is None:
            tool = world.tool
        else:
            if notes.environment_id != environment_id:
                return ToolReply("needs_review", "Note environment changed", attempted=False)
            tool = partial(notes.tool, run_id=run_id, operation_id=operation_id)
        gate = NoteGate(path, run_id, environment_id, scope, tool)
        function = call["function"]
        result = gate.execute(operation_id, function["name"], function["arguments"],
                              reconcile=previous_wait == "needs_review", preauthorized=preauthorized)
        kind = {"done": "ok", "failed": "failed", "pending": "needs_approval", "denied": "denied",
                "needs_review": "needs_review"}[result.status]
        content = result.value if isinstance(result.value, str) else encode(result.value)
        return ToolReply(kind, content, attempted=result.attempted, timed_out=result.timed_out)

    return dispatch
