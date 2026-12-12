"""从独立 CLI 进程演示排队、取消与重启，并保存调度证据。"""

import json
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4


def run_scenario(agentos, db, *, cancel_middle):
    def command(*args):
        completed = subprocess.run(
            [agentos, "--db", str(db), *args], capture_output=True, encoding="utf-8", check=True,
        )
        return json.loads(completed.stdout)

    run_ids = {task: command("submit", task)["run_id"] for task in "ABC"}
    queued = [command("status", run_id) for run_id in run_ids.values()]
    if cancel_middle:
        command("cancel", run_ids["B"])
    first, = command("worker", "--simulate", "--once")
    rest = command("worker", "--simulate")
    final = [command("status", run_id) for run_id in run_ids.values()]
    order = [row["task_id"] for row in [first, *rest]]
    expected_order = ["A", "C"] if cancel_middle else ["A", "B", "C"]
    expected_status = ["completed", "cancelled" if cancel_middle else "completed", "completed"]
    positions = {row["task_id"]: row["queue_position"] for row in queued}
    if (list(positions.values()) != [1, 2, 3] or order != expected_order
            or [row["status"] for row in final] != expected_status):
        raise RuntimeError(f"Unexpected queue results in {db}")
    return {
        "database": str(db),
        "queue_positions": positions,
        "claim_order": order,
        "after_worker_restart": [row["task_id"] for row in rest],
        "runs": [
            {key: row[key] for key in ("task_id", "run_id", "status", "stop_reason", "queue_wait_seconds")}
            for row in final
        ],
    }


def main():
    agentos = shutil.which("agentos")
    if agentos is None:
        raise SystemExit("请使用 uv run --locked python examples/b2_queue.py")
    root = Path(".agentos/queue-demo") / uuid4().hex
    evidence = {
        "cancel_middle": run_scenario(agentos, root / "cancel.sqlite3", cancel_middle=True),
        "restart_worker": run_scenario(agentos, root / "restart.sqlite3", cancel_middle=False),
    }
    output = root / "result.json"
    output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"evidence_file": str(output), **evidence}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
