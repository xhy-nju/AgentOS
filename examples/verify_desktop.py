"""Opt-in Windows acceptance using the visible desktop and the configured model on sample files."""
import argparse
import json
from pathlib import Path
from tkinter import ttk
from time import monotonic
from uuid import uuid4

from agentos.desktop import launch
from agentos.desktop_service import prepare_sample
from agentos.local_files import read_data


def verify(base):
    batch = base.resolve() / uuid4().hex
    batch.mkdir(parents=True)
    workspace = prepare_sample(batch)
    # Change names and data so the acceptance exercises the user's actual files.
    note = workspace / "出行物品.md"
    (workspace / "购物清单.md").rename(note)
    original = "# 出行物品\n\n- [ ] 转接头\n- [ ] 充电线\n- [x] 钱包\n"
    note.write_bytes(original.encode("utf-8-sig"))
    (workspace / "项目待办.csv").rename(workspace / "团队安排.csv")
    (workspace / "会议纪要").rename(workspace / "讨论记录")
    app = launch(batch / "state", workspace)
    cases = [
        ("cancel", "出行物品.md 中，帮我勾选充电线。"),
        ("note", "我已经买好转接头了，请在出行物品这份笔记里勾上它，保留其他行。"),
        ("query", "出行物品笔记里还有哪些东西没勾选？只显示对应原文。"),
        ("xu", "团队安排.csv 里徐航宇还有哪些没做完的事？按最早截止的排在前面。"),
        ("wang", "改查王嘉乐，在团队安排.csv 找他未完成的任务，仍按截止日从早到晚排列。"),
        ("summary", "阅读讨论记录目录里的所有纪要，把下周行动整理成 下周安排.md，每项注明纪要出处。"),
    ]
    evidence = []
    started = monotonic()
    index = 0
    run_id = None
    approved = False
    failure = []

    def record_case(name, record):
        state = record["status"]
        assert state == ("cancelled" if name == "cancel" else "completed"), (
            state, record["stop_reason"], (record["result"] or {}).get("detail"), record["events"][-2:])
        output = record["output"]
        if name == "cancel":
            assert note.read_bytes() == original.encode("utf-8-sig") and output is None
        elif name == "note":
            assert note.read_bytes() == original.replace("[ ] 转接头", "[x] 转接头").encode("utf-8-sig")
            assert output["path"] == note.name and app.open_btn is not None
        elif name == "query":
            assert output["kind"] == "excerpt" and output["preview"] == "第 4 行　- [ ] 充电线"
            assert note.read_bytes() == original.replace("[ ] 转接头", "[x] 转接头").encode("utf-8-sig")
        elif name in ("xu", "wang"):
            expected = ["核对故障日志", "准备演示讲稿"] if name == "xu" else ["校对图表", "整理工具目录"]
            assert [row["事项"] for row in output["rows"]] == expected and output["count"] == 2
            cells = [w for section in app.body.winfo_children() for w in section.winfo_children()
                     if isinstance(w, ttk.Treeview)]
            tree, = cells
            displayed = [tree.item(item, "values")[0] for item in tree.get_children()]
            assert displayed == expected, (run_id, app.active, displayed, expected)
        else:
            assert output["path"] == "下周安排.md"
            text = read_data(workspace / output["path"])[1]
            lines = [line for line in text.splitlines() if line.startswith("- [ ]")]
            assert text == output["preview"] and len(lines) == 4 and app.open_btn is not None
            for term, source in [("演示讲稿", "产品讨论"), ("审批流程", "产品讨论"),
                                 ("取消用例", "工程同步"), ("评测图表", "工程同步")]:
                assert any(term in line and source in line and "行" in line for line in lines)
        evidence.append({"case": name, "run_id": run_id, "status": state, "stop": record["stop_reason"],
                         "file": output["path"] if output else None, "operations": [e["action"] for e in record["events"]],
                         "stats": (record["result"] or {}).get("stats"), "result": output})
        (batch / "verified.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print(name, state, run_id, flush=True)

    def step():
        nonlocal index, started, run_id, approved
        try:
            if monotonic() - started > 275:
                raise TimeoutError("Desktop acceptance timed out")
            name, prompt = cases[index]
            if run_id is None:
                app.new_btn.invoke()
                app.input.insert("1.0", prompt)
                app.send_btn.invoke()
                run_id = app.active
                assert run_id
            record = app.service.details(run_id)
            # Render after reading the state under test. A worker can reach its
            # approval pause between two independent UI/database reads.
            app.refresh()
            assert app.active == run_id, (run_id, app.active)
            if record["proposal"] and not approved:
                assert app.confirm_btn and app.cancel_btn and record["proposal"]["diff"]
                if name in ("cancel", "note"):
                    assert note.read_bytes() == original.encode("utf-8-sig")
                elif name == "summary":
                    assert not (workspace / "下周安排.md").exists()
                (app.cancel_btn if name == "cancel" else app.confirm_btn).invoke()
                approved = True
            elif record["status"] not in ("queued", "running", "paused"):
                record_case(name, record)
                index += 1
                run_id, approved, started = None, False, monotonic()
                if index == len(cases):
                    assert len(app.service.queue.workspace_runs(workspace)) == len(cases)
                    app.search.set(evidence[1]["run_id"])
                    app.find_run()
                    assert app.active == evidence[1]["run_id"] and app.open_btn is not None
                    app.close()
                    return
            elif record["status"] == "paused" and not record["proposal"]:
                raise AssertionError(record["stop_reason"])
        except Exception as exc:
            failure.append(exc)
            app.close()
            return
        app.root.after(280, step)

    app.root.after(400, step)
    app.root.mainloop()
    if failure:
        raise failure[0]
    print("Evidence:", batch / "verified.json", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--online", action="store_true", required=True, help="Use configured paid API on synthetic examples")
    parser.add_argument("--output", type=Path, default=Path(".agentos/desktop-acceptance"))
    verify(parser.parse_args().output)
