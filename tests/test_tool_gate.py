import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from agentos.cli import main
from agentos.tool_gate import NoteGate


class Notes:
    def __init__(self):
        self.content = "old"
        self.writes = []
        self.drop = False

    def tool(self, name, arguments):
        args = json.loads(arguments)
        assert name == "call_api"
        if args["api"] == "show_note":
            return {"note_id": args["params"]["note_id"], "content": self.content}
        assert args["api"] == "update_note"
        self.content = args["params"]["content"]
        self.writes.append(self.content)
        if self.drop:
            raise TimeoutError
        return "ok"


def request(api="update_note", **params):
    return json.dumps({"app": "simple_note", "api": api, "params": {"note_id": 1, **params}})


@pytest.fixture
def setup(tmp_path):
    notes = Notes()
    path = tmp_path / "runs.db"
    gate = NoteGate(path, "run", "world-generation-1", {1}, notes.tool)
    return notes, gate, ["--db", str(path), "approve", "run", "step-1"]


def test_permissions_and_scoped_approval(setup):
    notes, gate, approve = setup
    def call(args):
        return gate.execute("step-1", "call_api", args)
    assert call(request("show_note")).value["content"] == "old"
    for args in (request("delete_note"), request(note_id=2, content="new"), request(admin=True), "bad"):
        assert call(args).status == "denied"
    args = request(content="new")
    pending = call(args)
    assert pending.status == "pending"
    assert main([*approve, "wrong"]) == 1
    assert call(args).status == "pending"
    assert notes.writes == []
    for _ in range(2):
        assert main([*approve, pending.value["digest"]]) == 0
    assert call(request(content="changed")).status == "needs_review"
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(lambda _: call(args).status, range(2)))
    assert "done" in statuses
    assert call(args).value == "ok"
    assert notes.writes == ["new"]


@pytest.mark.parametrize("initial,observed,status", [
    ("old", "new", "done"), ("old", "old", "needs_review"), ("new", "new", "needs_review"),
])
def test_lost_response(setup, initial, observed, status):
    notes, gate, approve = setup
    notes.content = initial
    notes.drop = True
    args = ("step-1", "call_api", request(content="new"))
    pending = gate.execute(*args)
    assert main([*approve, pending.value["digest"]]) == 0
    assert gate.execute(*args).status == "needs_review"
    assert notes.content == "new"
    notes.content = observed
    restored = NoteGate(gate.path, "run", gate.environment_id, {1}, notes.tool)
    other = NoteGate(gate.path, "run", "new-generation", {1}, notes.tool)
    assert other.execute(*args, reconcile=True).status == "needs_review"
    assert restored.execute(*args, reconcile=True).status == status
    assert restored.execute(*args).status == status
    assert notes.writes == ["new"]


@pytest.mark.parametrize(("response", "status"), [
    ("Execution failed: read rejected", "failed"),
    ({"note_id": 1, "content": "Execution failed yesterday"}, "done"),
])
def test_note_read_distinguishes_errors_from_note_content(setup, response, status):
    _, gate, _ = setup
    gate.tool = lambda name, arguments: response
    result = gate.execute("step-1", "call_api", request("show_note"))
    assert (result.status, result.value, result.attempted) == (status, response, True)


@pytest.mark.parametrize("legacy_done", [False, True], ids=["new-response", "old-cache"])
def test_explicit_write_failure_survives_replay(setup, legacy_done):
    notes, gate, approve_args = setup
    failure = "Execution failed. Traceback: rejected note update"
    args = ("step-1", "call_api", request(content="new"))
    pending = gate.execute(*args)
    assert main([*approve_args, pending.value["digest"]]) == 0
    attempts = []

    def reject(name, arguments):
        attempts.append(json.loads(arguments)["api"])
        return failure

    if legacy_done:
        with closing(sqlite3.connect(gate.path)) as db, db:
            db.execute("UPDATE tool_operations SET state='done', result=? WHERE run_id=? AND op_id=?",
                       (json.dumps(failure), gate.run_id, "step-1"))

    gate = NoteGate(gate.path, gate.run_id, gate.environment_id, {1}, reject)
    result = gate.execute(*args)
    assert (result.status, result.value, result.attempted) == ("failed", failure, not legacy_done)
    with closing(sqlite3.connect(gate.path)) as db:
        state, = db.execute("SELECT state FROM tool_operations WHERE run_id=? AND op_id=?",
                            (gate.run_id, "step-1")).fetchone()
    assert state == "failed"

    reopened = NoteGate(gate.path, gate.run_id, gate.environment_id, {1}, reject)
    for reconcile in (True, False):
        replay = reopened.execute(*args, reconcile=reconcile)
        assert (replay.status, replay.value, replay.attempted) == ("failed", failure, False)
    assert attempts == ([] if legacy_done else ["update_note"])
    assert notes.content == "old"


@pytest.mark.parametrize("lost", [False, True])
def test_host_preauthorized_write_is_sent_once_and_never_replayed(setup, lost):
    notes, gate, _ = setup
    notes.drop = lost
    args = ("op", "call_api", request(content="updated"))
    result = gate.execute(*args, preauthorized=True)
    expected = "needs_review" if lost else "done"
    assert (result.status, result.attempted, result.timed_out) == (expected, True, lost)
    restored = gate.execute(*args, reconcile=lost, preauthorized=True)
    assert (restored.status, restored.attempted) == (expected, False)
    assert notes.writes == ["updated"]


def test_changed_authorization_cannot_bypass_an_existing_pending_operation(setup):
    notes, gate, _ = setup
    args = ("op", "call_api", request(content="updated"))
    assert gate.execute(*args).status == "pending"
    assert gate.execute(*args, preauthorized=True).status == "needs_review"
    assert notes.writes == []
