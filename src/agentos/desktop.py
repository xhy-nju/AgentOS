"""AgentOS Windows file workspace. Launch with python -m agentos.desktop."""
import argparse
import ctypes
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .baseline import model_settings
from .desktop_service import DesktopService, prepare_sample
from .local_files import files_in, safe_path

PAPER = "#F9FAF7"
WHITE = "#FFFFFF"
INK = "#202E2B"
MUTED = "#536862"
RULE = "#D7DFD8"
FOREST = "#143E36"
DEEP = "#0C322C"
SEA = "#146B55"
MINT = "#E5F1E9"
SIDE_TEXT = "#C1D9CE"
FONT = "Microsoft YaHei UI"
PROMPTS = [
    ("笔记更新", "预览修改，并在确认后写入", "把购物清单里的牛奶标记为已购买，其他条目保持原样。"),
    ("待办筛选", "按负责人、状态和日期整理 CSV", "从项目待办表里找出负责人是徐航宇、还没完成的事项，按截止日期升序排列。"),
    ("纪要汇总", "生成带来源的 Markdown 清单", "从会议纪要目录整理出下周要做的事，生成一份 Markdown 清单，并标明每项来自哪份纪要。"),
]
STATES = {"queued":"排队中", "running":"执行中", "completed":"已完成", "cancelled":"已取消",
          "failed":"执行失败", "stopped":"已停止", "denied":"已拒绝", "paused":"已暂停"}
REASONS = {"needs_approval":"等待确认", "needs_review":"需要核查", "time_budget":"已达到时间上限",
           "tool_budget":"已达到工具调用上限", "step_budget":"已达到模型调用上限",
           "model_stopped":"模型未给出可执行操作", "model_error":"模型调用失败",
           "worker_exited":"执行进程已退出，请核对工作目录中的文件。"}
ACTIONS = {"model":"模型决策", "list_files":"列出文件", "read_file":"读取文件", "edit_note":"更新笔记", "show_note_lines":"显示笔记原文",
           "filter_csv":"筛选表格", "write_summary":"生成清单", "explain_failure":"说明原因", "error":"异常"}


def label(parent, text, size=10, color=INK, bg=None, bold=False, **options):
    return tk.Label(parent, text=text, font=(FONT, size, "bold" if bold else "normal"), fg=color,
                    bg=bg or parent["bg"], anchor="w", justify="left", **options)


def button(parent, text, command, *, bg=WHITE, fg=INK, padx=14, pady=7):
    return tk.Button(parent, text=text, command=command, font=(FONT, 10), bg=bg, fg=fg,
                     activebackground=MINT, activeforeground=FOREST, bd=0, highlightthickness=0,
                     cursor="hand2", padx=padx, pady=pady, relief="flat")


def line(parent, color=RULE):
    tk.Frame(parent, height=1, bg=color).pack(fill="x")


def glyph(parent, kind, bg, size=32, color=SEA):
    c = tk.Canvas(parent, width=size, height=size, bg=bg, highlightthickness=0)
    s = size / 40
    def draw(points, **kw):
        c.create_line(*[v*s for v in points], width=max(1, round(1.7*s)), fill=color, **kw)
    if kind == "mark":
        for y in (4, 15, 26):
            c.create_polygon(*[s*v for v in (2,y+6,21,y,36,y+5,16,y+12)], fill=color)
    elif kind == "table":
        for pts in [(7,8,32,8,32,32,7,32,7,8),(7,16,32,16),(7,23,32,23),(16,16,16,32)]:
            draw(pts)
    elif kind == "stack":
        for pts in [(9,12,9,32,28,32,28,12,9,12),(13,8,32,8,32,27),(13,19,24,19),(13,24,22,24)]:
            draw(pts)
    else:
        for pts in [(9,6,25,6,31,12,31,33,9,33,9,6),(24,6,24,13,31,13),(13,20,26,20),(13,25,22,25)]:
            draw(pts)
    return c


def text_box(parent, content, height=6, *, diff=False):
    frame = tk.Frame(parent, bg=RULE, padx=1, pady=1)
    frame.pack(fill="x", pady=(6, 5))
    view = tk.Text(frame, height=height, wrap="word", relief="flat", bd=0, padx=12, pady=9,
                   bg=WHITE, fg=INK, font=(FONT, 10), spacing1=2)
    bar = ttk.Scrollbar(frame, orient="vertical", command=view.yview)
    view.configure(yscrollcommand=bar.set)
    bar.pack(side="right", fill="y")
    view.pack(fill="x")
    view.tag_configure("plus", foreground="#126444", background="#E3F3E8")
    view.tag_configure("minus", foreground="#9E3C35", background="#F8E8E5")
    for row in content.splitlines(keepends=True):
        tag = ("plus" if row.startswith("+") else "minus" if row.startswith("-") else "") if diff else ""
        view.insert("end", row, tag)
    view.configure(state="disabled")
    return view


class WorkspaceWindow:
    def __init__(self, root, service, workspace):
        self.root, self.service, self.workspace = root, service, Path(workspace).resolve()
        self.active = None
        self.rows = []
        self.signature = None
        self.show_log = self.show_files = False
        self.diff_run = None
        self.confirm_btn = self.cancel_btn = self.open_btn = None
        self.notice = tk.StringVar()
        self.search = tk.StringVar()
        self.timer = None
        root.title("AgentOS · 文件工作台")
        width, height = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(f"{min(width-32,1120)}x{min(height-75,790)}")
        root.minsize(min(width-32,820), min(height-75,590))
        root.configure(bg=PAPER)
        self.icon = tk.PhotoImage(width=40, height=40)
        self.icon.put(FOREST, to=(0, 0, 40, 40))
        for y in (7, 16, 25):
            for x in range(5, 35):
                top = y + abs(x-22)//4
                self.icon.put("#B8E4B8", to=(x, top, x+1, top+4))
        root.iconphoto(True, self.icon)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._layout()
        self.new_task()
        self.tick()

    def _layout(self):
        side = tk.Frame(self.root, width=226, bg=FOREST)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        brand = tk.Frame(side, bg=FOREST)
        brand.pack(fill="x", padx=19, pady=(27, 28))
        glyph(brand, "mark", FOREST, 36, "#B8E4B8").pack(side="left", padx=(0, 10))
        tk.Label(brand, text="AgentOS", font=("Segoe UI Semibold", -29), bg=FOREST, fg=WHITE).pack(side="left")
        self.new_btn = button(side, "＋   新建任务", self.new_task, bg="#D4ECCD", fg=DEEP)
        self.new_btn.pack(fill="x", padx=18, pady=(0, 24))
        label(side, "历史任务", 10, SIDE_TEXT, bold=True).pack(anchor="w", padx=20)
        self.search_entry = tk.Entry(side, textvariable=self.search, relief="flat", bg="#255046",
                                     fg=WHITE, insertbackground=WHITE, font=(FONT, 10))
        self.search_entry.pack(fill="x", padx=18, pady=(7, 0), ipady=4)
        self.search_entry.bind("<Return>", self.find_run)
        label(side, "搜索指令或运行 ID", 9, SIDE_TEXT).pack(anchor="w", padx=20, pady=(2, 0))
        self.search.trace_add("write", lambda *_: self.refresh())
        self.history = tk.Listbox(side, bg=FOREST, fg=WHITE, selectbackground="#28564A",
                                  selectforeground=WHITE, activestyle="none", bd=0, highlightthickness=0,
                                  font=(FONT, 10), selectborderwidth=4, exportselection=False)
        self.history.pack(fill="both", expand=True, padx=12, pady=8)
        # Refreshes repopulate this list while the worker changes queue state.
        # Only a user's click or keyboard navigation should switch the conversation.
        for event in ("<ButtonRelease-1>", "<KeyRelease-Up>", "<KeyRelease-Down>",
                      "<KeyRelease-Home>", "<KeyRelease-End>", "<Return>"):
            self.history.bind(event, self.select_history)
        foot = tk.Frame(side, bg=DEEP, padx=18, pady=14)
        foot.pack(fill="x", side="bottom")
        label(foot, "模型服务", 9, SIDE_TEXT).pack(anchor="w")
        model, _, key = model_settings()
        label(foot, model if model and key else "尚未配置", 11, WHITE, bold=True).pack(anchor="w", pady=2)
        panel = tk.Frame(self.root, bg=PAPER)
        panel.pack(side="left", expand=True, fill="both")
        header = tk.Frame(panel, bg=PAPER, padx=26, pady=12)
        header.pack(fill="x")
        label(header, "文件工作台", 12, bold=True).pack(side="left")
        button(header, "切换目录", self.choose_workspace, bg=MINT, fg=FOREST, pady=4).pack(side="right")
        self.workspace_name = label(header, "", 10, MUTED)
        self.workspace_name.pack(side="right", padx=10)
        line(panel)
        composer = tk.Frame(panel, bg=PAPER, padx=30, pady=12)
        composer.pack(side="bottom", fill="x")
        self.notice_label = label(composer, "", 9, "#9A452D", textvariable=self.notice, wraplength=570)
        self.notice_label.pack(anchor="w")
        entrybox = tk.Frame(composer, bg=WHITE, highlightbackground="#AEC2B6", highlightthickness=1)
        entrybox.pack(fill="x")
        self.input = tk.Text(entrybox, height=2, wrap="word", font=(FONT, 12), bd=0, relief="flat",
                             padx=13, pady=8, bg=WHITE, fg=INK, insertbackground=SEA, undo=True)
        self.input.pack(fill="x")
        self.input.bind("<Control-Return>", lambda _: (self.submit(), "break")[1])
        toolbar = tk.Frame(entrybox, bg=WHITE)
        toolbar.pack(fill="x", padx=8, pady=(0, 7))
        button(toolbar, "工作目录文件", self.toggle_files, fg=SEA, pady=3).pack(side="left")
        self.send_btn = button(toolbar, "发送  ↑", self.submit, bg=SEA, fg=WHITE, padx=16, pady=4)
        self.send_btn.pack(side="right")
        label(toolbar, "Ctrl + Enter", 9, MUTED).pack(side="right", padx=10)
        host = tk.Frame(panel, bg=PAPER)
        host.pack(expand=True, fill="both")
        self.canvas = tk.Canvas(host, bg=PAPER, bd=0, highlightthickness=0)
        scroll = ttk.Scrollbar(host, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.body = tk.Frame(self.canvas, bg=PAPER, padx=32, pady=18)
        self.area = self.canvas.create_window(0, 0, anchor="nw", window=self.body)
        self.body.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.area, width=e.width))
        self.root.bind_all("<MouseWheel>", self.scroll, add="+")

    def scroll(self, event):
        w = self.root.winfo_containing(event.x_root, event.y_root)
        if w and str(w).startswith(str(self.body)) and not isinstance(w, (tk.Text, ttk.Treeview)):
            self.canvas.yview_scroll(-int(event.delta / 120), "units")

    def choose_workspace(self):
        path = filedialog.askdirectory(parent=self.root, initialdir=self.workspace, title="选择工作目录")
        if path:
            self.workspace = Path(path).resolve()
            pref = self.service.data_dir / "workspace.json"
            pref.write_text(json.dumps(str(self.workspace), ensure_ascii=False), encoding="utf-8")
            self.new_task()
            self.refresh()

    def find_run(self, _event=None):
        value = self.search.get().strip()
        record = self.service.queue.status(value) if value else None
        if record and record["executor"] == "local-files":
            self.workspace = Path(record["root"])
            self.active = value
        elif self.rows:
            self.active = self.rows[0]["run_id"]
        else:
            self.notice.set("未找到匹配的运行记录")
            return
        self.show_log = self.show_files = False
        self.signature = None
        self.refresh()

    def new_task(self):
        self.active = None
        self.show_log = self.show_files = False
        self.notice.set("")
        self.signature = None
        self.search.set("")
        self.input.delete("1.0", "end")
        self.history.selection_clear(0, "end")
        self.refresh()
        self.input.focus_set()

    def select_history(self, _event):
        selected = self.history.curselection()
        if selected and selected[0] < len(self.rows):
            self.active = self.rows[selected[0]]["run_id"]
            self.show_log = self.show_files = False
            self.notice.set("")
            self.signature = None
            self.refresh()

    def prefill(self, prompt):
        self.input.delete("1.0", "end")
        self.input.insert("1.0", prompt)
        self.input.focus_set()

    def toggle_files(self):
        self.show_files = not self.show_files
        self.signature = None
        self.refresh()
        self.canvas.yview_moveto(0)

    def submit(self):
        prompt = self.input.get("1.0", "end-1c").strip()
        if not prompt:
            self.notice.set("请先输入任务，或选择上方的示例。")
            return
        try:
            self.active = self.service.submit(self.workspace, prompt)
        except (ValueError, OSError) as exc:
            self.notice.set(str(exc))
            return
        self.input.delete("1.0", "end")
        self.show_files = self.show_log = False
        self.notice.set("")
        self.signature = None
        self.refresh()
        self.canvas.yview_moveto(0)

    def approve(self, proposal):
        try:
            self.service.confirm(self.active, proposal["op_id"], proposal["digest"])
            self.notice.set("")
        except ValueError as exc:
            self.notice.set(str(exc))
        self.refresh()

    def cancel(self):
        self.service.queue.cancel(self.active)
        self.refresh()

    def open_output(self, record):
        try:
            path = safe_path(Path(record["root"]), record["output"]["path"])
            if not path.is_file():
                raise ValueError("文件已移动或删除")
            subprocess.Popen(["notepad.exe", str(path)])
        except (OSError, ValueError) as exc:
            self.notice.set(str(exc))

    def toggle_log(self):
        self.show_log = not self.show_log
        self.signature = None
        self.refresh()
        if self.show_log:
            self.root.after_idle(lambda: self.canvas.yview_moveto(1))

    def toggle_diff(self):
        self.diff_run = None if self.diff_run == self.active else self.active
        self.signature = None
        self.refresh()

    def refresh(self):
        rows = self.service.queue.workspace_runs(self.workspace)
        query = self.search.get().strip().casefold()
        if query:
            rows = [r for r in rows if query in r["run_id"] or query in r["task_id"].casefold()]
        if rows != self.rows:
            self.rows = rows
            self.history.delete(0, "end")
            for row in rows:
                self.history.insert("end", "  " + row["task_id"].replace("\n", " ")[:32])
        for i, row in enumerate(rows):
            if row["run_id"] == self.active:
                if self.history.curselection() != (i,):
                    self.history.selection_clear(0, "end")
                    self.history.selection_set(i)
                break
        record = self.service.details(self.active) if self.active else None
        sig = (self.active, str(self.workspace), record["status"] if record else None,
               record["stop_reason"] if record else None, len(record["events"]) if record else 0,
               record["cancel_requested_at"] if record else None)
        if sig == self.signature:
            return
        self.signature = sig
        self.workspace_name.configure(text=self.workspace.name or str(self.workspace))
        for child in self.body.winfo_children():
            child.destroy()
        self.confirm_btn = self.cancel_btn = self.open_btn = None
        if self.show_files:
            label(self.body, str(self.workspace), 10, SEA, wraplength=550).pack(anchor="w")
            text_box(self.body, "\n".join(files_in(self.workspace)) or "目录中没有支持的文件", 5)
        if record:
            self.task_view(record)
        else:
            self.welcome()

    def welcome(self):
        label(self.body, "今天要处理什么？", 23, bold=True).pack(anchor="w", pady=(10, 4))
        label(self.body, "输入任务，或从下面选一个示例并修改。", 11, MUTED).pack(anchor="w", pady=(0, 14))
        for (title, description, prompt), kind in zip(PROMPTS, ("note", "table", "stack")):
            line(self.body)
            tile = tk.Frame(self.body, bg=PAPER, cursor="hand2")
            tile.pack(fill="x", ipady=7)
            icon = glyph(tile, kind, MINT, 36)
            icon.pack(side="left", padx=(1, 13), pady=4)
            copy = tk.Frame(tile, bg=PAPER)
            copy.pack(side="left", fill="x", expand=True)
            name = label(copy, title, 12, bold=True)
            name.pack(anchor="w")
            sub = label(copy, description, 9, MUTED)
            sub.pack(anchor="w")
            arrow = label(tile, "↗", 15, SEA)
            arrow.pack(side="right", padx=6)
            for w in (tile, icon, copy, name, sub, arrow):
                w.bind("<Button-1>", lambda _, value=prompt: self.prefill(value))
        line(self.body)
        label(self.body, "任务与读取的内容会发送给已配置的模型。文件修改需由你确认。", 9, MUTED,
              wraplength=540).pack(anchor="w", pady=12)

    def task_view(self, record):
        state, stop = record["status"], record["stop_reason"]
        status = REASONS.get(stop, STATES.get(state, state))
        if record["cancel_requested_at"] and state == "running":
            status = "正在取消"
        label(self.body, status, 10, SEA, bold=True).pack(anchor="w")
        label(self.body, record["task_id"], 16, bold=True, wraplength=max(440, self.canvas.winfo_width()-90)
              ).pack(anchor="w", pady=(5, 6))
        when = datetime.fromtimestamp(record["queued_at"]).strftime("%m-%d %H:%M")
        label(self.body, f"{when}    ·    {record['root']}", 9, MUTED, wraplength=560).pack(anchor="w")
        line(self.body)
        p = record["proposal"]
        if p:
            label(self.body, "确认文件修改", 14, bold=True).pack(anchor="w", pady=(14, 3))
            label(self.body, p["path"], 11, SEA, wraplength=550).pack(anchor="w")
            text_box(self.body, p["diff"], 7, diff=True)
            actions = tk.Frame(self.body, bg=PAPER)
            actions.pack(fill="x", pady=6)
            self.confirm_btn = button(actions, "确认写入", lambda: self.approve(p), bg=SEA, fg=WHITE)
            self.confirm_btn.pack(side="left")
            self.cancel_btn = button(actions, "取消任务", self.cancel, bg=PAPER)
            self.cancel_btn.pack(side="left", padx=8)
        elif state == "completed" and record["output"]:
            out = record["output"]
            table = out["kind"] == "table"
            excerpt = out["kind"] == "excerpt"
            title = "文件已写入并核对"
            if table:
                title = f"找到 {out['count']} 条事项"
            elif excerpt:
                title = f"找到 {out['count']} 行笔记原文"
            label(self.body, title, 14, bold=True).pack(anchor="w", pady=(12, 4))
            label(self.body, str(Path(record["root"]) / out["path"]), 10, MUTED, wraplength=560).pack(anchor="w")
            if table:
                self.result_table(out)
            else:
                text_box(self.body, out["preview"] or "没有符合条件的行", 7)
            open_label = {"table": "打开源表格", "excerpt": "打开原笔记", "file": "打开结果文件"}[out["kind"]]
            actions = tk.Frame(self.body, bg=PAPER)
            actions.pack(fill="x", pady=6)
            self.open_btn = button(actions, open_label, lambda: self.open_output(record),
                                   bg=MINT, fg=FOREST)
            self.open_btn.pack(side="left")
            if out.get("diff"):
                expanded = self.diff_run == record["run_id"]
                button(actions, "收起差异" if expanded else "查看差异", self.toggle_diff, bg=PAPER, fg=SEA
                       ).pack(side="left", padx=8)
                if expanded:
                    text_box(self.body, out["diff"], 7, diff=True)
        elif state in ("queued", "running"):
            latest = record["events"][-1] if record["events"] else None
            label(self.body, ACTIONS.get(latest["action"], latest["action"]) if latest else "等待 worker 领取任务",
                  12, MUTED).pack(anchor="w", pady=12)
            self.cancel_btn = button(self.body, "取消任务", self.cancel)
            self.cancel_btn.pack(anchor="w")
        else:
            result = record["result"] or {}
            detail = result.get("detail") or result.get("error_type") or stop or ""
            if state == "cancelled":
                detail = "此任务已取消。"
            elif stop == "model_error":
                detail = next((e["detail"] for e in reversed(record["events"]) if e["action"] == "error"), detail)
            label(self.body, REASONS.get(detail, detail), 11, MUTED, wraplength=560).pack(anchor="w", pady=12)
        logbar = tk.Frame(self.body, bg=PAPER)
        logbar.pack(fill="x", pady=(12, 3))
        button(logbar, ("收起" if self.show_log else "展开") + "执行记录", self.toggle_log, bg=PAPER, fg=SEA,
               padx=0, pady=2).pack(side="left")
        button(logbar, "复制运行 ID", lambda: self.copy_id(record["run_id"]), bg=PAPER,
               fg=MUTED, pady=2).pack(side="right")
        if self.show_log:
            events = [f'{e["at"]}   {ACTIONS.get(e["action"],e["action"])}  {e["detail"]}' for e in record["events"]]
            text_box(self.body, "运行 ID  " + record["run_id"] + "\n" + "\n".join(events), 7)

    def result_table(self, out):
        label(self.body, " · ".join(t["column"] + " = " + " / ".join(t["values"]) for t in out["filters"])
              + ("    排序  " + out["sort_by"] + (" ↓" if out["descending"] else " ↑") if out["sort_by"] else ""),
              9, MUTED, wraplength=560).pack(anchor="w", pady=4)
        frame = tk.Frame(self.body, bg=WHITE)
        frame.pack(fill="x")
        columns = out["columns"]
        tree = ttk.Treeview(frame, columns=list(range(len(columns))), show="headings", height=min(7, max(1,len(out["rows"]))))
        for i, col in enumerate(columns):
            tree.heading(i, text=col)
            tree.column(i, width=max(95, 480//len(columns)), minwidth=80, anchor="w")
        for row in out["rows"]:
            tree.insert("", "end", values=[row[c] for c in columns])
        hbar = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        vbar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(xscrollcommand=hbar.set, yscrollcommand=vbar.set)
        tree.grid(row=0, column=0, sticky="ew")
        vbar.grid(row=0, column=1, sticky="ns")
        hbar.grid(row=1, column=0, sticky="ew")
        frame.columnconfigure(0, weight=1)
        if out["count"] > len(out["rows"]):
            label(self.body, "显示前 100 行").pack(anchor="w")

    def copy_id(self, run_id):
        self.root.clipboard_clear()
        self.root.clipboard_append(run_id)
        self.notice.set("已复制运行 ID")

    def tick(self):
        try:
            self.refresh()
            if self.service.last_error:
                self.notice.set(self.service.last_error)
        finally:
            self.timer = self.root.after(450, self.tick)

    def close(self):
        if self.timer:
            self.root.after_cancel(self.timer)
        self.service.close()
        self.root.destroy()


def launch(data_dir, workspace=None):
    if os.name == "nt":
        ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        pref = data_dir / "workspace.json"
        if workspace is None and pref.is_file():
            try:
                saved = Path(json.loads(pref.read_text(encoding="utf-8")))
                if saved.is_dir():
                    workspace = saved
            except (OSError, TypeError, ValueError):
                pass
        path = workspace or prepare_sample(data_dir)
        if not path.is_dir():
            raise ValueError("所选工作目录不存在")
        service = DesktopService(data_dir)
        return WorkspaceWindow(root, service, path)
    except Exception as exc:
        messagebox.showerror("AgentOS 无法启动", str(exc), parent=root)
        root.destroy()
        raise


def main():
    parser = argparse.ArgumentParser(description="AgentOS 桌面文件工作台")
    parser.add_argument("--workspace", type=Path, help="使用自己的本地文件目录")
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AgentOS")
    args = parser.parse_args()
    app = launch(args.data_dir, args.workspace)
    app.root.mainloop()


if __name__ == "__main__":
    main()
