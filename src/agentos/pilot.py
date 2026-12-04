"""Shared tool catalog and request limits for the two M4 training tasks."""

MAX_STEPS = 18
MAX_TOOLS = 32
MAX_OUTPUT_TOKENS = 2048

NOTE_TASK = "cf6abd2_1"
TASK_APPS = {NOTE_TASK: "simple_note", "82e2fac_1": "spotify"}
SPOTIFY_READS = ("show_playlist_library", "search_playlists", "show_playlist", "show_playlist_privates",
                 "search_songs", "show_song", "show_song_privates")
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
