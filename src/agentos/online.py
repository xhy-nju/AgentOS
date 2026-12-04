"""Queue adapter for model-driven AppWorld training runs."""

from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from .appworld_runtime import execute_appworld_claim
from .baseline import decide, model_client, model_settings, select_task, tool_observation
from .note_workflow import NOTE_ID, NOTE_TASK, scoped_app_dispatch
from .runtime import Limits, ToolReply


# Host-side authorizations for the two pilot tasks. The model sees only the
# official instruction and scoped API catalog, never a replay or a target answer.
PROFILES = {NOTE_TASK: "simple_note", "82e2fac_1": "spotify"}
SPOTIFY_READS = ("show_playlist_library", "search_playlists", "show_playlist", "show_playlist_privates",
                 "search_songs", "show_song", "show_song_privates")


def current_model(*, needs_key):
    model, base, key = model_settings()
    if not model or not base or (needs_key and not key):
        raise ValueError("在线执行需要配置 LLM_MODEL_ID、LLM_BASE_URL，worker 还需要 LLM_API_KEY")
    url = urlsplit(base)
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment):
        raise ValueError("模型服务地址必须为不含凭据和查询参数的 HTTP(S) 地址")
    return model, base.rstrip("/"), key


@dataclass(frozen=True)
class OnlineConfig:
    model: str
    base_url: str
    split: str
    profile: str
    max_steps: int
    max_tools: int
    max_seconds: float

    @classmethod
    def for_task(cls, task_id, root, split, max_steps, max_tools, max_seconds):
        select_task(Path(root), split, task_id)
        if task_id not in PROFILES:
            raise ValueError("此任务尚无 B2 在线工具授权配置")
        Limits(max_steps, max_tools, max_seconds)
        model, base, _ = current_model(needs_key=False)
        return cls(model, base, split, PROFILES[task_id], max_steps, max_tools, max_seconds)


def execute_online(claim, is_cancelled, *, db, client, model, base):
    config = OnlineConfig(**claim.online_config)
    if (config.model, config.base_url, config.profile) != (model, base, PROFILES.get(claim.task_id)):
        raise ValueError("模型或授权配置与提交时不一致")
    note = config.profile == "simple_note"
    apis = {"supervisor": ("show_account_passwords", "complete_task"),
            config.profile: ("login", "search_notes", "show_note", "update_note") if note else ("login", *SPOTIFY_READS)}
    gateway = scoped_app_dispatch(db, owner_run_id=claim.run_id, task_id=claim.task_id, app_name=config.profile,
                                  note_id=NOTE_ID if note else None, read_apis=() if note else SPOTIFY_READS)

    def dispatch(*, world, call, **state):
        function = call["function"]
        if function["name"] in ("list_apis", "describe_api"):
            observation, ok = tool_observation(world, call)
            return ToolReply("ok" if ok else "failed", observation["content"], attempted=True)
        reply = gateway(world=world, call=call, **state)
        if reply.kind == "ok" and len(reply.content) > 12000:
            return ToolReply("ok", reply.content[:12000] + " [truncated; request a smaller page]", reply.attempted)
        return reply

    result = execute_appworld_claim(
        run_id=claim.run_id, task_id=claim.task_id, db=db, root=Path(claim.root), world_url=claim.world_url,
        limits=Limits(config.max_steps, config.max_tools, config.max_seconds), model_call=partial(decide, client, model),
        dispatch=dispatch, is_cancelled=is_cancelled, checkpoint_id=claim.checkpoint_id, allowed_apis=apis,
    )
    result.update(model=model, split=config.split, profile=config.profile)
    return result


@contextmanager
def online_worker(db):
    model, base, key = current_model(needs_key=True)
    # Use only this process's configured host for its key, including on resume.
    with model_client(base, key) as client:
        yield partial(execute_online, db=db, client=client, model=model, base=base), (model, base)
