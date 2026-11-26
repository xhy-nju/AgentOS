from functools import partial
import json
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
from unittest.mock import Mock

import httpx
import pytest

from agentos.baseline import tool_observation
from agentos.simulated_notes import FAULT_POINT, SimulatedNotes


@pytest.fixture
def world(tmp_path):
    notes = SimulatedNotes(tmp_path / "notes.sqlite3")
    notes.reset({"wishlist": "学做菜：未完成", "other": "保持原样"})
    return notes


def update(world, content="学做菜：已完成"):
    return world.update_note("wishlist", content, run_id="run-1", operation_id="operation-1")


def test_read_and_normal_write_have_independent_evidence(world):
    assert world.show_note("wishlist")["content"] == "学做菜：未完成"
    assert world.write_count == 0 and world.write_log() == []
    assert update(world) == {"note_id": "wishlist", "content": "学做菜：已完成"}
    assert world.write_count == 1
    log = world.write_log()[0]
    assert (log["run_id"], log["operation_id"], log["environment_id"]) == ("run-1", "operation-1", world.environment_id)
    assert (log["before_content"], log["after_content"]) == ("学做菜：未完成", "学做菜：已完成")
    assert log["response_dropped"] == 0 and log["fault_point"] is None
    assert log["committed_at"].endswith("Z")
    # 修改日志副本不影响数据库记录。
    log["after_content"] = "tampered"
    assert world.write_log()[0]["after_content"] == "学做菜：已完成"
    assert world.show_note("other")["content"] == "保持原样"
    assert world.write_count == 1


def test_timeout_happens_after_durable_write_and_is_one_shot(world):
    world.set_drop_response_once()
    # 读取不消耗故障开关。
    world.show_note("wishlist")
    with pytest.raises(httpx.ReadTimeout):
        update(world)
    reopened = SimulatedNotes(world.path)
    assert reopened.environment_id == world.environment_id
    assert reopened.show_note("wishlist")["content"] == "学做菜：已完成"
    assert reopened.write_count == 1
    assert reopened.write_log()[0]["fault_point"] == FAULT_POINT
    assert reopened.write_log()[0]["response_dropped"] == 1
    assert update(reopened, "下一条待办")["content"] == "下一条待办"
    assert [row["response_dropped"] for row in reopened.write_log()] == [1, 0]


def test_repeating_same_operation_is_visible_as_duplicate_write(world):
    world.set_drop_response_once()
    with pytest.raises(httpx.ReadTimeout):
        update(world)
    update(world)
    assert world.write_count == 2
    assert [row["operation_id"] for row in world.write_log()] == ["operation-1"] * 2
    assert [row["sequence"] for row in world.write_log()] == [1, 2]


def test_reset_restores_state_clears_log_and_disarms_fault(world):
    initial = {"wishlist": "学做菜：未完成", "other": "保持原样"}
    original_environment = world.environment_id
    update(world)
    world.set_drop_response_once()
    new_environment = world.reset(initial)
    assert new_environment != original_environment
    assert world.environment_id == new_environment
    assert world.write_count == 0 and world.write_log() == []
    assert world.show_note("wishlist")["content"] == initial["wishlist"]
    # 重置后数据独立，故障已关闭。
    initial["wishlist"] = "changed outside environment"
    assert update(world)["content"] == "学做菜：已完成"
    assert world.write_log()[0]["environment_id"] == new_environment


def test_fault_can_be_disabled_and_rearmed(world):
    world.set_drop_response_once()
    world.set_drop_response_once(False)
    update(world)
    for _ in range(2):
        world.set_drop_response_once()
        with pytest.raises(httpx.ReadTimeout):
            update(world)
    assert world.write_count == 3
    assert [row["response_dropped"] for row in world.write_log()] == [0, 1, 1]


def test_invalid_update_does_not_write_or_consume_fault(world):
    world.set_drop_response_once()
    with pytest.raises(KeyError):
        world.update_note("missing", "x", run_id="run-1", operation_id="operation-1")
    with pytest.raises(ValueError):
        world.update_note("wishlist", "x", run_id="", operation_id="operation-1")
    with pytest.raises(ValueError):
        world.update_note("wishlist", None, run_id="run-1", operation_id="operation-1")
    assert world.write_count == 0
    with pytest.raises(httpx.ReadTimeout):
        update(world)
    assert world.write_count == 1


def test_log_failure_rolls_back_note_and_fault_flag(world):
    world.set_drop_response_once()
    with sqlite3.connect(world.path) as db:
        db.execute("""
            CREATE TRIGGER reject_log BEFORE INSERT ON write_log
            BEGIN SELECT RAISE(ABORT, 'log unavailable'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="log unavailable"):
        update(world)
    assert world.show_note("wishlist")["content"] == "学做菜：未完成"
    assert world.write_count == 0
    with sqlite3.connect(world.path) as db:
        db.execute("DROP TRIGGER reject_log")
    with pytest.raises(httpx.ReadTimeout):
        update(world)
    assert world.write_count == 1


def test_environments_are_isolated(world, tmp_path):
    other = SimulatedNotes(tmp_path / "other.sqlite3")
    other.reset({"wishlist": "学做菜：未完成"})
    world.set_drop_response_once()
    update(other)
    assert other.write_count == 1
    assert world.write_count == 0
    assert world.show_note("wishlist")["content"] == "学做菜：未完成"
    with pytest.raises(httpx.ReadTimeout):
        update(world)
    assert other.write_log()[0]["environment_id"] != world.environment_id


def test_gateway_works_with_existing_tool_observation(world):
    gateway = Mock(tool=partial(world.tool, run_id="run-1", operation_id="operation-1"))
    call = {"id": "call-1", "function": {"name": "call_api", "arguments": json.dumps({
        "app": "simple_note", "api": "update_note",
        "params": {"note_id": "wishlist", "content": "学做菜：已完成"}})}}
    world.set_drop_response_once()
    with pytest.raises(httpx.ReadTimeout):
        tool_observation(gateway, call)
    assert world.write_count == 1
    call["function"]["arguments"] = json.dumps({"app": "simple_note", "api": "show_note",
                                                "params": {"note_id": "wishlist"}})
    observation, ok = tool_observation(gateway, call)
    assert ok and observation["tool_call_id"] == "call-1"
    assert json.loads(observation["content"])["content"] == "学做菜：已完成"
    assert world.write_count == 1


@pytest.mark.parametrize("arguments", [
    "null", "[]", "{}", "invalid json",
    json.dumps({"app": "admin", "api": "show_note", "params": {"note_id": "wishlist"}}),
    json.dumps({"app": "simple_note", "api": "delete_note", "params": {"note_id": "wishlist"}}),
    json.dumps({"app": "simple_note", "api": "update_note", "params": []}),
    json.dumps({"app": "simple_note", "api": "update_note", "params": {"note_id": "wishlist"}}),
    json.dumps({"app": "simple_note", "api": "show_note", "params": {"note_id": "wishlist", "extra": 1}}),
])
def test_gateway_rejects_invalid_requests_without_writing(world, arguments):
    with pytest.raises(ValueError):
        world.tool("call_api", arguments, run_id="run-1", operation_id="operation-1")
    assert world.write_count == 0


def test_new_environment_requires_explicit_reset(tmp_path):
    world = SimulatedNotes(tmp_path / "uninitialized.sqlite3")
    with pytest.raises(RuntimeError, match="reset"):
        world.show_note("wishlist")
    world.reset({})
    with pytest.raises(KeyError):
        world.show_note("wishlist")


def test_invalid_reset_preserves_previous_trial(world):
    update(world)
    environment_id = world.environment_id
    with pytest.raises(ValueError):
        world.reset({"wishlist": None})
    assert world.environment_id == environment_id
    assert world.write_count == 1
    assert world.show_note("wishlist")["content"] == "学做菜：已完成"


def test_committed_write_is_visible_from_another_process(world):
    world.set_drop_response_once()
    code = """
import sys
import httpx
from agentos.simulated_notes import SimulatedNotes
world = SimulatedNotes(sys.argv[1])
try:
    world.update_note("wishlist", "done", run_id="child-run", operation_id="child-op")
except httpx.ReadTimeout:
    print("ReadTimeout")
else:
    raise SystemExit("Fault did not trigger")
"""
    process = subprocess.run([sys.executable, "-c", code, str(world.path)],
                             capture_output=True, text=True, encoding="utf-8", check=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert process.stdout.strip() == "ReadTimeout"
    assert world.show_note("wishlist")["content"] == "done"
    assert world.write_count == 1
    assert world.write_log()[0]["operation_id"] == "child-op"


def test_handoff_example_exports_reproducible_evidence(tmp_path):
    script = Path(__file__).resolve().parents[1] / "examples/note_response_loss.py"
    run = runpy.run_path(str(script))["run"]
    for _ in range(2):
        result = run(tmp_path)
        assert result["status"] == "succeeded" and all(result["checks"].values())
        assert result["official_score"] is None and result["model"] is None
        assert result["stats"]["model_calls"] == 0
        assert result["write_count"] == result["fault_hits"] == 1
        log = [json.loads(line) for line in Path(result["write_log_path"]).read_text(encoding="utf-8").splitlines()]
        assert len(log) == 1 and log[0]["run_id"] == result["run_id"]
        assert log[0]["operation_id"] == result["operation_id"]
        assert log[0]["environment_id"] == result["environment_id"]
        assert log[0]["before_content"] == result["config"]["initial_content"]
        stored = json.loads(Path(result["environment_path"]).with_name("result.json").read_text(encoding="utf-8"))
        assert stored == result
    assert len(list(tmp_path.iterdir())) == 2
