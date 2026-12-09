"""Run a B2 worker claim against the course's local AppWorld service."""

from contextlib import closing, ExitStack
from functools import partial
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

import httpx

from .baseline import AppWorldSession
from .runtime import Limits, execute_claimed_run


def execute_appworld_claim(*, run_id: str, task_id: str, db: Path, root: Path, world_url: str,
                           limits: Limits, model_call, is_cancelled, dispatch=None, tool_grants=None,
                           checkpoint_id: str | None = None, reserve_tokens=None, allowed_apis=None,
                           credential_apps=None, program=False) -> dict:
    """Use a task-indexed grant for model-driven runs, or an explicit test/replay gateway."""
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ValueError("AppWorld run ID must be a UUID in hex format")
    if (dispatch is None) == (tool_grants is None):
        raise ValueError("Supply exactly one of dispatch and tool_grants")
    if tool_grants is not None:
        if allowed_apis is not None:
            raise ValueError("Do not combine tool_grants with explicit allowed_apis")
        from .task_tools import build_task_tools
        if program and tool_grants.get(task_id, {}).get("profile") not in {"local-benchmark", "suite-benchmark"}:
            raise ValueError("Notebook execution requires a scoped local benchmark grant")
        dispatch, allowed_apis = build_task_tools(db, run_id=run_id, task_id=task_id, tool_grants=tool_grants,
                                                  full_result=program)
    if program and allowed_apis is None:
        raise ValueError("Notebook execution requires an explicit tool catalog")
    # AppWorld initialize erases an existing experiment of the same name.
    # A fresh segment even on a duplicate or stale claim keeps earlier evidence intact.
    experiment = f"agentos-{run_id}-segment-{uuid4().hex}"
    with closing(sqlite3.connect(Path(root) / "world-lock.sqlite3", timeout=0)) as lock, \
            httpx.Client(base_url=world_url, trust_env=False, timeout=120) as client:
        lock.execute("BEGIN EXCLUSIVE")
        world = AppWorldSession(client, task_id)
        world.credential_apps = credential_apps
        task = world.post("/initialize", experiment_name=experiment)
        result = None
        try:
            world.supervisor_email = (task.get("supervisor") or {}).get("email")
            world.load_api_docs(allowed_apis)
            with ExitStack() as stack:
                notebook = None
                if program:
                    from pydantic_monty import Monty
                    from .program import Notebook
                    pool = stack.enter_context(Monty(max_processes=1))
                    session = stack.enter_context(pool.checkout(limits={
                        "max_memory": 32_000_000, "max_feed_duration_secs": 2, "max_suspensions": 500}))
                    notebook = Notebook(session, world, task, dispatch)
                result = execute_claimed_run(
                    run_id=run_id, db=db, world=world, task=task, experiment=experiment, limits=limits,
                    model_call=model_call, dispatch=partial(dispatch, world=world), is_cancelled=is_cancelled,
                    checkpoint_id=checkpoint_id, reserve_tokens=reserve_tokens, notebook=notebook,
                )
            result.update(experiment=experiment, score=None)
            if result["status"] != "paused" and result.get("restored", True):
                try:
                    score = world.post("/evaluate", suppress_errors=True)
                    result["score"] = {"success": score["success"], "passed": len(score["passes"]),
                                       "total": score["num_tests"]}
                except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                    result["evaluation_error"] = type(exc).__name__
        finally:
            try:
                world.post("/close")
            except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                if result is not None:
                    result["cleanup_error"] = type(exc).__name__
        return result
