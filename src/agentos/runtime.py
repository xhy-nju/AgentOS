"""B2 execution of a single, exclusively claimed run in an initialized world."""

from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import math
from pathlib import Path
import sqlite3
import time
from typing import Literal, TypedDict
from uuid import uuid4

import httpx
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .baseline import initial_messages, request_tools


@dataclass(frozen=True)
class Limits:
    max_steps: int
    max_tools: int
    max_seconds: float
    max_tokens: int | None = None

    def __post_init__(self):
        counts = [self.max_steps, self.max_tools]
        if self.max_tokens is not None:
            counts.append(self.max_tokens)
        if any(type(value) is not int or value < 0 for value in counts):
            raise ValueError("Call and token limits must be nonnegative integers")
        if not math.isfinite(self.max_seconds) or self.max_seconds < 0:
            raise ValueError("Time limit must be finite and nonnegative")


@dataclass(frozen=True)
class ToolReply:
    kind: Literal["ok", "failed", "denied", "needs_approval", "needs_review", "invalid_read_params"]
    content: str
    attempted: bool  # True when the gateway dispatched a tool request.
    timed_out: bool = False


class State(TypedDict, total=False):
    task_id: str
    limits: dict
    messages: list[dict]
    pending: list[dict]
    index: int
    stats: dict
    elapsed_seconds: float
    reason: str
    detail: str
    waiting: str
    previous_wait: str
    world_state_id: str
    source_experiment: str


def checkpoint_path(db: Path, run_id: str) -> Path:
    # Run IDs belong to the scheduler. A digest is a portable, case-sensitive key.
    filename = sha256(run_id.encode("utf-8")).hexdigest() + ".sqlite3"
    return db.with_name(db.name + ".b2-checkpoints") / filename


@contextmanager
def model_slot(path, boundary):
    # One SQLite writer across local worker processes. Closing the connection
    # releases the slot, including when the OS terminates its owner.
    with closing(sqlite3.connect(path, timeout=0.05)) as lock:
        while not (reason := boundary()):
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
            else:
                reason = boundary()
                break
        yield reason


def execute_claimed_run(
    *, run_id: str, db: Path, world, task: dict, experiment: str, limits: Limits,
    model_call: Callable, dispatch: Callable[..., ToolReply], is_cancelled: Callable[[str], bool],
    checkpoint_id: str | None = None, reserve_tokens: Callable[[list], int] | None = None,
    clock: Callable[[], float] = time.monotonic, notebook=None,
) -> dict:
    """Use the same run ID, DB and total limits for every segment of a run.

    The worker owns the claim and world lifecycle. dispatch receives run_id,
    operation_id, call and the prior waiting reason (empty on first dispatch).
    reserve_tokens, when enabled, bounds the full input plus maximum output.
    """
    if limits.max_tokens is not None and reserve_tokens is None:
        raise ValueError("A token cap requires an upper bound for each model request")
    db = Path(db)
    path = checkpoint_path(db, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    started = clock()
    prior_elapsed = 0.0
    restore_stop = ""

    def elapsed():
        return prior_elapsed + clock() - started

    def boundary():
        if restore_stop:
            return restore_stop
        if is_cancelled(run_id):
            return "cancelled"
        return "time_budget" if elapsed() >= limits.max_seconds else ""

    def route(state):
        if state.get("reason"):
            return END
        if state.get("waiting"):
            return "pause"
        return "tool" if state["pending"] else "model"

    def model(state):
        stats = state["stats"].copy()
        reason = boundary()
        if not reason and stats["model_calls"] >= limits.max_steps:
            reason = "step_budget"
        if not reason and stats["tool_calls"] >= limits.max_tools:
            reason = "tool_budget"
        if reason:
            return {"reason": reason}
        reserved = 0
        if limits.max_tokens is not None:
            reserved = reserve_tokens(state["messages"])
            if type(reserved) is not int or reserved <= 0:
                raise ValueError("Invalid model request token bound")
            used = stats["prompt_tokens"] + stats["completion_tokens"] + stats["unsettled_tokens"]
            if reserved > limits.max_tokens - used:
                return {"reason": "token_budget"}
        with model_slot(db.with_name(db.name + ".model-slot.sqlite3"), boundary) as reason:
            if reason:
                return {"reason": reason}
            before = stats.copy()
            model_error = ""
            try:
                response = request_tools(state["messages"], model_call, stats)
            except Exception as exc:
                model_error = type(exc).__name__
        reported = (stats["prompt_tokens"] - before["prompt_tokens"]
                    + stats["completion_tokens"] - before["completion_tokens"])
        if stats["usage_reported_calls"] == before["usage_reported_calls"]:
            stats["unsettled_tokens"] += max(0, reserved - reported)
        if model_error:
            return {"reason": "model_error", "detail": model_error, "stats": stats}
        reason = boundary()
        if limits.max_tokens is not None and reported > reserved:
            reason = "invalid_token_bound"
        pending = response.get("tool_calls") or []
        if not isinstance(pending, list) or any(
            not isinstance(call, dict) or not isinstance(call.get("id"), str)
            or not isinstance(call.get("function"), dict)
            or not isinstance(call["function"].get("name"), str)
            or not isinstance(call["function"].get("arguments"), str) for call in pending
        ):
            return {"reason": "model_error", "detail": "Malformed tool call", "stats": stats}
        return {"messages": state["messages"] + [response], "pending": pending, "index": 0,
                "stats": stats, "reason": reason or ("" if pending else "model_stopped")}

    def operation_id(state):
        return f"{run_id}/{state['stats']['model_calls']}/{state['index']}"

    def tool(state):
        stats = state["stats"].copy()
        reason = boundary()
        if reason or stats["tool_calls"] >= limits.max_tools:
            return {"reason": reason or "tool_budget"}
        call = state["pending"][0]
        cell_reason = ""
        try:
            args = dict(run_id=run_id, operation_id=operation_id(state), call=call,
                        previous_wait=state.get("previous_wait", ""))
            if notebook is not None and call["function"]["name"] == "run_python":
                cell = notebook.run(**args, remaining=limits.max_tools - stats["tool_calls"], boundary=boundary)
                reply, cell_reason = cell.reply, cell.reason
                stats["tool_calls"] += cell.units
            else:
                reply = dispatch(**args)
                stats["tool_calls"] += int(reply.attempted)
        except (httpx.TimeoutException, TimeoutError) as exc:
            # The request may have taken effect. Only the gateway can reconcile it.
            reply = ToolReply("needs_review", type(exc).__name__, attempted=True, timed_out=True)
            stats["tool_calls"] += 1
        except Exception as exc:
            stats["tool_calls"] += 1
            return {"reason": "tool_error", "stats": stats, "detail": type(exc).__name__}
        stats["tool_timeouts"] += int(reply.timed_out)
        if reply.kind in ("needs_approval", "needs_review"):
            snapshot = uuid4().hex
            try:
                if world.post("/save_state", state_id=snapshot) != snapshot:
                    raise ValueError("Snapshot was not acknowledged")
            except Exception as exc:
                return {"reason": "snapshot_error", "stats": stats, "detail": type(exc).__name__}
            return {"waiting": reply.kind, "world_state_id": snapshot, "source_experiment": experiment,
                    "elapsed_seconds": elapsed(), "stats": stats, "detail": reply.content,
                    "reason": boundary()}
        if reply.kind == "invalid_read_params":
            stats["read_input_errors"] = stats.get("read_input_errors", 0) + 1
            # A later action in this batch may depend on the read. Reply to every
            # model call ID without dispatching siblings, then allow one new decision.
            observations = [{"role": "tool", "tool_call_id": pending["id"],
                             "content": reply.content if i == 0 else "Not executed: preceding read was invalid."}
                            for i, pending in enumerate(state["pending"])]
            reason = boundary() or ("tool_error" if stats["read_input_errors"] > 1 else "")
            return {"messages": state["messages"] + observations, "pending": [], "index": 0,
                    "previous_wait": "", "stats": stats, "reason": reason, "detail": reply.content}
        if reply.kind not in ("ok", "denied", "failed"):
            return {"reason": "tool_error", "stats": stats, "detail": "Unknown gateway decision"}
        observation = {"role": "tool", "tool_call_id": call["id"], "content": reply.content}
        reason = boundary() or cell_reason or {"denied": "denied", "failed": "tool_error"}.get(reply.kind, "")
        if not reason and call["function"]["name"] == "call_api":
            try:
                if world.post("/task_completed"):
                    reason = "task_completed"
            except Exception as exc:
                return {"messages": state["messages"] + [observation], "stats": stats,
                        "reason": "world_error", "detail": type(exc).__name__}
        return {"messages": state["messages"] + [observation], "pending": state["pending"][1:],
                "index": state["index"] + 1, "stats": stats,
                "detail": reply.content if reply.kind in ("denied", "failed") else "", "previous_wait": "",
                "reason": reason or boundary()}

    def pause(state):
        interrupt(state["waiting"])
        return {"previous_wait": state["waiting"], "waiting": "", "detail": ""}

    builder = StateGraph(State)
    for name, node in (("model", model), ("tool", tool), ("pause", pause)):
        builder.add_node(name, node)
    for source in (START, "model", "tool"):
        builder.add_conditional_edges(source, route)
    builder.add_edge("pause", "tool")
    config = {"configurable": {"thread_id": run_id}, "recursion_limit": limits.max_steps + limits.max_tools + 8}
    with SqliteSaver.from_conn_string(str(path)) as saver:
        graph = builder.compile(checkpointer=saver)
        saved = graph.get_state(config)
        if checkpoint_id is None:
            if saved.values:
                raise ValueError("Run ID already used")
            stats = dict(model_calls=0, tool_calls=0, prompt_tokens=0, completion_tokens=0,
                         usage_reported_calls=0, unsettled_tokens=0, tool_timeouts=0)
            messages = initial_messages(world, task)
            if notebook is not None:
                from .program import PROGRAM_INSTRUCTIONS
                messages[0]["content"] = PROGRAM_INSTRUCTIONS + "\nAuthorized API index by app:\n" + notebook.index
            inputs = {"task_id": world.task_id, "limits": asdict(limits), "stats": stats,
                      "messages": messages, "pending": []}
        else:
            if (saved.next != ("pause",) or saved.config["configurable"]["checkpoint_id"] != checkpoint_id
                    or saved.values["limits"] != asdict(limits) or saved.values["task_id"] != world.task_id):
                raise ValueError("Run, task, limits or pause checkpoint mismatch")
            prior_elapsed = saved.values["elapsed_seconds"]
            # Always restore into a fresh segment; restore failure leaves the interrupt intact.
            state_id = saved.values["world_state_id"]
            restore_stop = boundary()
            if not restore_stop:
                loaded = world.post("/agentos/load_snapshot", run_id=run_id, state_id=state_id,
                                    source_experiment=saved.values["source_experiment"])
                if loaded != state_id:
                    raise ValueError("World snapshot mismatch")
            inputs = Command(resume=True)
        state = graph.invoke(inputs, config, durability="sync")
        reason = state.get("reason") or state.get("waiting")
        status = {"needs_approval": "paused", "needs_review": "paused", "cancelled": "cancelled",
                  "task_completed": "completed"}.get(reason, "stopped")
        if reason in {"model_error", "tool_error", "world_error", "snapshot_error", "invalid_token_bound"}:
            status = "failed"
        stats = state["stats"]
        seconds = state["elapsed_seconds"] if status == "paused" else elapsed()
        remaining = {"model_calls": limits.max_steps - stats["model_calls"],
                     "tool_calls": limits.max_tools - stats["tool_calls"],
                     "seconds": max(0, limits.max_seconds - seconds), "tokens": None}
        if limits.max_tokens is not None:
            charged = stats["prompt_tokens"] + stats["completion_tokens"] + stats["unsettled_tokens"]
            remaining["tokens"] = max(0, limits.max_tokens - charged)
        result = {"run_id": run_id, "task_id": world.task_id, "mode": "b2", "status": status,
                  "stop_reason": reason, "stats": stats, "elapsed_seconds": seconds, "remaining": remaining}
        if state.get("detail"):
            result["detail"] = state["detail"]
        if checkpoint_id:
            result["restored"] = not bool(restore_stop)
        if status == "paused":
            result.update(checkpoint_id=graph.get_state(config).config["configurable"]["checkpoint_id"],
                          world_state_id=state["world_state_id"], operation_id=operation_id(state))
        return result
