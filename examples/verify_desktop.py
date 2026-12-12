"""Run the real WebView2 workbench on an isolated copy. --online uses the configured API."""

import argparse
import base64
import csv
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
from agentos.queue import TaskQueue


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
                        timeout=45,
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
            p.wait("S.page==='task' && !S.working && !!document.querySelector('#prompt').value")
            p.input("#prompt", "换成王嘉乐，其他条件不变。")
            p.click(".send")
            p.wait(f"S.page==='task' && S.id!=='{rid}' && !S.working && S.data.turns.length===2")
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
    verify_summary(p, workspace, rid)


def verify_summary(p, workspace, rid):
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


def check_home_layout(p, window):
    geometry = """[...document.querySelectorAll('.hero h1,.composer,.example-card:first-child')].map(el => {
        const {x, y, width, height, bottom} = el.getBoundingClientRect(); return [x, y, width, height, bottom];
    })"""
    settled = """(() => { const panel = document.querySelector('.home-viewport');
        return parseFloat(panel.style.width) === panel.parentElement.clientWidth &&
            !panel.getAnimations({subtree:true}).length; })()"""
    p.protocol("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-reduced-motion", "value": "no-preference"}]})
    p.wait(settled)
    normal = p.js(geometry)
    # Match the screenshot's desktop viewport at 150% Windows display scaling.
    p.protocol("Emulation.setDeviceMetricsOverride",
               dict(width=1706, height=1066, deviceScaleFactor=1.5, mobile=False))
    p.wait(settled)
    p.input("#prompt", "保留这段草稿")
    p.js("""window.livePrompt = document.querySelector('#prompt');
        window.liveTrack = document.querySelector('#example-track');
        liveTrack.scrollLeft = 96;
        window.modeFrames = [];
        function recordLayout() {
            modeFrames.push([document.querySelector('.composer').offsetWidth,
                liveTrack.firstElementChild.offsetWidth, document.querySelector('h1').getBoundingClientRect().y]);
            window.modeFrame = requestAnimationFrame(recordLayout);
        }
        recordLayout();""")
    wide = p.js(geometry)
    p.click('[data-window="maximize"]')
    p.wait("!!document.querySelector('main.home.maximized') && !S.working")
    p.wait(settled)
    maximized = p.js(geometry)
    assert maximized[1][2] > wide[1][2]
    assert maximized[2][4] > wide[2][4] + 75
    assert maximized[2][4] < p.js("innerHeight") and p.js("document.scrollingElement.scrollHeight === innerHeight")
    p.frame("最大化首页")
    def verify_motion():
        frames = p.js("modeFrames")
        for i, (start, end) in enumerate(zip(
            (wide[1][2], wide[2][2], wide[0][1]),
            (maximized[1][2], maximized[2][2], maximized[0][1]),
        )):
            low, high = sorted((start, end))
            assert len({row[i] for row in frames if low + 1 < row[i] < high - 1}) >= 3, frames

    verify_motion()
    p.js("modeFrames.length = 0")
    p.click('[data-window="maximize"]')
    p.wait("!S.data.maximized && !S.working")
    p.wait(settled)
    assert p.js(geometry) == wide
    verify_motion()
    p.js("cancelAnimationFrame(modeFrame)")
    # Reverse in mid-flight, then exercise native window changes with motion disabled.
    p.click('[data-window="maximize"]')
    p.wait("S.data.maximized && !S.working && document.querySelector('.homeInner').getAnimations({subtree:true}).length")
    p.click('[data-window="maximize"]')
    p.wait("!S.data.maximized && !S.working")
    p.wait(settled)
    assert p.js(geometry) == wide
    p.protocol("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]})
    window.maximize()
    p.wait("S.data.maximized")
    assert p.js(settled) and p.js(geometry) == maximized
    window.restore()
    p.wait("!S.data.maximized")
    assert p.js(settled) and p.js(geometry) == wide
    assert p.js("""liveTrack === document.querySelector('#example-track') && liveTrack.scrollLeft === 96 &&
        livePrompt === document.querySelector('#prompt') && livePrompt.value === '保留这段草稿'""")
    p.input("#prompt", "")
    p.js("liveTrack.scrollLeft = 0")
    p.protocol("Emulation.setDeviceMetricsOverride",
               dict(width=1440, height=900, deviceScaleFactor=2, mobile=False))
    p.wait(settled)
    assert p.js(geometry) == normal
    p.protocol("Emulation.setEmulatedMedia", {"features": []})


def check_workspace_navigation(p, window):
    p.wait("document.querySelectorAll('.example-card').length === 7")
    p.js("""window.cardArt = new Image();
        cardArt.src = getComputedStyle(document.querySelector('.example-art')).backgroundImage.slice(5, -2)""")
    p.wait("cardArt.complete && cardArt.naturalWidth > 0")
    p.frame("首页示例轮播")
    check_home_layout(p, window)
    track = "document.getElementById('example-track')"
    x, y = p.js(f"""(() => {{ const r = {track}.getBoundingClientRect();
        return [Math.round(r.x + 60), Math.round(r.y + 45)]; }})()""")
    p.protocol("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-reduced-motion", "value": "no-preference"}]})
    p.js(f"""window.cardPositions = []; window.wheelDistances = [];
        {track}.addEventListener('wheel', e => wheelDistances.push(e.deltaY), {{ passive:true }});
        {track}.addEventListener('scroll', e => cardPositions.push(e.currentTarget.scrollLeft));""")
    for _ in range(2):
        p.protocol("Input.dispatchMouseEvent", dict(type="mouseWheel", x=x, y=y, deltaX=0, deltaY=120))
    p.wait("wheelDistances.length === 2", seconds=5)
    p.js("render()")
    distance = p.js("wheelDistances[0] + wheelDistances[1]")
    p.wait(f"Math.abs({track}.scrollLeft - {distance}) < 1", seconds=5)
    assert p.js("window.scrollY === 0")
    assert p.js("new Set(cardPositions.filter(x => x > 0 && x < 239)).size >= 3")
    p.click('[data-slide="-1"]')
    p.wait('document.querySelector(\'[data-slide="-1"]\').disabled')
    p.click('[data-slide="1"]')
    p.wait(f"{track}.scrollLeft > 20")
    distance_to_end = p.js(f"{track}.scrollWidth - {track}.clientWidth")
    p.protocol("Input.dispatchMouseEvent", dict(type="mouseWheel", x=x, y=y, deltaX=0, deltaY=distance_to_end))
    p.wait('document.querySelector(\'[data-slide="1"]\').disabled')
    p.protocol("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]})
    assert p.js(f"""(() => {{
        const t = {track}, before = t.scrollLeft;
        t.dispatchEvent(new WheelEvent('wheel', {{deltaY:-48, cancelable:true}}));
        return Math.abs(before - t.scrollLeft - 48) < 1;
    }})()""")
    p.protocol("Emulation.setEmulatedMedia", {"features": []})
    p.click('[data-example="6"]')
    p.wait("document.querySelector('#prompt').value === exampleData[6].prompt")
    assert p.js(f"{track}.scrollLeft > 20 && document.activeElement.id === 'prompt'")
    p.click('[data-go="files"]')
    folder = '[data-folder="会议纪要"]'
    nested = '[data-folder="会议纪要/往期"]'
    child = '[data-select="会议纪要/产品讨论.md"]'
    leaf = '[data-select="会议纪要/往期/讨论.md"]'
    p.wait(f"!!document.querySelector('{leaf}') && !S.working")
    def positions(selector):
        return p.js(f"""[...document.querySelector('{selector}').children]
            .map(e => e.getBoundingClientRect().x)""")
    top, branch, sub, file, deep = map(
        positions, ['[data-select="购物清单.md"]', folder, nested, child, leaf])
    assert top == branch and sub == file, (top, branch, sub, file)
    assert sub[0] - top[0] == deep[0] - sub[0] == 20 and top[-1] == sub[-1] == deep[-1]
    p.click(nested)
    p.click(folder)
    p.click('[data-select="项目待办.csv"]')
    assert p.js(f"document.querySelector('{child}').offsetHeight === 0")
    p.click(folder)
    assert p.js(f"document.querySelector('{child}').offsetHeight > 0 && document.querySelector('{leaf}').offsetHeight === 0")
    p.click(nested)
    p.click(leaf)
    p.wait("S.file?.path === '会议纪要/往期/讨论.md'")
    p.frame("分层工作目录")
    p.home()


def check_chat_window(p, window):
    check_workspace_navigation(p, window)
    # Use native viewport coordinates for wheel hit testing on scaled displays.
    p.protocol("Emulation.clearDeviceMetricsOverride", {})
    window.resize(820, 650)
    p.protocol("Page.bringToFront", {})
    assert p.js("document.querySelector('.brand img').src === document.querySelector('.art img').src")
    assert (
        p.js(
            "Array.from(document.querySelectorAll('.win button'), b => [b.offsetWidth,b.offsetHeight])"
        )
        == [[42, 36]] * 3
    )
    p.click('[data-go="history"]')
    p.wait("!!document.querySelector('.historyList') && !S.working")
    x, y = p.js("""(() => { const r = document.querySelector('.historyList button').getBoundingClientRect();
        return [Math.round(r.x + r.width / 2), Math.round(r.y + r.height / 2)]; })()""")
    p.protocol("Input.dispatchMouseEvent", dict(type="mouseMoved", x=x, y=y))
    p.protocol(
        "Input.dispatchMouseEvent",
        dict(type="mouseWheel", x=x, y=y, deltaX=0, deltaY=450),
    )
    p.wait("window.scrollY > 100")
    assert p.js("document.querySelector('.topbar').getBoundingClientRect().top === 0")
    assert p.js("""(() => {
        const button = document.querySelector('[data-window="maximize"]');
        const r = button.getBoundingClientRect();
        return button.contains(document.elementFromPoint(r.x + r.width/2, r.y + r.height/2));
    })()""")
    assert p.js("getComputedStyle(document.scrollingElement).scrollbarWidth === 'none'")
    p.frame("运行历史向下滚动")
    p.js("document.activeElement.blur()")
    for event_type in ("keyDown", "keyUp"):
        p.protocol(
            "Input.dispatchKeyEvent",
            dict(type=event_type, key="Home", code="Home", windowsVirtualKeyCode=36),
        )
    p.wait("window.scrollY === 0")
    p.home()
    p.wait("document.querySelectorAll('.recent-scroll button').length===20")
    assert p.js("[...document.querySelectorAll('.recent-scroll .cut')].map(e=>e.textContent)") == [
        f"归档对话 {i}" for i in range(24, 4, -1)
    ]
    assert p.js("getComputedStyle(document.querySelector('.recent-scroll')).scrollbarWidth === 'none'")
    x, y = p.js("""(() => {
        const r = document.querySelector('.recent-scroll').getBoundingClientRect();
        return [Math.round(r.x + r.width / 2), Math.round(r.y + r.height / 2)];
    })()""")
    p.protocol("Input.dispatchMouseEvent", dict(type="mouseMoved", x=x, y=y))
    p.protocol("Input.dispatchMouseEvent", dict(type="mouseWheel", x=x, y=y, deltaX=0, deltaY=1500))
    p.wait("""(() => { const el = document.querySelector('.recent-scroll');
        return el.scrollTop > 0 && el.scrollTop + el.clientHeight >= el.scrollHeight - 1 && window.scrollY === 0;
    })()""")
    p.click(".recent-scroll button:last-child")
    p.wait("S.page==='task' && S.data.record.task_id==='归档对话 5' && !S.working")
    p.input("#prompt", "请记住演示代号是霁蓝。")
    p.click(".send")
    p.wait("S.data.turns.length===2 && !S.working")
    p.done("记住代号", p.js("S.id"), "completed")
    p.input("#prompt", "刚才说的代号是什么？")
    p.click(".send")
    p.wait("S.data.turns.length===3 && !S.working")
    row = p.done("承接上轮", p.js("S.id"), "completed")
    assert row["output"] == {"kind": "message", "text": "代号是霁蓝。"}
    assert p.js("document.querySelector('.recent-scroll button').innerText.includes('归档对话 5')")
    assert p.js("document.querySelectorAll('.chat-turn').length===3")
    assert p.js("""(() => {
        const chat = document.querySelector('.chat-scroll');
        chat.scrollTop = 0;
        chat.scrollTop = chat.scrollHeight;
        return chat.scrollTop > 0 && getComputedStyle(chat).scrollbarWidth === 'none'
            && chat.offsetWidth === chat.clientWidth && window.scrollY === 0
            && document.querySelector('.topbar').getBoundingClientRect().top === 0;
    })()""")
    p.click(".newtask")
    p.wait("S.page==='home' && !S.working")
    p.click(".recent-scroll button")
    p.wait("S.page==='task' && S.data.turns.length===3 && !S.working")
    p.protocol(
        "Emulation.setDeviceMetricsOverride",
        dict(width=1440, height=900, deviceScaleFactor=1, mobile=False),
    )
    p.frame("工作对话与最近任务")

    def wait_state(state):
        deadline = monotonic() + 6
        while str(window.native.WindowState) != state and monotonic() < deadline:
            sleep(0.05)
        assert str(window.native.WindowState) == state

    for action, state in [("maximize", "Maximized"), ("maximize", "Normal"), ("minimize", "Minimized")]:
        p.click(f'[data-window="{action}"]')
        wait_state(state)
        if state != "Minimized":
            p.wait("!S.working")
            title, icon = ("还原", "restore") if state == "Maximized" else ("最大化", "square")
            p.wait(f"""(() => {{ const button = document.querySelector('[data-window="maximize"]');
                return button.title === '{title}' && button.getAttribute('aria-label') === '{title}'
                    && button.querySelector('path').getAttribute('d') === iconPaths.{icon}; }})()""")
    window.restore()
    wait_state("Normal")
    window.maximize()
    p.wait("""document.querySelector('[data-window="maximize"]').title === '还原'""")
    window.restore()
    p.wait("""document.querySelector('[data-window="maximize"]').title === '最大化'""")
    p.wait("!S.working")
    p.click('[data-window="close"]')
    assert window.events.closed.wait(8), "关闭按钮未关闭窗口"


def verify_operations(p, workspace):
    def follow_up(instruction):
        prior = p.js("S.id")
        p.input("#prompt", instruction)
        p.click(".send")
        p.wait(f"S.id !== '{prior}' && !S.working")
        return p.js("S.id")

    # Enter through the real example list, then navigate to a matched source.
    p.click('[data-slide="1"]')
    p.click('[data-example="3"]')
    p.click(".send")
    p.wait("S.page==='task' && !S.working")
    row = p.done("跨文件搜索", p.js("S.id"), "completed")
    found = row["output"]
    assert found["kind"] == "search" and found["count"] == 2
    assert {hit["source"] for hit in found["citations"]} == {
        "会议纪要/产品讨论.md",
        "会议纪要/工程同步.md",
    }
    p.click('[data-source="0"]')
    p.wait("S.overlay==='source' && !!document.querySelector('.highlight')")
    assert "下周行动" in p.js("document.querySelector('.highlight').innerText")
    p.close_drawer()

    source = workspace / "活动报名.csv"
    original = (
        "活动,状态,人数,日期\n读书会,确认,2,2026-12-07\n分享会,确认,5,2026-12-06\n"
        "读书会,取消,7,2026-12-05\n读书会,确认,3,2026-12-08\n"
    ).encode("utf-8-sig")
    source.write_bytes(original)
    rid = p.submit("从活动报名.csv 中筛选状态为确认的记录，按活动分组，分别统计记录条数以及人数合计。")
    stats = p.done("分组计数与求和", rid, "completed")["output"]
    assert stats["kind"] == "stats" and {
        g["label"]: (g["rows"], g["sum"]) for g in stats["groups"]
    } == {"读书会": (2, "5"), "分享会": (1, "5")}
    p.frame("grouped-statistics")
    rid = follow_up("把刚才纳入统计的原始明细按日期升序，另存为已确认报名.csv。")
    p.state("needs_approval")
    target = workspace / "已确认报名.csv"
    assert not target.exists() and p.js("S.data.record.proposal.action") == "export_csv"
    p.frame("csv-export-approval")
    p.click('[data-act="approve"]')
    assert p.done("另存筛选结果", rid, "completed")["output"]["metadata"]["count"] == 3
    with target.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        assert reader.fieldnames == ["活动", "状态", "人数", "日期"]
        assert [(r["活动"], r["人数"], r["状态"]) for r in reader] == [
            ("分享会", "5", "确认"),
            ("读书会", "2", "确认"),
            ("读书会", "3", "确认"),
        ]
    assert source.read_bytes() == original

    note = workspace / "演示备忘.md"
    rid = p.submit("新建演示备忘.md，正文只写一行：演示前检查投影和样例文件。")
    p.state("needs_approval")
    assert not note.exists() and p.js("S.data.record.proposal.metadata.mode") == "create"
    p.click('[data-act="approve"]')
    p.done("创建笔记", rid, "completed")
    before = note.read_bytes()
    assert "演示前检查投影和样例文件。" in before.decode("utf-8-sig")
    rid = follow_up("在刚才那份备忘末尾再追加一行：演示后收回转接头。")
    p.state("needs_approval")
    assert note.read_bytes() == before and p.js("S.data.record.proposal.metadata.mode") == "append"
    p.click('[data-act="approve"]')
    row = p.done("追加正文", rid, "completed")
    assert note.read_bytes().startswith(before)
    assert note.read_text(encoding="utf-8").splitlines()[-1] == "演示后收回转接头。"
    assert row["output"]["preview"].splitlines() == note.read_text(encoding="utf-8").splitlines()


def verify(base, online_mode, *, chat=False, operations=False, workflows=False):
    from sys import stderr

    batch = base.resolve() / uuid4().hex
    (batch / "frames").mkdir(parents=True)
    print("Batch", batch, flush=True)
    workspace = prepare_sample(batch)
    release = Event()
    if chat:
        archive = workspace / "会议纪要" / "往期"
        archive.mkdir()
        (archive / "讨论.md").write_text("归档会议记录", encoding="utf-8")
        queue = TaskQueue(batch / "state" / "desktop.sqlite3")
        for n in range(1, 25):
            queue.cancel(queue.submit(f"归档对话 {n}", executor="local-files", root=workspace))

    def model(messages):
        if workflows:
            from desktop_workflows import model_call
            return model_call(messages, fixed_call)
        request = json.loads(messages[1]["content"])
        instruction = request["instruction"]
        if chat:
            if instruction == "刚才说的代号是什么？":
                assert "霁蓝" in request["conversation_history"][-1]["assistant"]
                return {"role": "assistant", "content": "代号是霁蓝。"}, {}
            return {"role": "assistant", "content": "记下了，代号是霁蓝。"}, {}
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
        if not online_mode and not chat and not workflows:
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
                if workflows:
                    from desktop_workflows import exercise as verify_workflows
                    verify_workflows(probe, workspace)
                elif operations:
                    verify_operations(probe, workspace)
                elif chat:
                    check_chat_window(probe, window)
                elif online_mode:
                    online(probe, workspace)
                else:
                    offline(probe, workspace, release)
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
                if not window.events.closed.is_set():
                    window.destroy()

        webview.start(exercise, gui="edgechromium")
    if errors:
        raise errors[0]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--online", action="store_true")
    mode.add_argument(
        "--operations-online", action="store_true", help="用配置的真实模型验收搜索、统计、导出与笔记"
    )
    mode.add_argument("--faults", action="store_true")
    mode.add_argument("--workflows", action="store_true", help="离线验证任务板、归档、ZIP、日历和邮件草稿")
    mode.add_argument("--chat", action="store_true", help="本地验证多轮对话、最近 20 条和原生窗口按钮")
    parser.add_argument("--output", type=Path, default=Path(".agentos/desktop-acceptance"))
    options = parser.parse_args()
    verify(
        options.output,
        options.online or options.operations_online,
        chat=options.chat,
        operations=options.operations_online,
        workflows=options.workflows,
    )
