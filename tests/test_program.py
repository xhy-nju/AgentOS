import json
from types import SimpleNamespace

import pytest
from pydantic_monty import Monty

from agentos.program import Notebook, read_value, validation_rejection
from agentos.runtime import ToolReply


@pytest.fixture
def notebook():
    calls = []
    world = SimpleNamespace(docs={"library": {"items": {"method": "GET"}}}, post=lambda _: False)

    def gateway(**kw):
        f = kw["call"]["function"]
        args = json.loads(f["arguments"])
        calls.append((f["name"], args, kw["operation_id"]))
        if args["app"] != "library":
            return ToolReply("denied", "wrong grant", False)
        if args.get("params", {}).get("delayed"):
            raise TimeoutError()
        if args.get("params", {}).get("invalid"):
            return ToolReply("invalid_read_params", "wrong read arguments", True)
        if args.get("params", {}).get("rejected"):
            body = json.dumps("Execution failed.\nException: Response status code is 401")
            return ToolReply("failed", body, True)
        return ToolReply("ok", json.dumps(json.dumps([2, 3, 5])), True)

    with Monty() as pool, pool.checkout(limits={"max_memory": 8_000_000, "max_feed_duration_secs": 1}) as session:
        n = Notebook(session, world, {"instruction": "sum"}, gateway)

        def run(code, *, limit=32, previous="", op="test"):
            return n.run(call={"id": op, "function": {"arguments": json.dumps({"code": code})}},
                         run_id="owner", operation_id=op, previous_wait=previous, remaining=limit,
                         boundary=lambda: "")
        yield run, calls, world


def test_notebook_persists_values_and_charges_every_gateway_call(notebook):
    run, calls, _ = notebook
    assert run("rows=api('library','items')").units == 1
    assert run("print(sum(rows),task['instruction'])").reply.content == "10 sum\n"
    result = run("for i in range(5):\n    docs('library')", limit=2, op="batch")
    assert result.reason == "tool_budget" and result.units == 2
    assert [c[2] for c in calls] == ["test/0","batch/0","batch/1"]


def test_notebook_completes_before_another_action(notebook):
    run, calls, world = notebook
    world.post = lambda _: True
    assert run("api('library','items'); api('library','unused')").reason == "task_completed"
    assert len(calls) == 1


def test_notebook_denial_and_ambiguous_outcomes_stop_the_cell(notebook):
    run, calls, _ = notebook
    result = run("api('library','items'); api('library','items', delayed=True); api('library','unused')")
    assert result.reply.kind == "needs_review" and result.units == 2 and result.reply.timed_out
    assert run("api('library','unused')", previous="needs_review").reply.kind == "needs_review"
    assert len(calls) == 2


def test_notebook_denies_outside_grant_before_any_later_action(notebook):
    run, calls, _ = notebook
    assert run("api('other','items'); api('library','unused')").reply.kind == "denied"
    assert len(calls) == 1


def test_notebook_keeps_read_correction_bounded_across_cells(notebook):
    run, calls, _ = notebook
    assert "wrong read arguments" in run("api('library','items',invalid=True)").reply.content
    assert run("api('library','items',invalid=True)").reply.kind == "failed"
    assert len(calls) == 2


def test_python_literal_reads_preserve_types():
    assert read_value(json.dumps("[{'done': True, 'due': None}]")) == [{"done": True, "due": None}]
    assert read_value(json.dumps("plain text")) == "plain text"


def test_only_one_confirmed_login_rejection_is_recoverable(notebook):
    run, calls, world = notebook
    world.docs["library"]["login"] = {"method": "POST"}
    code = "api('library','login',rejected=True)"
    assert "Login rejected" in run(code).reply.content
    assert run(code).reply.kind == "failed"
    assert len(calls) == 2


def test_rejected_business_write_stops_before_next_side_effect(notebook):
    run, calls, world = notebook
    world.docs["library"]["change"] = {"method": "POST"}
    assert run("api('library','change',rejected=True); api('library','change')").reply.kind == "failed"
    assert len(calls) == 1


def test_pages_refuses_writes_and_nonpaginated_reads(notebook):
    run, calls, world = notebook
    world.docs["library"]["change"] = {"method": "POST"}
    for name in ("items", "change"):
        assert "paginated GET" in run("pages('library'," + repr(name) + ")").reply.content
    assert calls == []


def test_write_argument_typo_can_be_fixed_before_any_dispatch(notebook):
    run, calls, world = notebook
    world.docs["library"]["change"] = {"method": "PATCH", "parameters": [{"name": "id", "required": True}]}
    result = run("api('library','change',typo=1)")
    assert result.units == 1 and "Not sent" in result.reply.content and not calls
    assert run("api('library','change',id=1)").reply.kind == "ok"
    assert len(calls) == 1


def test_validation_rejection_distinguishes_business_failures():
    prefix = "Execution failed\nException: Response status code is 422:\n"
    def error(message):
        return json.dumps(prefix + json.dumps({"message": message}))
    assert validation_rejection(error("Validation error. Reason: status: unexpected value"))
    assert not validation_rejection(error("Insufficient balance"))
    assert not validation_rejection(json.dumps("Execution failed"))


def test_non_json_arguments_do_not_leave_the_notebook_suspended(notebook):
    run, calls, _ = notebook
    result = run("api('library','items',ids={1,2})")
    assert result.units == 1 and "Not sent" in result.reply.content and not calls
    assert run("api('library','items',ids=[1,2])").reply.kind == "ok"
