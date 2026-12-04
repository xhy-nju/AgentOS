"""Build a B2 worker's tools from the host's task-indexed authorization."""

from contextlib import closing

from .note_workflow import NOTE_APIS, appworld_note_dispatch
from .spotify_workflow import SPOTIFY_APIS, appworld_spotify_dispatch
from .tool_gate import connect, encode


def build_task_tools(db, *, run_id, task_id, tool_grants):
    """Return (dispatch, allowed APIs), pinning the trusted grant across restores."""
    grant = tool_grants.get(task_id)
    if not isinstance(grant, dict):
        raise ValueError(f"Missing tool grant for task {task_id}")
    profile = grant.get("profile")
    if profile == "note" and grant.keys() == {"profile", "note_id", "write_approval"}:
        if type(grant["note_id"]) not in (str, int) or grant["write_approval"] not in ("manual", "preauthorized"):
            raise ValueError("Invalid note resource or write approval mode")
        dispatch = appworld_note_dispatch(db, owner_run_id=run_id, task_id=task_id, note_id=grant["note_id"],
                                          preauthorize_write=grant["write_approval"] == "preauthorized")
        apis = NOTE_APIS
    elif profile == "spotify-owned-playlists" and grant.keys() == {"profile"}:
        dispatch = appworld_spotify_dispatch(db, owner_run_id=run_id, task_id=task_id)
        apis = SPOTIFY_APIS
    else:
        raise ValueError("Invalid task tool grant")

    binding = encode([task_id, grant])
    with closing(connect(db)) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS task_tool_grants (
            run_id TEXT PRIMARY KEY, binding TEXT NOT NULL)""")
        conn.execute("INSERT OR IGNORE INTO task_tool_grants VALUES (?, ?)", (run_id, binding))
        saved = conn.execute("SELECT binding FROM task_tool_grants WHERE run_id=?", (run_id,)).fetchone()
        if saved["binding"] != binding:
            raise ValueError("Tool grant changed for an existing run")
    return dispatch, apis
