"""Expose only documented AppWorld APIs covered by the active task grant."""

import json

from .runtime import ToolReply
from .tool_gate import encode


def discover_api(world, function, allowed_apis, *, parameters=None, description_notes=None):
    """A successful local catalog lookup consumes one runtime tool call."""
    denied = ToolReply("denied", "Outside the permitted tool catalog", attempted=False)
    try:
        args = json.loads(function["arguments"])
    except (KeyError, ValueError, TypeError):
        return denied
    if not isinstance(args, dict) or not isinstance(app := args.get("app"), str) or app not in allowed_apis:
        return denied
    catalog = world.docs.get(app, {})
    name = function.get("name")
    if name == "list_apis" and args.keys() == {"app"}:
        value = [api for api in allowed_apis[app] if api in catalog]
    elif name == "describe_api" and args.keys() == {"app", "api"}:
        api = args["api"]
        if not isinstance(api, str) or api not in allowed_apis[app] or api not in catalog:
            return denied
        spec = catalog[api]
        permitted = parameters.get((app, api)) if parameters else None
        value = {"description": spec["description"], "parameters": [
            p for p in spec["parameters"] if permitted is None or p["name"] in permitted
        ]}
        if description_notes and (app, api) in description_notes:
            value["description"] += " " + description_notes[app, api]
    else:
        return denied
    return ToolReply("ok", encode(value), attempted=True)
