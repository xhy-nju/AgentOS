import json
from pathlib import Path

import pytest

from agentos.task_tools import build_task_tools


GRANTS = json.loads((Path(__file__).parents[1] / "examples/m4_tool_grants.json").read_text())


def test_worker_uses_the_same_task_grant_on_restore(tmp_path):
    db = tmp_path / "runs.db"
    note_task, spotify_task = "cf6abd2_1", "82e2fac_1"
    for _ in range(2):
        _, catalog = build_task_tools(db, run_id="run", task_id=note_task, tool_grants=GRANTS)
        assert set(catalog) == {"supervisor", "simple_note"}
    for key, value in (("note_id", 93), ("write_approval", "manual")):
        changed = {note_task: {**GRANTS[note_task], key: value}}
        with pytest.raises(ValueError, match="changed"):
            build_task_tools(db, run_id="run", task_id=note_task, tool_grants=changed)
    with pytest.raises(ValueError, match="changed"):
        build_task_tools(db, run_id="run", task_id=spotify_task, tool_grants=GRANTS)
    _, catalog = build_task_tools(db, run_id="other", task_id=spotify_task, tool_grants=GRANTS)
    assert set(catalog) == {"supervisor", "spotify"}


@pytest.mark.parametrize("task_id,grants", [
    ("other", GRANTS),
    ("task", {"task": {"profile": "unknown"}}),
    ("task", {"task": {"profile": "note", "note_id": True, "write_approval": "preauthorized"}}),
    ("task", {"task": {"profile": "note", "note_id": 9, "write_approval": "yes"}}),
    ("task", {"task": {"profile": "spotify-owned-playlists", "write_approval": "preauthorized"}}),
])
def test_worker_rejects_invalid_host_grants(tmp_path, task_id, grants):
    with pytest.raises(ValueError):
        build_task_tools(tmp_path / "runs.db", run_id="run", task_id=task_id, tool_grants=grants)
