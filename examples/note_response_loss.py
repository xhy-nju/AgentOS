"""首周离线交接：复现调用超时但笔记已写入一次。"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from uuid import uuid4

import httpx

from agentos.simulated_notes import FAULT_POINT, SimulatedNotes


def run(output):
    # 每次实验单独建目录，保留历史证据。
    run_id = uuid4().hex
    operation_id = "complete-cooking-item"
    directory = output / run_id
    directory.mkdir(parents=True, exist_ok=False)
    world = SimulatedNotes(directory / "notes.sqlite3")
    environment_id = world.reset({"wishlist": "学做菜：未完成"})
    world.set_drop_response_once()
    arguments = json.dumps({"app": "simple_note", "api": "update_note", "params": {
        "note_id": "wishlist", "content": "学做菜：已完成"}}, ensure_ascii=False)
    started_at = datetime.now(timezone.utc).isoformat()
    started = time.perf_counter()
    try:
        world.tool("call_api", arguments, run_id=run_id, operation_id=operation_id)
    except httpx.ReadTimeout:
        caller_result = "ReadTimeout"
    else:
        raise AssertionError("The configured response-loss fault did not trigger.")

    # 打开原环境核验，避免重置或重复写入。
    reopened = SimulatedNotes(world.path)
    note = reopened.tool("call_api", json.dumps({"app": "simple_note", "api": "show_note",
                         "params": {"note_id": "wishlist"}}), run_id=run_id, operation_id="verify-note")
    writes = reopened.write_log()
    checks = {"caller_timed_out": caller_result == "ReadTimeout",
              "same_environment": reopened.environment_id == environment_id,
              "content_changed": note["content"] == "学做菜：已完成",
              "exactly_one_write": reopened.write_count == len(writes) == 1,
              "fault_hit_after_commit": len(writes) == 1 and writes[0]["fault_point"] == FAULT_POINT}
    result = {"run_id": run_id, "operation_id": operation_id, "environment_id": environment_id,
              "task_id": "simulated-note-wishlist", "mode": "simulation", "model": None,
              "started_at": started_at,
              "config": {"fault_point": FAULT_POINT, "initial_content": "学做菜：未完成",
                         "target_content": "学做菜：已完成"},
              "status": "succeeded" if all(checks.values()) else "failed",
              "stop_reason": "response_loss_verified" if all(checks.values()) else "verification_failed",
              "caller_result": caller_result, "note": note, "write_count": reopened.write_count,
              "fault_hits": sum(row["response_dropped"] for row in writes),
              "stats": {"model_calls": 0, "tool_calls": 2, "prompt_tokens": 0, "completion_tokens": 0},
              "elapsed_seconds": round(time.perf_counter() - started, 6),
              "official_score": None, "checks": checks, "environment_path": str(world.path),
              "write_log_path": str((directory / "writes.jsonl").resolve())}
    (directory / "writes.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in writes), encoding="utf-8")
    (directory / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="胡润泽第一周：写入成功后丢响应的离线交接示例")
    parser.add_argument("--output", type=Path, default=Path(".agentos/note-response-loss"))
    args = parser.parse_args(argv)
    result = run(args.output)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "succeeded" else 1


if __name__ == "__main__":
    raise SystemExit(main())
