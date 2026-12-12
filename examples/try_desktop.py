"""Try the real Windows CSV workflow with two fixed, offline tool decisions per turn."""
import json
from pathlib import Path
from tempfile import mkdtemp

from agentos import desktop


SOURCE = "活动报名.csv"
TARGET = "已确认报名.csv"
STATS = ("统计报名", "从活动报名.csv 中筛选状态为确认的记录，按活动分组，分别统计记录条数以及人数合计。")
EXPORT = ("导出明细", "把刚才纳入统计的原始明细按日期升序，另存为已确认报名.csv。")


def prepare(base):
    base.mkdir(parents=True, exist_ok=True)
    batch = Path(mkdtemp(prefix="try-", dir=base)).resolve()
    root = batch / "报名演示"
    root.mkdir()
    (root / SOURCE).write_text(
        "活动,状态,人数,日期\n读书会,确认,2,2026-12-07\n分享会,确认,5,2026-12-06\n"
        "读书会,取消,7,2026-12-05\n读书会,确认,3,2026-12-08\n",
        encoding="utf-8-sig", newline="\n",
    )
    return batch, root


def replay(messages):
    task = json.loads(messages[1]["content"])
    instruction = task["instruction"]
    ready = any(turn["user"] in STATS and turn["status"] == "completed"
                for turn in task.get("conversation_history", []))
    if instruction not in STATS and not (ready and instruction in EXPORT):
        hint = "离线演示只支持两条指令。先发送“统计报名”，再在同一对话中发送“导出明细”。"
        return {"role": "assistant", "content": hint}, {}
    filters = [{"column": "状态", "values": ["确认"]}]
    if messages[-1]["role"] != "tool":
        action, args = "read_file", {"path": SOURCE}
    elif instruction in STATS:
        action = "aggregate_csv"
        args = dict(path=SOURCE, filters=filters, group_by="活动", sum_column="人数", deliver=True)
    else:
        action = "export_csv"
        args = dict(source=SOURCE, path=TARGET, filters=filters, sort_by="日期", descending=False)
    call = {"id": action, "type": "function", "function": {"name": action, "arguments": json.dumps(args)}}
    return {"role": "assistant", "tool_calls": [call]}, {}


def main():
    import webview

    batch, root = prepare(Path(".agentos"))
    print(f"离线演示目录：{root}\n先发送“统计报名”，再在同一对话中发送“导出明细”，核对后确认创建。")
    desktop.launch(batch, root, model_call=replay, trial=True)
    webview.start(gui="edgechromium", private_mode=True, storage_path=str(batch / "profile"))


if __name__ == "__main__":
    main()
