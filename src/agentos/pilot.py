"""Shared tool catalog and request limits for the two M4 training tasks."""

MAX_STEPS = 18
MAX_TOOLS = 32
MAX_OUTPUT_TOKENS = 2048

NOTE_TASK = "cf6abd2_1"
SPOTIFY_TASK = "82e2fac_1"
NOTE_ID = 318  # Host-selected authorization for the training note.

TASK_APPS = {NOTE_TASK: "simple_note", SPOTIFY_TASK: "spotify"}
SPOTIFY_READS = ("search_songs", "show_playlist_library", "show_playlist", "show_song")
APP_APIS = {
    "simple_note": ("login", "search_notes", "show_note", "update_note"),
    "spotify": ("login", *SPOTIFY_READS),
}


def pilot_app(task_id):
    if task_id not in TASK_APPS:
        raise ValueError(f"任务 {task_id} 尚无试跑工具目录")
    return TASK_APPS[task_id]


def pilot_apis(task_id):
    app = pilot_app(task_id)
    return {"supervisor": ("show_account_passwords", "complete_task"), app: APP_APIS[app]}


def pilot_tool_grants(*, write_approval="manual"):
    if write_approval not in ("manual", "preauthorized"):
        raise ValueError("write_approval 必须为 manual 或 preauthorized")
    return {
        NOTE_TASK: {"profile": "note", "note_id": NOTE_ID, "write_approval": write_approval},
        SPOTIFY_TASK: {"profile": "spotify-owned-playlists"},
    }
