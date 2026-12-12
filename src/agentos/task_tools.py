"""Build a B2 worker's tools from the host's task-indexed authorization."""

from contextlib import closing
import json

import httpx

from .baseline import ReadParameterError, tool_observation
from .benchmark import benchmark_apis
from .note_workflow import NOTE_APIS, appworld_note_dispatch
from .pilot import SPOTIFY_TASK
from .spotify_workflow import SPOTIFY_APIS, appworld_spotify_dispatch
from .runtime import ToolReply
from .tool_gate import connect, encode


def build_task_tools(db, *, run_id, task_id, tool_grants, compact_reads=False, full_result=False):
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
    elif profile in {"local-benchmark", "suite-benchmark"} and grant.keys() == {"profile", "split", "world_url", "apis"}:
        apis = benchmark_apis(task_id, grant["split"], grant["world_url"], full_suite=profile == "suite-benchmark")
        if task_id == SPOTIFY_TASK or grant["apis"] != apis:
            raise ValueError("本地扩展工具目录与已登记授权不一致")
        owner = run_id
        endpoint = str(httpx.URL(grant["world_url"])).rstrip("/")

        def dispatch(*, world, run_id: str, call, previous_wait, **_):
            if (run_id != owner or world.task_id != task_id
                    or str(world.client.base_url).rstrip("/") != endpoint):
                return ToolReply("denied", "Wrong benchmark environment", attempted=False)
            if previous_wait:
                return ToolReply("needs_review", "Previous outcome requires review", attempted=False)
            try:
                fn = call["function"]
                args = json.loads(fn["arguments"])
                names = apis[args["app"]]
                permitted = fn["name"] == "list_apis" or (
                    fn["name"] in {"describe_api", "call_api"} and args["api"] in names)
            except (KeyError, ValueError, TypeError):
                permitted = False
            if not permitted:
                return ToolReply("denied", "Outside the benchmark catalog", attempted=False)
            try:
                observation, ok = tool_observation(world, call, propagate_read_error=True, compact=compact_reads,
                                                   full_result=full_result)
            except ReadParameterError as exc:
                return ToolReply("invalid_read_params", str(exc), attempted=True)
            return ToolReply("ok" if ok else "failed", observation["content"], attempted=True)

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
