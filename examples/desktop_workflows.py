"""Desktop acceptance scenarios on the bundled, isolated sample workspace."""
from email import policy
from email.parser import BytesParser
import json
from zipfile import ZipFile

NOTE = "会议纪要/工程同步.md"
SHEET = "项目待办.csv"
BUNDLE = "交付材料.zip"
CALENDAR = "到期提醒.ics"
MESSAGE = "交付.eml"

# Each phrase is typed into the same desktop conversation. Only model decisions
# are scripted in offline mode; execution, confirmation and artifacts are real.
CASES = {
    "从工程同步纪要的下周行动导入两项待办，保留出处。": [
        ("read_file", dict(path=NOTE)),
        ("update_tasks", dict(items=[
            dict(title="复跑队列取消用例", owner="吴禹成", source=NOTE, line=7),
            dict(title="核对评测图表中的分母", owner="胡润泽", source=NOTE, line=8)]))],
    "把刚才那条复跑用例的待办改为进行中，截止日设为 2026-12-18。": [
        ("list_tasks", dict(owner="吴禹成", deliver=False)),
        ("update_tasks", dict(items=[dict(id=1, status="进行中", due="2026-12-18")]))],
    "列出任务板里进行中的待办。": [("list_tasks", dict(status="进行中", deliver=True))],
    "把工程同步纪要和项目待办表按类型复制到新目录“交付归档”。": [
        ("organize_files", dict(path="交付归档", files=[NOTE, SHEET]))],
    "将工程同步纪要和项目待办表打包为交付材料.zip，保留相对路径。": [
        ("pack_zip", dict(path=BUNDLE, files=[NOTE, SHEET]))],
    "查看刚才那个压缩包的成员。": [("list_zip", dict(path=BUNDLE, deliver=True))],
    "只从这个包提取工程同步纪要，存入新目录“纪要节选”。": [
        ("list_zip", dict(path=BUNDLE, deliver=False)),
        ("extract_zip", dict(path="纪要节选", source=BUNDLE, members=[NOTE]))],
    "把刚才设好截止日的待办导出为到期提醒.ics，提前一天提醒。": [
        ("list_tasks", dict(owner="吴禹成", deliver=False)),
        ("export_calendar", dict(path=CALENDAR, events=[dict(task_id=1, remind_minutes=1440)]))],
    "起草一封请组员核对材料的邮件，附件用刚才的 ZIP 和日历，收件人留空，保存为交付.eml。": [
        ("draft_email", dict(path=MESSAGE, to=[], subject="请核对交付材料", body="请核对附件中的工程纪要、项目待办和到期提醒。",
                             attachments=[BUNDLE, CALENDAR]))],
}


def model_call(messages, fixed_call):
    task = json.loads(messages[1]["content"])
    prompt = task["instruction"]
    if prompt != next(iter(CASES)):
        assert task["conversation_history"], "上轮上下文缺失"
    step = sum(m["role"] == "tool" for m in messages)
    name, args = CASES[prompt][step]
    return fixed_call(name, **args)


def exercise(p, workspace):
    p.click('[data-example-group="office"]')
    p.wait("document.querySelectorAll('.example-card').length === 6")
    p.click('.example-card')
    p.wait("document.querySelector('#prompt').value.includes('导入任务板')")
    source = {n: (workspace / n).read_bytes() for n in (NOTE, SHEET)}
    for index, (prompt, steps) in enumerate(CASES.items()):
        if index == 0:
            rid = p.submit(prompt)
        else:
            previous = rid
            p.input("#prompt", prompt)
            p.click(".send")
            p.wait(f"S.id !== '{previous}' && !S.working")
            rid = p.js("S.id")
        action, args = steps[-1]
        if action not in {"list_zip", "list_tasks"}:
            p.state("needs_approval")
            assert p.js("S.data.record.proposal.action") == action
            assert p.js("!!document.querySelector('[data-act=approve]')")
            if "path" in args:
                assert not (workspace / args["path"]).exists()
            if action == "draft_email":
                p.frame("mail-approval")
            p.click('[data-act="approve"]')
        output = p.done(action, rid, "completed")["output"]
        if action == "list_tasks":
            assert [(r["owner"], r["due"]) for r in output["items"]] == [("吴禹成", "2026-12-18")]
            p.click('.actions [data-go="board"]')
            p.wait("S.page==='board' && !S.working && document.querySelectorAll('tbody tr').length===2")
            assert "进行中" in p.js("document.querySelector('tbody').innerText")
            p.frame("task-board")
            p.click(".recent-scroll [data-run]")
            p.wait(f"S.page==='task' && S.id==='{rid}' && !S.working")
        if action == "list_zip":
            assert NOTE in output["preview"] and SHEET in output["preview"]
        if action == "draft_email":
            p.click('[data-act="result"]')
            p.wait("S.overlay && !!document.querySelector('.reader')")
            assert all(name in p.js("document.querySelector('.reader').innerText") for name in (BUNDLE, CALENDAR))
            p.frame("mail-preview")
            p.close_drawer()

    with ZipFile(workspace / BUNDLE) as archive:
        assert {n: archive.read(n) for n in archive.namelist()} == source
    assert (workspace / "纪要节选" / NOTE).read_bytes() == source[NOTE]
    assert not (workspace / "纪要节选" / SHEET).exists()
    for n, category in ((NOTE, "文档"), (SHEET, "表格")):
        assert (workspace / "交付归档" / category / n).read_bytes() == (workspace / n).read_bytes() == source[n]
    cal = (workspace / CALENDAR).read_text(encoding="utf-8")
    assert "DTSTART;VALUE=DATE:20261218" in cal and "TRIGGER:-PT1440M" in cal
    msg = BytesParser(policy=policy.default).parsebytes((workspace / MESSAGE).read_bytes())
    assert msg["X-Unsent"] == "1" and not msg["To"]
    assert {a.get_filename(): a.get_payload(decode=True) for a in msg.iter_attachments()} == {
        n: (workspace / n).read_bytes() for n in (BUNDLE, CALENDAR)}
