import json
from unittest.mock import Mock

import pytest

from agentos.note_workflow import appworld_note_dispatch


@pytest.fixture
def scenario(tmp_path):
    world = Mock(task_id="notes", supervisor_email="owner@example.invalid")
    db = tmp_path / "runs.db"

    def invoke(app, api, params, *, owner="r", previous_wait="", note_id=12):
        # Construct the gateway anew just as a resumed process would.
        dispatch = appworld_note_dispatch(db, owner_run_id="r", task_id="notes", note_id=note_id, search_query="list")
        function = {"name": "call_api", "arguments": json.dumps({"app": app, "api": api, "params": params})}
        return dispatch(world=world, run_id=owner, operation_id="op", call={"function": function},
                        previous_wait=previous_wait)

    return world, invoke


def login(world, invoke):
    world.tool.return_value = '{"access_token":"issued","token_type":"bearer"}'
    reply = invoke("simple_note", "login", {"username": world.supervisor_email, "password": "local-test"})
    assert reply.kind == "ok" and json.loads(reply.content) == {"access_token": "issued"}


def test_only_scoped_credentials_and_search_results_return_to_model(scenario):
    world, invoke = scenario
    world.tool.return_value = str([{"account_name": "other", "password": "other-password"},
                                   {"account_name": "simple_note", "password": "local-test"}])
    reply = invoke("supervisor", "show_account_passwords", {})
    assert json.loads(reply.content) == [{"account_name": "simple_note", "password": "local-test"}]
    login(world, invoke)
    world.tool.return_value = str([{"note_id": 1, "title": "other"}, {"note_id": 12, "title": "allowed"}])
    reply = invoke("simple_note", "search_notes", {"access_token": "issued", "query": "list"})
    assert json.loads(reply.content) == [{"note_id": 12, "title": "allowed"}]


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
    world, invoke = scenario
    login(world, invoke)
    world.tool.reset_mock()
    reply = invoke(app, api, params, **extra)
    assert reply.kind == "denied" and not reply.attempted
    world.tool.assert_not_called()


def test_supporting_call_with_uncertain_outcome_is_not_reissued(scenario):
    world, invoke = scenario
    reply = invoke("simple_note", "login", {"username": world.supervisor_email, "password": "local-test"},
                   previous_wait="needs_review")
    assert reply.kind == "needs_review" and not reply.attempted
    world.tool.assert_not_called()
