"""Run a B2 worker claim against the course's local AppWorld service."""

from contextlib import closing
from functools import partial
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

import httpx

from .baseline import AppWorldSession
from .runtime import Limits, execute_claimed_run


def execute_appworld_claim(*, run_id: str, task_id: str, db: Path, root: Path, world_url: str,
                           limits: Limits, model_call, dispatch, is_cancelled,
                           checkpoint_id: str | None = None, reserve_tokens=None, allowed_apis=None) -> dict:
    """Worker entry. The gateway receives the active world as an extra keyword."""
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ValueError("AppWorld run ID must be a UUID in hex format")
    # AppWorld initialize erases an existing experiment of the same name.
    # A fresh segment even on a duplicate or stale claim keeps earlier evidence intact.
    experiment = f"agentos-{run_id}-segment-{uuid4().hex}"
    with closing(sqlite3.connect(Path(root) / "world-lock.sqlite3", timeout=0)) as lock, \
            httpx.Client(base_url=world_url, trust_env=False, timeout=120) as client:
        lock.execute("BEGIN EXCLUSIVE")
        world = AppWorldSession(client, task_id)
        task = world.post("/initialize", experiment_name=experiment)
        result = None
        try:
            world.supervisor_email = (task.get("supervisor") or {}).get("email")
            docs = client.get("/api_docs")
            docs.raise_for_status()
            world.docs = docs.json()
            world.docs.pop("admin", None)
            if allowed_apis is not None:
                world.docs = {app: {api: spec for api, spec in world.docs[app].items() if api in apis}
                              for app, apis in allowed_apis.items() if app in world.docs}
            result = execute_claimed_run(
                run_id=run_id, db=db, world=world, task=task, experiment=experiment, limits=limits,
                model_call=model_call, dispatch=partial(dispatch, world=world), is_cancelled=is_cancelled,
                checkpoint_id=checkpoint_id, reserve_tokens=reserve_tokens,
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
