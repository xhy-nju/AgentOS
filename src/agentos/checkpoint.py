"""B1: checkpointed model/tool steps and a paired AppWorld snapshot."""

import json
from typing import TypedDict
from uuid import uuid4

import httpx
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, RetryPolicy, interrupt

from .baseline import initial_messages, request_tools, tool_observation


# Reviewed reads for the M2 note scenario. Other applications opt in explicitly.
RETRYABLE_READS = {"simple_note.search_notes", "simple_note.show_note"}


class State(TypedDict, total=False):
    messages: list[dict]
    pending: list[dict]
    stats: dict
    stop_reason: str
    world_state_id: str
    pause_pending: bool


def api_info(world, call):
    function = call["function"]
    if function["name"] != "call_api":
        return "", False
    try:
        args = json.loads(function["arguments"])
        app, api = args["app"], args["api"]
        spec = world.docs[app][api]
        name = f"{app}.{api}"
        return name, name in RETRYABLE_READS and spec.get("method", "").upper() == "GET"
    except (ValueError, KeyError, TypeError):
        return "", False


def transient(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in {502, 503, 504}
    return isinstance(exc, (httpx.TimeoutException, httpx.NetworkError))


def drive_graph(world, task, model_call, args, stats, run_id, previous):
    def route(state):
        if state.get("stop_reason"):
            return END
        if state.get("pause_pending"):
            return "pause"
        if state["stats"]["tool_calls"] >= args.max_tools:
            return END
        if state["pending"]:
            _, read_only = api_info(world, state["pending"][0])
            return "read" if read_only else "tool"
        if state["stats"]["model_calls"] >= args.max_steps:
            return END
        return "model"

    def model(state):
        response = request_tools(state["messages"], model_call, stats)
        pending = response.get("tool_calls") or []
        return {
            "messages": state["messages"] + [response],
            "pending": pending,
            "stats": stats.copy(),
            "stop_reason": "" if pending else "model_stopped",
        }

    def tool(state, runtime: Runtime):
        call = state["pending"][0]
        name, _ = api_info(world, call)
        if runtime.execution_info.node_attempt > 1:
            stats["read_retries"] += 1
        stats["tool_calls"] += 1
        observation, ok = tool_observation(world, call)
        update = {
            "messages": state["messages"] + [observation],
            "pending": state["pending"][1:],
            "stats": stats.copy(),
        }
        if call["function"]["name"] == "call_api" and world.post("/task_completed"):
            update["stop_reason"] = "task_completed"
        elif ok and name and name == args.pause_after_api and not state.get("world_state_id"):
            state_id = uuid4().hex
            if world.post("/save_state", state_id=state_id) != state_id:
                raise ValueError("AppWorld 未确认快照保存。")
            update.update(world_state_id=state_id, pause_pending=True)
        return update

    def pause(state):
        # This node re-enters on resume. All external writes and save_state
        # happened in the preceding, durably completed tool node.
        interrupt(state["world_state_id"])
        return {"pause_pending": False}

    builder = StateGraph(State)
    builder.add_node("model", model)
    builder.add_node("tool", tool)
    read_retry = RetryPolicy(
        max_attempts=2, initial_interval=0.2, jitter=False,
        retry_on=lambda exc: transient(exc) and stats["tool_calls"] < args.max_tools,
    )
    builder.add_node("read", tool, retry_policy=read_retry)
    builder.add_node("pause", pause)
    for source in (START, "model", "read", "tool", "pause"):
        builder.add_conditional_edges(source, route)

    config = {"configurable": {"thread_id": run_id}, "recursion_limit": args.max_steps + args.max_tools + 8}
    path = args.db.with_name(args.db.name + ".checkpoints.sqlite3")
    with SqliteSaver.from_conn_string(str(path)) as saver:
        graph = builder.compile(checkpointer=saver)
        if previous:
            saved = graph.get_state(config)
            checkpoint = previous["checkpoint"]
            if (
                saved.next != ("pause",)
                or saved.config["configurable"].get("checkpoint_id") != checkpoint["graph_id"]
                or saved.values.get("world_state_id") != checkpoint["world_state_id"]
                or saved.values.get("stats") != stats
            ):
                raise ValueError("图检查点与暂停记录不匹配。")
            inputs = Command(resume=True)
        else:
            inputs = {"messages": initial_messages(world, task), "pending": [], "stats": stats.copy()}
        try:
            state = graph.invoke(inputs, config, durability="sync")
            if state.get("__interrupt__"):
                saved = graph.get_state(config)
                checkpoint = {
                    "graph_id": saved.config["configurable"]["checkpoint_id"],
                    "world_state_id": state["world_state_id"],
                    "after_api": args.pause_after_api,
                    "pending_tools": len(state["pending"]),
                    "stats": stats.copy(),
                }
                return {"stop_reason": "paused", "checkpoint": checkpoint}
            budget = "tool_budget" if state["pending"] or stats["model_calls"] < args.max_steps else "step_budget"
            return {"stop_reason": state.get("stop_reason") or budget}
        except Exception as exc:
            # After invocation started, a tool may already have taken effect.
            # Keep usage and finish the run instead of reopening the old pause.
            result = {"stop_reason": "error", "error": type(exc).__name__}
            if isinstance(exc, httpx.HTTPStatusError):
                result["http_status"] = exc.response.status_code
            return result
