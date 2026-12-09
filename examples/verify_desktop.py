"""Run the real WebView2 workbench on an isolated copy. --online uses the configured API."""

import argparse
import base64
from contextlib import ExitStack
import ctypes
import json
from pathlib import Path
import socket
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import webview
import httpx
import websocket

from agentos.desktop import launch
from agentos.desktop_service import prepare_sample
from agentos.local_files import LocalWorld


def has_viewer(filename):
    """Check only window titles for the requested sample; avoid touching existing editors."""
    matched = []
    user32 = ctypes.windll.user32

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def check(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, title, len(title))
            if filename in title.value and ("Notepad" in title.value or "记事本" in title.value):
                matched.append(True)
        return True

    user32.EnumWindows(check, 0)
    return bool(matched)


class DesktopProbe:
    """Drive this isolated acceptance window through its loopback debugging session."""

    def __init__(self, batch):
        self.batch = batch
        self.channel = None
        self.sequence = 0
        self.records = []
        self.frames = {}

    def attach(self, port):
        with httpx.Client(trust_env=False, timeout=2) as client:
            deadline = monotonic() + 35
            while monotonic() < deadline:
                try:
                    targets = client.get(f"http://127.0.0.1:{port}/json/list").json()
                    page = next(t for t in targets if "desktop_ui/index.html" in t["url"])
                    self.channel = websocket.create_connection(
                        page["webSocketDebuggerUrl"],
                        timeout=10,
                        suppress_origin=True,
                        http_no_proxy=["localhost", "127.0.0.1"],
                    )
                    return
                except (httpx.HTTPError, StopIteration):
                    sleep(0.2)
        raise RuntimeError("无法连接验收窗口")

    def protocol(self, method, args):
        self.sequence += 1
        self.channel.send(json.dumps({"id": self.sequence, "method": method, "params": args}))
        while True:
            reply = json.loads(self.channel.recv())
            if reply.get("id") == self.sequence:
                if "error" in reply:
                    raise RuntimeError(reply["error"])
                return reply["result"]

    def js(self, expression):
        res = self.protocol("Runtime.evaluate", {"expression": expression, "returnByValue": True})
        if "exceptionDetails" in res:
            raise AssertionError(
                res["exceptionDetails"].get("exception", {}).get("description", expression)
            )
        return res["result"].get("value")

    def wait(self, expr, seconds=35):
        deadline = monotonic() + seconds
        while monotonic() < deadline:
            if self.js(expr):
                return
            sleep(0.12)
        raise AssertionError(f"{expr} timed out: {self.js('document.body.innerText.slice(-1200)')}")

    def click(self, selector):
        loc = "document.querySelector(" + json.dumps(selector) + ")"
        self.wait(f"!!{loc} && !{loc}.disabled && !S.working")
        self.js(f"{loc}.click()")

    def input(self, selector, text):
        self.js(
            "((el,v)=>{el.value=v;el.dispatchEvent(new Event('input',{bubbles:true}))})"
            f"(document.querySelector({json.dumps(selector)}), {json.dumps(text)})"
        )

    def frame(self, name):
        # Wait for the same font/image/layout readiness used by the design exporter.
        self.wait(
            "document.fonts.status==='loaded' && [...document.images].every(i=>i.complete&&i.naturalWidth)"
        )
        shot = self.protocol(
            "Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False}
        )
        (self.batch / "frames" / (name + ".png")).write_bytes(base64.b64decode(shot["data"]))
        self.frames[name] = self.js(
            """Object.fromEntries(['aside','.topbar','.inner','h1','.composer',
            '.card.pad','.ask','.drawer','.modal','.actions .primary'].map(s=>[s,document.querySelector(s)])
            .filter(([,e])=>e).map(([s,e])=>{let r=e.getBoundingClientRect();return [s,[r.x,r.y,r.width,r.height].map(Math.round)]}))"""
        )
        self.save()
        print("frame", name, flush=True)

    def save(self):
        (self.batch / "verified.json").write_text(
            json.dumps({"runs": self.records, "frames": self.frames}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def home(self):
        self.click(".newtask")
        self.wait("S.page==='home' && !S.working")

    def submit(self, prompt, draft_frame=False):
        self.home()
        self.input("#prompt", prompt)
        if draft_frame:
            self.frame("03-compose")
        self.click(".send")
        self.wait("S.page==='task' && !!S.id && !S.working")
        return self.js("S.id")

    def state(self, expected):
        terminal = [
            "needs_approval",
            "needs_review",
            "completed",
            "cancelled",
            "failed",
            "denied",
            "stopped",
        ]
        self.wait(
            f"!S.working && !!S.data.record && ([{json.dumps(expected)},...{json.dumps(terminal)}].includes(stateOf(S.data.record)))",
            255,
        )
        seen = self.js("stateOf(S.data.record)")
        assert seen == expected, (expected, seen, self.js("S.data.record.stop_reason"))

    def done(self, case, run_id, expected):
        self.state(expected)
        row = self.js("S.data.record")
        assert row["run_id"] == run_id
        self.records.append(
            {
                "case": case,
                "id": run_id,
                "status": row["status"],
                "reason": row["stop_reason"],
                "stats": (row["result"] or {}).get("stats"),
                "output": row["output"],
            }
        )
        self.save()
        return row

    def close_drawer(self):
        self.click('[data-act="dismiss"]')
        self.wait("!S.overlay")


def online(p, workspace):
    note = workspace / "购物清单.md"
    before = note.read_bytes()
    prompt = "把购物清单里的牛奶标记为已购买，其他条目保持原样。"
    p.frame("23-first")
    p.click('[data-go="folder"]')
    p.wait("S.overlay==='folder'")
    p.frame("21-folder")
    p.click('[data-go="use"]')
    p.wait("S.page==='files' && !!S.file")
    p.click('[data-select="购物清单.md"]')
    p.wait("S.file?.path==='购物清单.md' && !S.working")
    p.frame("02-files")
    for cancel in [True, False]:
        rid = p.submit(prompt, draft_frame=not cancel)
        p.state("needs_approval")
        assert note.read_bytes() == before
        proposal = p.js("S.data.record.proposal")
        assert proposal["path"] == note.name and "+- [x] 牛奶" in proposal["diff"]
        p.frame("06-approval")
        p.click('[data-act="proposal"]')
        p.wait("S.fullProposal && !S.working")
        assert "燕麦片" in p.js("document.querySelector('.diffbody').innerText")
        p.click('[data-act="proposal"]')
        p.click('[data-go="cancel"]' if cancel else '[data-act="approve"]')
        p.done("cancel" if cancel else "note", rid, "cancelled" if cancel else "completed")
        assert note.read_bytes() == (
            before if cancel else before.replace("- [ ] 牛奶".encode(), "- [x] 牛奶".encode())
        )
        p.frame("13-cancel" if cancel else "07-note")
    p.click('[data-act="logs"]')
    p.wait("S.overlay==='logs'")
    assert rid in p.js("document.querySelector('.drawer').innerText")
    p.frame("17-log")
    p.close_drawer()
    rid = p.submit("哪些东西还没买？从购物清单中只摘出对应的原文。")
    row = p.done("query", rid, "completed")
    assert row["output"]["count"] == 2 and all(
        s in row["output"]["preview"] for s in ["苹果", "咖啡豆"]
    )
    p.frame("08-query")
    table = workspace / "项目待办.csv"
    original = table.read_bytes()
    for owner, expected, frame in [
        ("徐航宇", ["核对故障日志", "准备演示讲稿"], "09-csv"),
        ("王嘉乐", ["校对图表", "整理工具目录"], "10-csv-alt"),
    ]:
        prompt = f"找出项目待办表中{owner}还没完成的事项，按截止日期升序排列。"
        if owner == "王嘉乐":
            p.click('[data-act="edit"]')
            p.wait("S.page==='home' && !S.working")
            p.input("#prompt", prompt)
            p.click(".send")
            p.wait("S.page==='task' && !S.working")
            rid = p.js("S.id")
        else:
            rid = p.submit(prompt)
        row = p.done(owner, rid, "completed")
        assert table.read_bytes() == original and row["output"]["count"] == 2
        assert (
            p.js("[...document.querySelectorAll('tbody tr')].map(r=>r.cells[0].innerText)") == expected
        )
        p.frame(frame)
    rid = p.submit("把会议纪要里的下周行动整理成下周行动.md，每项注明出处。")
    p.state("needs_approval")
    dest = workspace / "下周行动.md"
    assert not dest.exists()
    p.frame("11-summary-approval")
    p.click('[data-act="proposal"]')
    p.wait("S.fullProposal && !S.working")
    assert "#L" in p.js("document.querySelector('.diffbody').innerText")
    p.click('[data-act="proposal"]')
    p.click('[data-act="approve"]')
    row = p.done("summary", rid, "completed")
    out = row["output"]
    assert dest.read_text(encoding="utf-8") == out["preview"]
    actual = {(c["source"], c["line"]) for c in out["citations"]}
    assert actual == {(f"会议纪要/{n}.md", i) for n in ["产品讨论", "工程同步"] for i in [7, 8]}
    p.frame("12-summary")
    idx = next(
        i
        for i, c in enumerate(out["citations"])
        if c["source"].endswith("产品讨论.md") and c["line"] == 8
    )
    p.click(f'[data-source="{idx}"]')
    p.wait("S.overlay==='source'")
    assert "走查笔记审批流程" in p.js("document.querySelector('.highlight').innerText")
    p.frame("18-source")
    p.close_drawer()
    p.click('[data-act="result"]')
    p.wait("S.overlay==='output'")
    assert p.js("S.reader.text") == out["preview"]
    p.frame("22-output")
    p.click('[data-act="external"]')
    deadline = monotonic() + 10
    while not has_viewer(dest.name) and monotonic() < deadline:
        sleep(0.2)
    assert has_viewer(dest.name), "Windows 记事本没有打开样例结果"
    p.close_drawer()
    p.click('[data-go="history"]')
    p.wait("S.page==='history'")
    p.frame("16-history")
    p.input("#search", rid)
    p.wait("document.querySelectorAll('.historyList button').length===1")
    p.frame("24-search")
    p.click(".historyList button")
    p.wait(f"S.page==='task' && S.id==='{rid}'")
    p.home()
    p.frame("01-home")


def fixed_call(name, **args):
    return {
        "role": "assistant",
        "tool_calls": [
            {
                "id": uuid4().hex,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }
        ],
    }, {}


def offline(p, workspace, release):
    # Occupy the single worker so the next submission really waits in SQLite.
    p.submit("占用单个工作名额")
    p.state("running")
    rid = p.submit("未经授权的工具")
    p.state("queued")
    p.frame("04-queued")
    release.set()
    p.done("denied", rid, "denied")
    p.frame("20-denied")
    rid = p.submit("重复读取直到预算耗尽")
    p.state("running")
    p.frame("05-running")
    p.done("budget", rid, "stopped")
    assert p.js("S.data.record.stop_reason") == "step_budget"
    p.frame("19-budget")
    note = workspace / "购物清单.md"
    for stale in [True, False]:
        rid = p.submit("审批后外部改动" if stale else "写后核验超时")
        p.state("needs_approval")
        if stale:
            note.write_bytes(note.read_bytes() + "\n- [ ] 牛皮纸\n".encode())
        p.click('[data-act="approve"]')
        p.done("stale" if stale else "review", rid, "failed" if stale else "needs_review")
        assert ("[ ] 牛奶" if stale else "[x] 牛奶") in note.read_text(encoding="utf-8")
        p.frame("14-error" if stale else "15-review")


def verify(base, online_mode):
    from sys import stderr

    batch = base.resolve() / uuid4().hex
    (batch / "frames").mkdir(parents=True)
    print("Batch", batch, flush=True)
    workspace = prepare_sample(batch)
    release = Event()

    def model(messages):
        instruction = json.loads(messages[1]["content"])["instruction"]
        if "占用" in instruction:
            release.wait(60)
            return fixed_call("explain_failure", reason="已释放测试工作名额")
        if "授权" in instruction:
            return fixed_call("unregistered_tool")
        if "预算" in instruction:
            sleep(0.35)
            return fixed_call("list_files")
        if not any(m["role"] == "tool" for m in messages):
            return fixed_call("read_file", path="购物清单.md")
        return fixed_call("edit_note", path="购物清单.md", old_line="- [ ] 牛奶", new_line="- [x] 牛奶")

    original = LocalWorld.dispatch

    def response_loss(world, **kwargs):
        reply = original(world, **kwargs)
        if (
            "核验超时" in world.task_id
            and kwargs["previous_wait"] == "needs_approval"
            and reply.kind == "ok"
        ):
            raise TimeoutError("验收注入的写后响应丢失")
        return reply

    errors = []
    with ExitStack() as stack:
        if not online_mode:
            stack.enter_context(patch.object(LocalWorld, "dispatch", response_loss))
        window = launch(batch / "state", workspace, model_call=None if online_mode else model)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        webview.settings["REMOTE_DEBUGGING_PORT"] = port
        probe = DesktopProbe(batch)

        def exercise():
            try:
                probe.attach(port)
                probe.wait(
                    "typeof S!=='undefined' && !!S.data && !!document.querySelector('.hero')", 30
                )
                probe.protocol(
                    "Emulation.setDeviceMetricsOverride",
                    dict(width=1440, height=900, deviceScaleFactor=2, mobile=False),
                )
                (online(probe, workspace) if online_mode else offline(probe, workspace, release))
                print("Verified", batch / "verified.json", flush=True)
            except Exception as exc:
                errors.append(exc)
                print(repr(exc), file=stderr, flush=True)
                try:
                    print(
                        probe.js("document.body.innerText")
                        .encode("ascii", "backslashreplace")
                        .decode(),
                        file=stderr,
                    )
                except Exception:
                    pass
            finally:
                release.set()
                if probe.channel:
                    probe.channel.close()
                window.destroy()

        webview.start(exercise, gui="edgechromium")
    if errors:
        raise errors[0]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--online", action="store_true")
    mode.add_argument("--faults", action="store_true")
    parser.add_argument("--output", type=Path, default=Path(".agentos/desktop-acceptance"))
    options = parser.parse_args()
    verify(options.output, options.online)
