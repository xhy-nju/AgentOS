"""Shared AppWorld and model adapters for the B0 and B1 runners."""

import json
import os
from pathlib import Path
import re
import sqlite3
from contextlib import closing, nullcontext
from functools import partial
import time
from uuid import uuid4

from dotenv import load_dotenv
import httpx

from .pilot import MAX_OUTPUT_TOKENS, SPOTIFY_TASK, apply_doc_policy, pilot_apis, pilot_doc_policy
from .benchmark import benchmark_apis


def function(name, description, properties):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": list(properties)},
    }}


TEXT = {"type": "string"}
TOOLS = [
    function("list_apis", "List the names of APIs for an app.", {"app": TEXT}),
    function("describe_api", "Read one API's description and parameter definitions.", {"app": TEXT, "api": TEXT}),
    function("call_api", "Execute one documented API. Supply its named parameters as a JSON object.",
             {"app": TEXT, "api": TEXT, "params": {"type": "object", "additionalProperties": True}}),
]


class ReadParameterError(ValueError):
    """A catalogued GET failed local argument validation before any world request."""


class AppWorldSession:
    def __init__(self, client, task_id):
        self.client = client
        self.task_id = task_id
        self.docs = {}
        self.supervisor_email = None
        self.credential_apps = None

    def post(self, endpoint, **fields):
        response = self.client.post(endpoint, json={"task_id": self.task_id, **fields})
        response.raise_for_status()
        return response.json()["output"]

    def load_api_docs(self, allowed_apis=None, *, doc_policy=None):
        response = self.client.get("/api_docs")
        response.raise_for_status()
        docs = response.json()
        docs.pop("admin", None)
        if allowed_apis is not None:
            parameters, notes = doc_policy if doc_policy is not None else (None, None)
            docs = {
                app: {
                    api: apply_doc_policy(
                        docs[app][api],
                        allowed_parameters=parameters.get((app, api)) if parameters else None,
                        description_note=notes.get((app, api)) if notes else None,
                    )
                    for api in names if api in docs[app]
                }
                for app, names in allowed_apis.items() if app in docs
            }
        self.docs = docs

    def tool(self, name, arguments):
        args = json.loads(arguments)
        if not isinstance(args, dict):
            raise ValueError("Tool arguments must be an object.")
        app = args["app"]
        if not isinstance(app, str) or app not in self.docs or not re.fullmatch("[a-z][a-z0-9_]*", app):
            raise ValueError("Unknown app.")
        if name == "list_apis":
            return list(self.docs[app])
        api = args["api"]
        if not isinstance(api, str) or not re.fullmatch("[a-z][a-z0-9_]*", api):
            raise ValueError("Invalid API name.")
        spec = self.docs[app][api]
        if name == "describe_api":
            return {k: spec[k] for k in ("description", "parameters")}
        if name != "call_api":
            raise ValueError("Unknown tool.")
        params = args.get("params")
        allowed = {p["name"] for p in spec["parameters"]}
        required = {p["name"] for p in spec["parameters"] if p["required"]}
        if not isinstance(params, dict) or not required <= params.keys() <= allowed:
            if spec.get("method", "").upper() == "GET":
                raise ReadParameterError(
                    f"{app}.{api} was not executed. Supply params as an object. "
                    f"Required: {sorted(required)}. Allowed: {sorted(allowed)}."
                )
            raise ValueError("Check required and allowed parameter names with describe_api.")
        # Only catalog identifiers and literal JSON values enter the execution shell.
        output = self.post("/execute", code=f"print(apis.{app}.{api}(**{params!r}))")
        if (self.credential_apps is not None and (app, api) == ("supervisor", "show_account_passwords")
                and not appworld_execution_failed(output)):
            from .tool_gate import decode_world_output
            try:
                accounts = decode_world_output(output)
            except (SyntaxError, ValueError):
                raise ValueError("Invalid AppWorld account response") from None
            if not isinstance(accounts, list) or not all(
                isinstance(account, dict) and isinstance(account.get("account_name"), str) for account in accounts
            ):
                raise ValueError("Invalid AppWorld account response")
            return [account for account in accounts if account["account_name"] in self.credential_apps]
        return output


def decide(client, model, messages, *, no_thinking=False, tools=None, low_thinking=False):
    payload = {
        "model": model, "messages": messages, "tools": TOOLS if tools is None else tools,
        "max_tokens": MAX_OUTPUT_TOKENS,
    }
    if no_thinking:
        payload["thinking"] = {"type": "disabled"}
    elif low_thinking:
        payload.update(thinking={"type": "enabled"}, reasoning_effort="low")
    response = client.post("chat/completions", json=payload)
    response.raise_for_status()
    body = response.json()
    return body["choices"][0]["message"], body.get("usage") or {}


def model_settings():
    load_dotenv(Path(".env"), override=False, interpolate=False)
    return os.getenv("LLM_MODEL_ID"), os.getenv("LLM_BASE_URL"), os.getenv("LLM_API_KEY")


def model_client(base, key):
    return httpx.Client(base_url=base.rstrip("/") + "/", timeout=120, headers={"Authorization": f"Bearer {key}"})


def initial_messages(world, task):
    return [
        {"role": "system", "content": (
            "Carry out the user's task in AppWorld. Inspect API documentation as needed. "
            "Apps: " + ", ".join(sorted(world.docs)) + ". Finish using the documented "
            "supervisor API, including an answer for question tasks. Use pagination when needed."
        )},
        {"role": "user", "content": json.dumps(task, ensure_ascii=False)},
    ]


def request_tools(messages, model_call, stats):
    stats["model_calls"] += 1
    message, usage = model_call(messages)
    reported = 0
    for name in ("prompt_tokens", "completion_tokens"):
        value = usage.get(name)
        if type(value) is int and value >= 0:
            stats[name] += value
            reported += 1
    stats["usage_reported_calls"] += int(reported == 2)
    return {k: v for k, v in message.items()
            if k in {"role", "content", "tool_calls", "reasoning_content"} and v is not None}


def appworld_execution_failed(output):
    """AppWorld /execute can return a failure string in a successful HTTP response."""
    return isinstance(output, str) and output.startswith("Execution failed")


def compact_read_table(world, function, observation):
    """Encode a complete rectangular GET result once per column, within the observation limit."""
    if function["name"] != "call_api" or not isinstance(observation, str) or len(observation) > 256_000:
        return None
    if not observation.lstrip().startswith("["):
        return None
    try:
        rows = json.loads(observation)
    except (ValueError, RecursionError):
        return None
    if not isinstance(rows, list) or len(rows) < 3 or not isinstance(rows[0], dict) or not rows[0]:
        return None
    args = json.loads(function["arguments"])
    spec = world.docs[args["app"]][args["api"]]
    schema = spec.get("response_schemas", {}).get("success", "")
    if spec.get("method") != "GET" or not isinstance(schema, str) or not schema.startswith("```json\n- "):
        return None
    columns = list(rows[0])
    if not all(isinstance(row, dict) and row.keys() == rows[0].keys() for row in rows):
        return None
    table = {"columns": columns, "rows": [[row[k] for k in columns] for row in rows]}
    content = json.dumps(table, ensure_ascii=False, separators=(",", ":"))
    return content if len(content) <= min(12_000, len(observation) * 0.8) else None


def tool_observation(world, call, *, propagate_read_error=False, compact=False, full_result=False):
    f = call["function"]
    try:
        observation = world.tool(f["name"], f["arguments"])
        ok = not appworld_execution_failed(observation)
    except (KeyError, ValueError, TypeError) as exc:
        if propagate_read_error and isinstance(exc, ReadParameterError):
            raise
        observation, ok = {"tool_error": str(exc)}, False
    content = compact_read_table(world, f, observation) if compact and ok else None
    if content is None:
        content = json.dumps(observation, ensure_ascii=False, separators=(",", ":") if compact else None)
    if not full_result and len(content) > 12000:
        content = content[:12000] + " [truncated; request a smaller page]"
    return {"role": "tool", "tool_call_id": call["id"], "content": content}, ok


def drive(world, task, model_call, steps, tool_limit, stats):
    messages = initial_messages(world, task)
    for _ in range(steps):
        if stats["tool_calls"] >= tool_limit:
            return "tool_budget"
        message = request_tools(messages, model_call, stats)
        calls = message.get("tool_calls") or []
        if not calls:
            return "model_stopped"
        messages.append(message)
        for call in calls:
            if stats["tool_calls"] >= tool_limit:
                return "tool_budget"
            stats["tool_calls"] += 1
            observation, _ = tool_observation(world, call)
            messages.append(observation)
            if call["function"]["name"] == "call_api" and world.post("/task_completed"):
                return "task_completed"
    return "step_budget"


def select_task(root, split, task_id, *, full_suite=False):
    if split not in ({"dev", "test_normal"} if full_suite else {"train", "dev"}):
        raise ValueError("Unsupported split for this runner")
    ids = (root / "data" / "datasets" / f"{split}.txt").read_text().splitlines()
    ids = [line.strip() for line in ids if line.strip()]
    if not ids:
        raise ValueError(f"Empty task manifest: {split}")
    task_id = task_id or ids[0]
    if task_id not in ids:
        raise ValueError(f"Task ID must belong to {split}.")
    return task_id


def run_baseline(args, run_id, previous=None, *, replay=None):
    task_id = select_task(args.root, args.split, args.task_id)
    is_pilot = getattr(args, "pilot", False)
    allowed_apis = pilot_apis(task_id) if is_pilot else None
    doc_policy = pilot_doc_policy(task_id) if is_pilot else None
    extended = getattr(args, "extended", False)
    if extended:
        allowed_apis = benchmark_apis(task_id, args.split, args.world_url)
        if task_id == SPOTIFY_TASK:
            doc_policy = pilot_doc_policy(task_id)
    if replay is None:
        model, base, key = model_settings()
        if args.max_steps and not all((model, base, key)):
            raise ValueError("请在本地 .env 配置 LLM_BASE_URL、LLM_MODEL_ID、LLM_API_KEY。")
    else:
        model, base, key = "fixed-action-replay", None, None
    if previous and (model != previous["model"] or base != previous["base_url"]):
        raise ValueError("恢复时需要原运行使用的模型和服务地址。")
    stats = dict(model_calls=0, tool_calls=0, prompt_tokens=0, completion_tokens=0, usage_reported_calls=0)
    result = {"task_id": task_id, "split": args.split, "model": model if args.max_steps else None, "score": None,
              "experiment": f"agentos-{run_id}", "max_steps": args.max_steps,
              "max_tools": args.max_tools, "stats": stats}
    if allowed_apis is not None:
        result.update(pilot=is_pilot, mode=args.mode, max_output_tokens=MAX_OUTPUT_TOKENS)
    if extended:
        result["extended"] = True
    if args.mode == "b1":
        stats["read_retries"] = 0
        result.update(mode="b1", root=str(args.root.resolve()), world_url=args.world_url,
                      base_url=base, segments=[result["experiment"]])
    if previous:
        stats.update(previous["stats"])
        result["experiment"] += f"-resume-{uuid4().hex}"
        result["segments"] = previous["segments"] + [result["experiment"]]
        result["resumed_from"] = previous["checkpoint"]
    started = time.monotonic()
    # AppWorld's environment server owns one active world. Serialize clients that
    # share the project root, including different CLI processes.
    with closing(sqlite3.connect(args.root / "world-lock.sqlite3", timeout=0)) as lock, \
            httpx.Client(base_url=args.world_url, trust_env=False, timeout=120) as client:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            raise RuntimeError("AppWorld 环境正被占用或无法锁定。") from exc
        world = AppWorldSession(client, task_id)
        if extended:
            world.credential_apps = set(allowed_apis)
        task = world.post("/initialize", experiment_name=result["experiment"])
        grade_on_exit = previous is None
        try:
            result["stop_reason"] = "step_budget"
            if args.max_steps:
                world.load_api_docs(allowed_apis, doc_policy=doc_policy)
                client_context = nullcontext() if replay is not None else model_client(base, key)
                with client_context as llm:
                    model_call = replay if replay is not None else partial(decide, llm, model)
                    if args.mode == "b1":
                        from .checkpoint import drive_graph
                        if previous:
                            state_id = previous["checkpoint"]["world_state_id"]
                            loaded = world.post("/agentos/load_snapshot", run_id=run_id, state_id=state_id)
                            if loaded != state_id:
                                raise ValueError("AppWorld 快照不匹配。")
                        result.update(drive_graph(world, task, model_call, args, stats, run_id, previous))
                    else:
                        result["stop_reason"] = drive(world, task, model_call, args.max_steps, args.max_tools, stats)
                    grade_on_exit = result["stop_reason"] != "paused"
        except (httpx.HTTPError, KeyError, TypeError, ValueError, IndexError) as exc:
            if previous:
                # The graph runner handles execution errors once it consumes the
                # saved interrupt. A failure here is a preflight/restore failure.
                raise
            result.update(stop_reason="error", error=type(exc).__name__)
            if isinstance(exc, httpx.HTTPStatusError):
                result["http_status"] = exc.response.status_code
        finally:
            try:
                if grade_on_exit:
                    score = world.post("/evaluate", suppress_errors=True)
                    result["score"] = {"success": score["success"], "passed": len(score["passes"]),
                                       "total": score["num_tests"]}
            except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                # Preserve model usage even when the official evaluator is unavailable.
                result["evaluation_error"] = type(exc).__name__
            finally:
                try:
                    world.post("/close")
                except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                    result["cleanup_error"] = type(exc).__name__
    prior_seconds = previous["elapsed_seconds"] if previous else 0
    result["elapsed_seconds"] = round(prior_seconds + time.monotonic() - started, 3)
    return result
