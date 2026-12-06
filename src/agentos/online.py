"""Queue adapter for model-driven AppWorld training runs."""

from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from .appworld_runtime import execute_appworld_claim
from .baseline import decide, model_client, model_settings, select_task
from .pilot import MAX_OUTPUT_TOKENS, pilot_app, pilot_tool_grants
from .runtime import Limits, ToolReply
from .task_tools import build_task_tools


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
    write_approval: str = "manual"

    @classmethod
    def for_task(cls, task_id, root, split, max_steps, max_tools, max_seconds, write_approval="manual"):
        select_task(Path(root), split, task_id)
        app = pilot_app(task_id)
        if write_approval not in ("manual", "preauthorized"):
            raise ValueError("write_approval 必须为 manual 或 preauthorized")
        if app != "simple_note" and write_approval != "manual":
            raise ValueError("仅笔记任务支持 --write-approval")
        Limits(max_steps, max_tools, max_seconds)
        model, base, _ = current_model(needs_key=False)
        return cls(model, base, split, app, max_steps, max_tools, max_seconds, write_approval)


def execute_online(claim, is_cancelled, *, db, client, model, base):
    config = OnlineConfig(**claim.online_config)
    if (config.model, config.base_url, config.profile) != (model, base, pilot_app(claim.task_id)):
        raise ValueError("模型或授权配置与提交时不一致")
    if config.profile != "simple_note" and config.write_approval != "manual":
        raise ValueError("仅笔记任务支持 --write-approval")
    grants = pilot_tool_grants(write_approval=config.write_approval)
    gateway, allowed_apis = build_task_tools(db, run_id=claim.run_id, task_id=claim.task_id, tool_grants=grants)

    def dispatch(*, world, call, **state):
        reply = gateway(world=world, call=call, **state)
        if reply.kind == "ok" and len(reply.content) > 12000:
            return ToolReply("ok", reply.content[:12000] + " [truncated; request a smaller page]", reply.attempted)
        return reply

    result = execute_appworld_claim(
        run_id=claim.run_id, task_id=claim.task_id, db=db, root=Path(claim.root), world_url=claim.world_url,
        limits=Limits(config.max_steps, config.max_tools, config.max_seconds), model_call=partial(decide, client, model),
        dispatch=dispatch, is_cancelled=is_cancelled, checkpoint_id=claim.checkpoint_id,
        allowed_apis=allowed_apis,
    )
    result.update(model=model, split=config.split, profile=config.profile, max_output_tokens=MAX_OUTPUT_TOKENS)
    return result


@contextmanager
def online_worker(db):
    model, base, key = current_model(needs_key=True)
    # Use only this process's configured host for its key, including on resume.
    with model_client(base, key) as client:
        yield partial(execute_online, db=db, client=client, model=model, base=base), (model, base)
