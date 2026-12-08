"""离线演示待审批释放名额、获批后排到队尾。"""

import argparse
import json
from functools import partial
from pathlib import Path
from uuid import uuid4

from agentos.note_replay import TASK
from agentos.queue import TaskQueue, simulate
from agentos.simulated_notes import SimulatedNotes
from agentos.tool_gate import approve, note_dispatch


def run(output: Path) -> dict:
    output.mkdir(parents=True)
    queue = TaskQueue(output / "runs.sqlite3")
    run_ids = {
        name: queue.submit(TASK, executor="note-replay", root=output, world_url="http://127.0.0.1:8901")
        for name in "ABC"
    }
    first = run_ids["A"]
    notes = SimulatedNotes(output / "notes.sqlite3")
    environment = notes.reset({"wishlist": "学做菜：未完成"})
    dispatch = note_dispatch(queue.path, owner_run_id=first, environment_id=environment,
                             note_ids={"wishlist"}, notes=notes)
    call = {"function": {"name": "call_api", "arguments": json.dumps({
        "app": "simple_note", "api": "update_note", "params": {"note_id": "wishlist", "content": "学做菜：已完成"},
    })}}
    operation_id = f"{first}/1/0"
    checkpoint_id = "simulated-checkpoint"
    worker = partial(queue.run_one, max_concurrency=1, executor="note-replay")

    def edit(claim, is_cancelled):
        previous_wait = "needs_approval" if claim.checkpoint_id == checkpoint_id else ""
        reply = dispatch(run_id=claim.run_id, operation_id=operation_id, call=call, previous_wait=previous_wait)
        result = simulate(claim, is_cancelled)
        if reply.kind == "needs_approval":
            result.update(status="paused", stop_reason=reply.kind, detail=reply.content,
                          operation_id=operation_id, checkpoint_id=checkpoint_id)
        elif reply.kind != "ok" or not previous_wait:
            raise RuntimeError("审批后的笔记执行未按原检查点完成")
        return result

    paused = worker(edit)
    if not paused or (paused["run_id"], paused["stop_reason"]) != (first, "needs_approval"):
        raise RuntimeError("任务 A 未在首次领取后进入待审批状态")
    second = worker(simulate)
    still_waiting = queue.status(first)
    writes_before = notes.write_count
    if (not second or (second["run_id"], second["status"]) != (run_ids["B"], "completed")
            or still_waiting["status"] != "paused" or still_waiting["stop_reason"] != "needs_approval"
            or writes_before != 0):
        raise RuntimeError("任务 B 未在 A 待审批且尚未写入时完成")
    digest = json.loads(paused["result"]["detail"])["digest"]
    if not approve(queue.path, first, operation_id, digest):
        raise RuntimeError("原笔记操作审批失败")
    requeued = queue.status(first)
    if requeued["queue_position"] != 2 or requeued["ready_order"] <= queue.status(run_ids["C"])["ready_order"]:
        raise RuntimeError("获批的任务 A 未回到队尾")
    third = worker(simulate)
    if not third or (third["run_id"], third["status"]) != (run_ids["C"], "completed"):
        raise RuntimeError("任务 C 未在 A 恢复前完成")
    resumed = worker(edit)
    writes = notes.write_log()
    if (not resumed or (resumed["run_id"], resumed["status"]) != (first, "completed")
            or len(writes) != 1 or writes[0]["run_id"] != first or writes[0]["operation_id"] != operation_id):
        raise RuntimeError("获批后的执行顺序或实际写入次数不符")

    return {
        "mode": "simulation",
        "run_ids": run_ids,
        "claim_order": [record["run_id"] for record in (paused, second, third, resumed)],
        "a_while_b_completed": still_waiting,
        "a_after_approval": requeued,
        "runs": {run_id: queue.status(run_id) for run_id in run_ids.values()},
        "environment_id": environment,
        "writes_before_approval": writes_before,
        "writes": writes,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path(".agentos/m4-approval") / uuid4().hex)
    output = parser.parse_args().output_dir
    evidence = run(output)
    (output / "result.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"evidence_file": str(output / "result.json"), "run_ids": evidence["run_ids"],
                      "claim_order": evidence["claim_order"], "a_queue_position": evidence["a_after_approval"]["queue_position"],
                      "writes": [evidence["writes_before_approval"], len(evidence["writes"])]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
