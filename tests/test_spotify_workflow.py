import json
from unittest.mock import Mock

import pytest

from agentos.pilot import SPOTIFY_READS
from agentos.spotify_workflow import SPOTIFY_APIS, appworld_spotify_dispatch


@pytest.fixture
def workflow(tmp_path):
    world = Mock(
        task_id="spotify-task",
        supervisor_email="owner@example.invalid",
        docs={"spotify": {api: {"method": "GET"} for api in SPOTIFY_READS}},
    )
    path = tmp_path / "runs.db"

    def invoke(app, api, params=None, *, owner="run", previous_wait="", dispatch=None, name="call_api"):
        gate = dispatch or appworld_spotify_dispatch(path, owner_run_id="run", task_id="spotify-task")
        arguments = {"app": app}
        if name == "call_api":
            arguments.update(api=api, params=params or {})
        elif name == "describe_api":
            arguments["api"] = api
        function = {"name": name, "arguments": json.dumps(arguments)}
        return gate(world=world, run_id=owner, operation_id="op", call={"function": function},
                    previous_wait=previous_wait)

    return world, path, invoke


def login(world, invoke):
    world.tool.return_value = '{"access_token":"issued","token_type":"bearer"}'
    reply = invoke("spotify", "login", {"username": world.supervisor_email, "password": "local-test"})
    assert reply.kind == "ok"
    assert json.loads(reply.content) == {"access_token": "issued"}


def library(world, invoke):
    world.tool.return_value = json.dumps([
        {"playlist_id": 10, "title": "owner playlist", "owner": {"email": world.supervisor_email},
         "song_ids": [101, 102]},
        {"playlist_id": 20, "title": "other public playlist", "owner": {"email": "other@example.invalid"},
         "song_ids": [201]},
    ])
    return invoke("spotify", "show_playlist_library", {"access_token": "issued", "page_index": 2,
                                                          "page_limit": 7, "is_public": False})


def test_credentials_are_filtered_and_login_is_bound_to_current_supervisor(workflow):
    world, _, invoke = workflow
    world.tool.return_value = json.dumps([
        {"account_name": "other", "password": "other-password"},
        {"account_name": "spotify", "password": "spotify-password"},
    ])
    reply = invoke("supervisor", "show_account_passwords", {})
    assert reply.kind == "ok"
    assert json.loads(reply.content) == [{"account_name": "spotify", "password": "spotify-password"}]

    world.tool.return_value = '{"access_token":"issued"}'
    reply = invoke("spotify", "login", {"username": world.supervisor_email, "password": "spotify-password"})
    assert reply.kind == "ok"
    assert json.loads(reply.content) == {"access_token": "issued"}
    assert json.loads(world.tool.call_args.args[1])["params"]["username"] == world.supervisor_email


def test_owned_library_is_paginated_filtered_and_ids_survive_reconnect(workflow):
    world, path, invoke = workflow
    login(world, invoke)
    reply = library(world, invoke)
    assert reply.kind == "ok"
    assert [row["playlist_id"] for row in json.loads(reply.content)] == [10]
    request = json.loads(world.tool.call_args.args[1])
    assert request["params"] == {"access_token": "issued", "page_index": 2,
                                  "page_limit": 7, "is_public": False}

    resumed = appworld_spotify_dispatch(path, owner_run_id="run", task_id="spotify-task")
    world.tool.return_value = '{"playlist_id":10,"title":"owner playlist",' \
                              '"owner":{"email":"owner@example.invalid"},"songs":[]}'
    reply = invoke("spotify", "show_playlist", {"playlist_id": 10, "access_token": "issued"},
                   dispatch=resumed)
    assert reply.kind == "ok"


def test_search_requires_discovered_own_song_ids_and_filters_mixed_results(workflow):
    world, _, invoke = workflow
    login(world, invoke)
    world.tool.reset_mock()
    reply = invoke("spotify", "search_songs", {"query": "orchid", "sort_by": "-like_count"})
    assert reply.kind == "denied" and not reply.attempted
    world.tool.assert_not_called()

    library(world, invoke)
    world.tool.return_value = json.dumps([
        {"song_id": 201, "title": "other owner's song"},
        {"song_id": 102, "title": "owned second"},
        {"song_id": 101, "title": "owned first"},
    ])
    reply = invoke("spotify", "search_songs", {"query": "orchid", "sort_by": "-like_count",
                                                 "page_index": 3, "page_limit": 10})
    assert reply.kind == "ok"
    assert [row["song_id"] for row in json.loads(reply.content)] == [102, 101]
    assert json.loads(world.tool.call_args.args[1])["params"] == {
        "query": "orchid", "sort_by": "-like_count", "page_index": 3, "page_limit": 10,
    }


def test_search_documentation_exposes_only_supported_filters_and_caveat(workflow):
    world, _, invoke = workflow
    world.docs = {"spotify": {"search_songs": {
        "description": "Search songs.", "parameters": [
            {"name": "query", "required": False}, {"name": "sort_by", "required": False},
            {"name": "page_index", "required": False}, {"name": "page_limit", "required": False},
            {"name": "genre", "required": False}, {"name": "artist_id", "required": False},
        ],
    }}}
    reply = invoke("spotify", "search_songs", name="describe_api")
    assert reply.kind == "ok"
    docs = json.loads(reply.content)
    assert [item["name"] for item in docs["parameters"]] == ["query", "sort_by", "page_index", "page_limit"]
    assert "page_index must be nonnegative" in docs["description"]
    assert "may be empty" in docs["description"]
    assert "owner's playlists" in docs["description"]
    world.tool.assert_not_called()


@pytest.mark.parametrize(("app", "api", "params"), [
    ("spotify", "create_playlist", {"title": "new"}),
    ("spotify", "show_song", {"song_id": 101}),
    ("spotify", "show_playlist", {"playlist_id": 10}),
    ("spotify", "search_songs", {"query": "anything", "genre": "rock"}),
    ("spotify", "show_playlist_library", {"access_token": "issued", "page_index": True}),
    ("spotify", "show_playlist_library", {"access_token": "issued", "page_limit": 21}),
    ("supervisor", "show_account_passwords", {"account_name": "spotify"}),
    ("supervisor", "complete_task", {"answer": ["not a valid AnswerType"]}),
])
def test_unsupported_or_out_of_scope_calls_are_denied_before_world(workflow, app, api, params):
    world, _, invoke = workflow
    login(world, invoke)
    world.tool.reset_mock()
    reply = invoke(app, api, params)
    assert reply.kind == "denied" and not reply.attempted
    world.tool.assert_not_called()


def test_task_run_and_supervisor_scope_changes_fail_closed(workflow):
    world, _, invoke = workflow
    login(world, invoke)
    world.supervisor_email = "different@example.invalid"
    world.tool.reset_mock()
    reply = invoke("spotify", "show_playlist_library", {"access_token": "issued"})
    assert reply.kind == "denied" and not reply.attempted
    world.tool.assert_not_called()


def test_show_playlist_requires_the_issued_token(workflow):
    world, _, invoke = workflow
    login(world, invoke)
    library(world, invoke)
    world.tool.reset_mock()
    reply = invoke("spotify", "show_playlist", {"playlist_id": 10, "access_token": "wrong"})
    assert reply.kind == "denied" and not reply.attempted
    world.tool.assert_not_called()


def test_malformed_owned_library_page_does_not_partially_expand_id_grants(workflow):
    world, _, invoke = workflow
    login(world, invoke)
    world.tool.return_value = json.dumps([
        {"playlist_id": 10, "owner": {"email": world.supervisor_email}, "song_ids": [101]},
        {"playlist_id": 11, "owner": {"email": world.supervisor_email}, "song_ids": [True]},
    ])
    reply = invoke("spotify", "show_playlist_library", {"access_token": "issued"})
    assert reply.kind == "failed" and reply.attempted
    world.tool.reset_mock()
    reply = invoke("spotify", "show_song", {"song_id": 101})
    assert reply.kind == "denied" and not reply.attempted
    world.tool.assert_not_called()


def test_complete_task_uses_model_supplied_answer_and_unknown_wait_is_not_reissued(workflow):
    world, _, invoke = workflow
    login(world, invoke)
    world.tool.return_value = '{"message":"Marked the active task complete."}'
    reply = invoke("supervisor", "complete_task", {"answer": "2"})
    assert reply.kind == "ok"
    assert json.loads(world.tool.call_args.args[1])["params"] == {"answer": "2"}
    world.tool.reset_mock()
    reply = invoke("spotify", "login", {"username": world.supervisor_email, "password": "local-test"},
                   previous_wait="needs_review")
    assert reply.kind == "needs_review" and not reply.attempted
    world.tool.assert_not_called()


def test_api_discovery_is_limited_to_workflow_catalog(workflow):
    world, _, invoke = workflow
    world.docs = {"spotify": {api: {"description": api, "parameters": []} for api in SPOTIFY_APIS["spotify"]}}
    reply = invoke("spotify", "ignored", name="list_apis")
    assert reply.kind == "ok"
    assert json.loads(reply.content) == list(SPOTIFY_APIS["spotify"])
    world.tool.assert_not_called()


@pytest.mark.parametrize(("api", "params"), [
    ("show_playlist_library", {"access_token": "issued"}),
    ("show_playlist", {"playlist_id": 10, "access_token": "issued"}),
    ("show_song", {"song_id": 101}),
    ("search_songs", {"query": "orchid"}),
])
@pytest.mark.parametrize("spec", [{"method": "POST"}, {}])
def test_spotify_reads_require_catalog_get_method(workflow, api, params, spec):
    world, _, invoke = workflow
    login(world, invoke)
    library(world, invoke)
    world.docs = {"spotify": {api: spec}}
    world.tool.reset_mock()
    reply = invoke("spotify", api, params)
    assert reply.kind == "denied" and not reply.attempted
    world.tool.assert_not_called()
