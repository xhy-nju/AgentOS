"""Shared tool catalog, doc policies, and request limits for the two M4 training tasks."""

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

NOTE_DISCOVERY_PARAMETERS = {
    ("simple_note", "login"): ("username", "password"),
    ("simple_note", "search_notes"): ("access_token", "query", "page_index", "page_limit"),
    ("simple_note", "show_note"): ("note_id", "access_token"),
    ("simple_note", "update_note"): ("note_id", "access_token", "content"),
    ("supervisor", "show_account_passwords"): (),
    ("supervisor", "complete_task"): ("status",),
}
NOTE_DISCOVERY_NOTES = {
    ("simple_note", "search_notes"): (
        "Query and pagination are optional; page_index must be nonnegative and page_limit 1 to 20. "
        "Inspect returned notes and operate only on the target note for the task."
    ),
    ("simple_note", "update_note"): "Only the note content may be changed.",
    ("supervisor", "complete_task"): "Omitting status defaults to success.",
}
SPOTIFY_DISCOVERY_PARAMETERS = {
    ("spotify", "search_songs"): ("query", "sort_by", "page_index", "page_limit"),
}
SPOTIFY_DISCOVERY_NOTES = {
    ("spotify", "search_songs"): (
        "Query, sort_by, and pagination are optional; page_index must be nonnegative and page_limit 1 to 20. "
        "A page may be empty; verify that candidate songs belong to the owner's playlists."
    ),
}


def pilot_app(task_id):
    if task_id not in TASK_APPS:
        raise ValueError(f"任务 {task_id} 尚无试跑工具目录")
    return TASK_APPS[task_id]


def pilot_apis(task_id):
    app = pilot_app(task_id)
    return {"supervisor": ("show_account_passwords", "complete_task"), app: APP_APIS[app]}


def pilot_doc_policy(task_id):
    app = pilot_app(task_id)
    if app == "simple_note":
        return NOTE_DISCOVERY_PARAMETERS, NOTE_DISCOVERY_NOTES
    return SPOTIFY_DISCOVERY_PARAMETERS, SPOTIFY_DISCOVERY_NOTES


def apply_doc_policy(spec, *, allowed_parameters=None, description_note=None):
    """Return a copy of an API spec filtered to the permitted parameters and note."""
    updated = dict(spec)
    if "parameters" in spec and allowed_parameters is not None:
        updated["parameters"] = [p for p in spec["parameters"] if p["name"] in allowed_parameters]
    if "description" in spec and description_note:
        updated["description"] = spec["description"] + " " + description_note
    return updated


def pilot_tool_grants(*, write_approval="manual"):
    if write_approval not in ("manual", "preauthorized"):
        raise ValueError("write_approval 必须为 manual 或 preauthorized")
    return {
        NOTE_TASK: {"profile": "note", "note_id": NOTE_ID, "write_approval": write_approval},
        SPOTIFY_TASK: {"profile": "spotify-owned-playlists"},
    }
