import json
from concurrent.futures import ThreadPoolExecutor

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
