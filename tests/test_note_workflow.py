import json
from contextlib import closing
from unittest.mock import Mock

import pytest

from agentos.note_workflow import appworld_note_dispatch
from agentos.tool_gate import connect, encode


@pytest.fixture
def scenario(tmp_path):
    world = Mock(task_id="notes", supervisor_email="owner@example.invalid", docs={})
    db = tmp_path / "runs.db"

    def invoke(app, api, params, *, owner="r", previous_wait="", note_id=12,
               search_query="list", preauthorize_write=False):
        # Construct the gateway anew just as a resumed process would.
        dispatch = appworld_note_dispatch(
            db, owner_run_id="r", task_id="notes", note_id=note_id,
            search_query=search_query, preauthorize_write=preauthorize_write,
        )
        function = {"name": "call_api", "arguments": json.dumps({"app": app, "api": api, "params": params})}
        return dispatch(world=world, run_id=owner, operation_id="op", call={"function": function},
                        previous_wait=previous_wait)

    def discover(name, arguments, *, owner="r", task_id="notes"):
        dispatch = appworld_note_dispatch(db, owner_run_id="r", task_id="notes", note_id=12,
                                          search_query=None)
        return dispatch(world=world, run_id=owner, operation_id="op",
                        call={"function": {"name": name, "arguments": json.dumps(arguments)}},
                        previous_wait="")

    return world, invoke, discover, db


def login(world, invoke):
    world.tool.return_value = '{"access_token":"issued","token_type":"bearer"}'
    reply = invoke("simple_note", "login", {"username": world.supervisor_email, "password": "local-test"})
    assert reply.kind == "ok" and json.loads(reply.content) == {"access_token": "issued"}


def test_only_scoped_credentials_and_search_results_return_to_model(scenario):
    world, invoke, _, _ = scenario
    world.tool.return_value = str([{"account_name": "other", "password": "other-password"},
                                   {"account_name": "simple_note", "password": "local-test"}])
    reply = invoke("supervisor", "show_account_passwords", {})
    assert json.loads(reply.content) == [{"account_name": "simple_note", "password": "local-test"}]
    login(world, invoke)
    world.tool.return_value = str([{"note_id": 1, "title": "other"}, {"note_id": 12, "title": "allowed"}])
    reply = invoke("simple_note", "search_notes", {"access_token": "issued", "query": "list"})
    assert json.loads(reply.content) == [{"note_id": 12, "title": "allowed"}]


def test_legacy_session_scope_encoding_is_unchanged(scenario):
    world, invoke, _, db_path = scenario
    login(world, invoke)
    with closing(connect(db_path)) as db:
        row = db.execute("SELECT scope FROM note_workflow_sessions WHERE run_id='r'").fetchone()
    assert row["scope"] == encode(["notes", world.supervisor_email, 12, "list"])


@pytest.mark.parametrize(("app", "api", "params", "extra"), [
    ("supervisor", "show_account_passwords", {}, {"owner": "other"}),
    ("simple_note", "login", {"username": "other@example.invalid", "password": "other"}, {}),
    ("simple_note", "search_notes", {"query": "outside", "access_token": "issued"}, {}),
    ("simple_note", "search_notes", {"query": "list", "access_token": "unrelated"}, {}),
    ("simple_note", "show_note", {"note_id": 1, "access_token": "issued"}, {}),
    ("simple_note", "update_note", {"note_id": 12, "content": "new", "access_token": "other"}, {}),
    ("simple_note", "show_note", {"note_id": 1, "access_token": "issued"}, {"note_id": 1}),
    ("simple_note", "delete_note", {"note_id": 12, "access_token": "issued"}, {}),
    ("supervisor", "complete_task", {"status": "success"}, {}),
])
def test_out_of_scope_calls_never_reach_world(scenario, app, api, params, extra):
    world, invoke, _, _ = scenario
    login(world, invoke)
    world.tool.reset_mock()
    reply = invoke(app, api, params, **extra)
    assert reply.kind == "denied" and not reply.attempted
    world.tool.assert_not_called()


def test_supporting_call_with_uncertain_outcome_is_not_reissued(scenario):
    world, invoke, _, _ = scenario
    reply = invoke("simple_note", "login", {"username": world.supervisor_email, "password": "local-test"},
                   previous_wait="needs_review")
    assert reply.kind == "needs_review" and not reply.attempted
    world.tool.assert_not_called()


def test_model_selected_query_and_bounded_pagination_filter_to_host_note(scenario):
    world, invoke, _, _ = scenario
    world.tool.return_value = str([{"note_id": 12, "title": "one"}])
    login(world, lambda app, api, params: invoke(app, api, params, search_query=None))
    world.tool.return_value = str([{"note_id": 11, "title": "private"},
                                   {"note_id": 12, "title": "allowed", "content": "private body"}])
    reply = invoke("simple_note", "search_notes",
                   {"access_token": "issued", "query": "selected words", "page_index": 1, "page_limit": 10},
                   search_query=None)
    assert reply.kind == "ok"
    assert json.loads(reply.content) == [{"note_id": 12, "title": "allowed"}]
    called = json.loads(world.tool.call_args.args[1])
    assert called["params"] == {"access_token": "issued", "query": "selected words",
                                 "page_index": 1, "page_limit": 10}


def test_model_selected_search_allows_omitted_query_but_checks_pagination_types(scenario):
    world, invoke, _, _ = scenario
    login(world, lambda app, api, params: invoke(app, api, params, search_query=None))
    world.tool.reset_mock()
    world.tool.return_value = str([{"note_id": 12, "title": "allowed"}])
    reply = invoke("simple_note", "search_notes", {"access_token": "issued", "page_index": 0},
                   search_query=None)
    assert reply.kind == "ok"
    world.tool.reset_mock()
    for params in (
        {"access_token": "issued", "query": 4},
        {"access_token": "issued", "page_index": True},
        {"access_token": "issued", "page_index": -1},
        {"access_token": "issued", "page_limit": 21},
        {"access_token": "issued", "offset": 0},
    ):
        reply = invoke("simple_note", "search_notes", params, search_query=None)
        assert reply.kind == "denied" and not reply.attempted
    world.tool.assert_not_called()


def test_model_selected_search_rejects_malformed_results(scenario):
    world, invoke, _, _ = scenario
    login(world, lambda app, api, params: invoke(app, api, params, search_query=None))
    world.tool.return_value = str([{"note_id": 12, "title": None}])
    reply = invoke("simple_note", "search_notes", {"access_token": "issued"}, search_query=None)
    assert reply.kind == "failed" and reply.attempted
    assert reply.content == "Invalid simple_note.search_notes response"


def test_content_only_policy_and_scope_mode_survive_reconnect(scenario):
    world, invoke, _, _ = scenario
    login(world, lambda app, api, params: invoke(app, api, params, search_query=None))
    world.tool.reset_mock()
    title_update = invoke("simple_note", "update_note",
                          {"note_id": 12, "title": "changed", "access_token": "issued"},
                          search_query=None)
    assert title_update.kind == "denied" and not title_update.attempted
    # Reopening with a different query policy cannot reuse the saved login.
    expanded = invoke("simple_note", "search_notes", {"access_token": "issued", "query": "list"},
                      search_query="list")
    assert expanded.kind == "denied" and not expanded.attempted
    world.tool.assert_not_called()


def test_preauthorized_write_is_content_only_and_bound_to_session(scenario):
    world, invoke, _, _ = scenario
    login(world, lambda app, api, params: invoke(app, api, params, search_query=None,
                                                  preauthorize_write=True))
    world.tool.reset_mock()
    reply = invoke("simple_note", "update_note",
                   {"note_id": 12, "title": "changed", "access_token": "issued"},
                   search_query=None, preauthorize_write=True)
    assert reply.kind == "denied" and not reply.attempted
    changed_mode = invoke("simple_note", "update_note",
                          {"note_id": 12, "content": "changed", "access_token": "issued"},
                          search_query=None, preauthorize_write=False)
    assert changed_mode.kind == "denied" and not changed_mode.attempted
    world.tool.assert_not_called()


def test_preauthorized_content_update_is_dispatched_once(scenario):
    world, invoke, _, _ = scenario
    login(world, lambda app, api, params: invoke(app, api, params, search_query=None,
                                                  preauthorize_write=True))
    world.tool.reset_mock()
    world.tool.return_value = '{"updated":true}'
    reply = invoke("simple_note", "update_note",
                   {"note_id": 12, "content": "updated todo", "access_token": "issued"},
                   search_query=None, preauthorize_write=True)
    assert reply.kind == "ok" and reply.attempted
    world.tool.assert_called_once()
    called = json.loads(world.tool.call_args.args[1])
    assert called["api"] == "update_note"
    assert called["params"] == {"note_id": 12, "content": "updated todo", "access_token": "issued"}


def test_discovery_uses_scoped_api_and_parameter_grants(scenario):
    world, _, discover, _ = scenario
    world.docs = {
        "simple_note": {
            "search_notes": {"description": "Search", "parameters": [
                {"name": "access_token"}, {"name": "query"}, {"name": "page_index"},
                {"name": "page_limit"}, {"name": "debug"},
            ]},
            "delete_note": {"description": "Delete", "parameters": []},
        },
        "supervisor": {"complete_task": {"description": "Complete", "parameters": [
            {"name": "status"},
        ]}},
    }
    listing = discover("list_apis", {"app": "simple_note"})
    assert listing.kind == "ok" and json.loads(listing.content) == ["search_notes"]
    description = discover("describe_api", {"app": "simple_note", "api": "search_notes"})
    assert description.kind == "ok"
    assert [p["name"] for p in json.loads(description.content)["parameters"]] == [
        "access_token", "query", "page_index", "page_limit",
    ]
    world.tool.assert_not_called()


@pytest.mark.parametrize(("name", "arguments", "extra"), [
    ("list_apis", {"app": "simple_note"}, {"owner": "other"}),
    ("list_apis", {"app": "simple_note"}, {"task_id": "other"}),
    ("describe_api", {"app": "supervisor", "api": "complete_task"}, {}),
    ("describe_api", {"app": "simple_note", "api": "delete_note"}, {}),
])
def test_discovery_denies_wrong_identity_or_api(scenario, name, arguments, extra):
    world, _, discover, _ = scenario
    world.docs = {"simple_note": {"delete_note": {"description": "Delete", "parameters": []}}}
    if extra.get("task_id"):
        world.task_id = extra["task_id"]
    reply = discover(name, arguments, **extra)
    assert reply.kind == "denied" and not reply.attempted


@pytest.mark.parametrize(("note_id", "search_query", "preauthorize_write"), [
    (True, None, False), ("", None, False), (12, 1, False), (12, None, 1),
])
def test_factory_rejects_invalid_host_policy(tmp_path, note_id, search_query, preauthorize_write):
    with pytest.raises(ValueError):
        appworld_note_dispatch(tmp_path / "db", owner_run_id="r", task_id="notes", note_id=note_id,
                               search_query=search_query, preauthorize_write=preauthorize_write)


def test_model_selected_completion_accepts_default_success_status(scenario):
    world, invoke, _, db_path = scenario
    login(world, lambda app, api, params: invoke(app, api, params, search_query=None))
    # Completion still requires a recorded successful note update.
    with closing(connect(db_path)) as db:
        db.execute("INSERT INTO tool_operations (run_id, op_id, digest, request, state, result) VALUES (?, ?, ?, ?, ?, ?)",
                   ("r", "update", "digest", json.dumps({"api": "simple_note.update_note", "note_id": 12}),
                    "done", json.dumps({"success": True})))
    world.tool.return_value = '{"success":true}'
    reply = invoke("supervisor", "complete_task", {}, search_query=None)
    assert reply.kind == "ok" and json.loads(reply.content) == {"success": True}


def test_legacy_online_manual_session_resumes_and_still_rejects_policy_change(scenario):
    world, invoke, _, db_path = scenario
    # Seed the exact 4-tuple session persisted by the previous online worker.
    login(world, lambda app, api, params: invoke(app, api, params, search_query=None))
    with closing(connect(db_path)) as db:
        db.execute("UPDATE note_workflow_sessions SET scope=? WHERE run_id='r'",
                   (encode(["notes", world.supervisor_email, 12, None]),))

    world.tool.reset_mock()
    world.tool.return_value = '{"note_id":12,"title":"todo","content":"old"}'
    reply = invoke("simple_note", "show_note", {"note_id": 12, "access_token": "issued"}, search_query=None)
    assert reply.kind == "ok" and json.loads(reply.content)["note_id"] == 12

    world.tool.reset_mock()
    assert invoke("simple_note", "show_note", {"note_id": 12, "access_token": "issued"},
                  search_query=None, preauthorize_write=True).kind == "denied"
    assert invoke("simple_note", "search_notes", {"access_token": "issued", "query": "list"},
                  search_query="list").kind == "denied"
    world.tool.assert_not_called()
