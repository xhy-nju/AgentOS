"""Cross-team handoff once the evaluation branch's note fixture is available."""

from contextlib import closing
import json
import sqlite3
from unittest.mock import Mock
from uuid import uuid4

import pytest

from agentos.runtime import Limits, execute_claimed_run


def test_committed_write_with_lost_response_pauses_for_review(tmp_path):
    notes_module = pytest.importorskip("agentos.simulated_notes", reason="requires the B2 evaluation fixture")
    notes = notes_module.SimulatedNotes(tmp_path / "notes.db")
    environment_id = notes.reset({"wishlist": "pending"})
    notes.set_drop_response_once()
    run_id = uuid4().hex
    call = {"id": "note-update", "function": {"name": "call_api", "arguments": json.dumps({
        "app": "simple_note", "api": "update_note", "params": {"note_id": "wishlist", "content": "done"},
    })}}
    model = Mock(return_value=({"role": "assistant", "tool_calls": [call]}, {}))

    def dispatch(*, run_id, operation_id, call, previous_wait):
        assert previous_wait == ""
        function = call["function"]
        notes.tool(function["name"], function["arguments"], run_id=run_id, operation_id=operation_id)
        pytest.fail("The simulated response loss did not trigger")

    def save_snapshot(endpoint, *, state_id):
        assert endpoint == "/save_state"
        with closing(sqlite3.connect(notes.path)) as source, \
                closing(sqlite3.connect(tmp_path / f"{state_id}.db")) as snapshot:
            source.backup(snapshot)
        return state_id

    world = Mock(task_id="offline-wishlist", docs={"simple_note": {}})
    world.post.side_effect = save_snapshot
    result = execute_claimed_run(run_id=run_id, db=tmp_path / "runs.db", world=world, task={},
                                 experiment=run_id, limits=Limits(2, 3, 60), model_call=model,
                                 dispatch=dispatch, is_cancelled=lambda _: False)
    assert result["status"] == "paused" and result["stop_reason"] == "needs_review"
    assert result["stats"]["model_calls"] == model.call_count == 1
    assert result["stats"]["tool_calls"] == result["stats"]["tool_timeouts"] == 1
    assert result["checkpoint_id"]
    for path in (notes.path, tmp_path / (result["world_state_id"] + ".db")):
        reopened = notes_module.SimulatedNotes(path)
        assert reopened.environment_id == environment_id and reopened.write_count == 1
        assert reopened.show_note("wishlist")["content"] == "done"
        entry, = reopened.write_log()
        assert entry["run_id"] == run_id and entry["operation_id"] == result["operation_id"]
        assert entry["fault_point"] == notes_module.FAULT_POINT and entry["response_dropped"] == 1
