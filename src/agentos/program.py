"""A task-local Python notebook whose only external actions go through the B2 gateway."""

from dataclasses import dataclass
import json
import re

import httpx
from pydantic_monty import FunctionSnapshot, MontyComplete, MontyError, NameLookupSnapshot

from .baseline import function, TEXT
from .runtime import ToolReply
from .tool_gate import decode_world_output


PROGRAM_TOOLS = [function("run_python", "Execute a short Python cell. Variables persist within the task.",
                          {"code": TEXT})]
PROGRAM_INSTRUCTIONS = (
    "Use run_python to take real actions in a persistent Python notebook. The functions docs and api "
    "are already installed: call them directly, do not redefine or import them. "
    "catalog is the preloaded public reference {app: {api_name: signature}}; e.g. print(catalog['supervisor']). "
    "Use list(catalog[app]) or filter the names by keyword before printing selected signatures. task contains the user's instruction, "
    "supervisor and simulated datetime; apps lists the authorized apps. docs(app) lists API names; "
    "docs(app, name) returns its parameters and documented response shape. api(app, name, **params) executes one "
    "documented API and returns Python lists/dicts/scalars. Each docs or api call consumes one tool unit. "
    "Store results and credentials in variables; print small samples, keys or aggregates for inspection. "
    "Use loops, sets, and documented filters. pages(app, name, **params) reads a paginated API until "
    "its final page; each page counts. remaining_tools is the budget at the start of this cell. For many "
    "items, prefer filtered or sorted list queries and intersections over one detail request per ID. "
    "Check login's username description for the correct supervisor identifier; reuse the returned token. "
    "Use the exact names in the API index. Start by inspecting signatures of the few relevant APIs. "
    "Use the supervisor identity from task. Keep credentials in notebook variables and out of printed output. "
    "Print representative rows before indexing keys. For destructive changes, first collect the intended IDs, then write: "
    "editing while paginating can skip rows. Complete using the documented supervisor API, "
    "supplying a concise answer in the requested units for questions; for action requests leave the answer at its default. "
    "Before completing, check every requested condition against your collected data. Never guess IDs or simulate a successful action."
)


@dataclass
class CellResult:
    reply: ToolReply
    units: int
    reason: str = ""


def read_value(content):
    value = json.loads(content)
    if isinstance(value, str):
        try:
            return decode_world_output(value)
        except (ValueError, SyntaxError):
            pass
    return value


def validation_rejection(content):
    """Recognize the AppWorld request validator's rejection before an endpoint runs."""
    error = read_value(content)
    if not isinstance(error, str):
        return False
    marker = re.search(r"(?m)^\s*Exception: Response status code is 422:\s*", error)
    if marker is None:
        return False
    try:
        body = json.loads(error[marker.end():])
    except ValueError:
        return False
    return isinstance(body, dict) and str(body.get("message", "")).startswith("Validation error. Reason:")


class Notebook:
    def __init__(self, session, world, task, dispatch):
        self.session = session
        self.world = world
        self.dispatch = dispatch
        self.read_errors = 0
        self.login_rejections = 0
        self.write_input_errors = 0
        catalog = {}
        for app, specs in world.docs.items():
            catalog[app] = {}
            for name, spec in specs.items():
                params = [p["name"] if p["required"] else p["name"] + "?" for p in spec.get("parameters", [])]
                catalog[app][name] = "(" + ", ".join(params) + ") " + spec.get("description", "")[:120]
                if name == "login":
                    identity = next((p.get("description", "") for p in spec.get("parameters", [])
                                     if p["name"] == "username"), "")
                    catalog[app][name] += " username: " + identity
        self.index = "\n".join(f"{app}: {', '.join(sorted(specs))}" for app, specs in sorted(catalog.items()))
        self.session.feed_run(
            "def docs(app, name=None):\n"
            "    return _docs(app) if name is None else _docs(app, name)\n"
            "def api(app, name, **params):\n"
            "    return _api(app, name, **params)\n"
            "def pages(app, name, **params):\n"
            "    rows = []\n"
            "    page = params.pop('page_index', 0)\n"
            "    limit = params.pop('page_limit', 20)\n"
            "    if type(limit) != int or limit < 1:\n"
            "        raise ValueError('page_limit must be positive')\n"
            "    while True:\n"
            "        batch = _page(app, name, page_index=page, page_limit=limit, **params)\n"
            "        if not isinstance(batch, list):\n"
            "            raise ValueError('pages requires a paginated list API')\n"
            "        rows.extend(batch)\n"
            "        if len(batch) < limit:\n"
            "            return rows\n"
            "        page += 1\n",
            inputs={"task": task, "apps": sorted(world.docs), "catalog": catalog})

    def run(self, *, call, run_id, operation_id, previous_wait, remaining, boundary):
        if previous_wait:
            return CellResult(ToolReply("needs_review", "Previous operation needs reconciliation", False), 0)
        used = 0
        printed = ""

        def capture(_stream, fragment):
            nonlocal printed
            printed += fragment[:max(0, 6000 - len(printed))]

        def observed(message):
            return CellResult(ToolReply("ok", message, True), max(used, 1))

        try:
            code = json.loads(call["function"]["arguments"])["code"]
            if not isinstance(code, str) or len(code) > 32_000:
                return observed("Provide one Python cell as a string.")
            step = self.session.feed_start(code, inputs={"remaining_tools": remaining}, print_callback=capture)
            while not isinstance(step, MontyComplete):
                reason = boundary()
                if reason or used >= remaining:
                    return CellResult(ToolReply("ok", "Cell stopped at the run limit.", False),
                                      max(used, 1), reason or "tool_budget")
                if isinstance(step, NameLookupSnapshot):
                    step = step.resume()
                    continue
                if not isinstance(step, FunctionSnapshot):
                    return CellResult(ToolReply("failed", "Unsupported notebook suspension", False), max(used, 1))
                if step.is_os_function:
                    step = step.resume({"exception": PermissionError("Use task['datetime'] for the simulated clock. "
                                                                     "Only the AppWorld gateway supplies external data.")})
                    continue
                name, args, params = step.function_name, step.args, step.kwargs
                if name == "_page" and len(args) == 2 and all(isinstance(x, str) for x in args):
                    spec = self.world.docs.get(args[0], {}).get(args[1], {})
                    fields = {p["name"] for p in spec.get("parameters", [])}
                    if spec.get("method") != "GET" or not {"page_limit", "page_index"} <= fields:
                        step = step.resume({"exception": ValueError("pages requires an authorized paginated GET")})
                        continue
                    name = "_api"
                if name == "_api" and len(args) == 3 and isinstance(args[2], dict) and not params:
                    args, params = args[:2], args[2]
                if name == "_docs" and len(args) in (1, 2) and not params:
                    tool = "list_apis" if len(args) == 1 else "describe_api"
                elif name == "_api" and len(args) == 2:
                    tool = "call_api"
                else:
                    step = step.resume({"exception": ValueError("Use docs(app[, name]) or api(app, name, **params).")})
                    continue
                arguments = {"app": args[0]}
                if len(args) == 2:
                    arguments["api"] = args[1]
                if tool == "call_api":
                    arguments["params"] = params
                    if all(isinstance(arg, str) for arg in args):
                        spec = self.world.docs.get(args[0], {}).get(args[1], {})
                        if spec.get("method") in {"POST", "PUT", "PATCH", "DELETE"} and "parameters" in spec:
                            fields = spec["parameters"]
                            required = {p["name"] for p in fields if p["required"]}
                            allowed = {p["name"] for p in fields}
                            if not required <= params.keys() <= allowed:
                                used += 1
                                self.write_input_errors += 1
                                error = f"Not sent. Missing {sorted(required - params.keys())}, unexpected {sorted(params.keys() - allowed)}. Allowed: {sorted(allowed)}"
                                if self.write_input_errors > 2:
                                    return CellResult(ToolReply("failed", error, False), used)
                                step = step.resume({"exception": ValueError(error)})
                                continue
                try:
                    encoded = json.dumps(arguments, allow_nan=False)
                except (ValueError, TypeError, OverflowError):
                    used += 1
                    step = step.resume({"exception": ValueError("Not sent. Convert arguments to JSON values first.")})
                    continue
                inner = {"id": f"{call['id']}/{used}", "function": {"name": tool, "arguments": encoded}}
                try:
                    decision = self.dispatch(world=self.world, call=inner, run_id=run_id,
                                             operation_id=f"{operation_id}/{used}", previous_wait="")
                except (TimeoutError, httpx.TimeoutException):
                    return CellResult(ToolReply("needs_review", "Request outcome unknown", True, timed_out=True), used + 1)
                except Exception as exc:
                    return CellResult(ToolReply("needs_review", type(exc).__name__, True), used + 1)
                used += int(decision.attempted)
                if decision.kind == "invalid_read_params":
                    self.read_errors += 1
                    if self.read_errors > 1:
                        return CellResult(ToolReply("failed", decision.content, True), used)
                    step = step.resume({"exception": ValueError(decision.content)})
                    continue
                if decision.kind == "failed" and tool == "call_api":
                    spec = self.world.docs.get(args[0], {}).get(args[1], {})
                    if spec.get("method") == "GET":
                        step = step.resume({"exception": ValueError(decision.content[:1000])})
                        continue
                    if self.write_input_errors < 2 and validation_rejection(decision.content):
                        self.write_input_errors += 1
                        step = step.resume({"exception": ValueError("Request validation failed. Check docs(app, name) "
                                                                     "for parameter types and permitted values.")})
                        continue
                    if args[1] == "login" and spec.get("method") == "POST" and not self.login_rejections:
                        error = read_value(decision.content)
                        if isinstance(error, str) and re.search(r"(?m)^\s*Exception: Response status code is 401\b", error):
                            self.login_rejections += 1
                            step = step.resume({"exception": ValueError("Login rejected (401). Check the documented username and account.")})
                            continue
                if decision.kind != "ok":
                    return CellResult(decision, used)
                if tool == "call_api":
                    try:
                        completed = self.world.post("/task_completed")
                    except Exception as exc:
                        return CellResult(ToolReply("failed", type(exc).__name__, True), used, "world_error")
                    if completed:
                        return CellResult(decision, used, "task_completed")
                value = read_value(decision.content)
                if tool == "describe_api" and isinstance(value, dict):
                    schema = self.world.docs[args[0]][args[1]].get("response_schemas", {}).get("success")
                    if schema:
                        value["response"] = schema
                step = step.resume({"return_value": value})
            if step.output is not None:
                capture("stdout", repr(step.output))
            return observed(printed or "Cell completed. Variables are available in the next cell.")
        except (MontyError, KeyError, ValueError, TypeError, OverflowError) as exc:
            return observed((printed + "\n" + str(exc))[-6000:])
