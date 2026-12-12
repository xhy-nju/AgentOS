"""Native Windows host for the local AgentOS workbench."""

import argparse
from contextlib import closing
import ctypes
import json
import os
from pathlib import Path
import subprocess
from threading import RLock, Timer
from uuid import uuid4

from .baseline import model_settings
from .desktop_conversations import conversation_turns, recent_conversations
from .desktop_service import DesktopService, prepare_sample
from .local_files import checksum, files_in, read_data, safe_path
from .office_files import file_preview
from .task_board import board_rows, select_tasks
from .workspace_paths import FILE_TYPES, TEXT_TYPES
from .tool_gate import connect


def initial_workspace(data_dir, workspace):
    data_dir.mkdir(parents=True, exist_ok=True)
    if workspace is None:
        try:
            saved = Path(json.loads((data_dir / "workspace.json").read_text(encoding="utf-8")))
            if saved.is_dir():
                workspace = saved
        except (OSError, ValueError, TypeError):
            pass
    root = (workspace or prepare_sample(data_dir)).resolve()
    if not root.is_dir():
        raise ValueError("工作目录不存在")
    return root


class DesktopBridge:
    """Only these methods are bound to the packaged page; paths always come from a workspace."""

    def __init__(self, service, root):
        self._service = service
        self._root = root
        self._candidate = None
        self._lock = RLock()
        self._window = None
        model, url, key = ("离线演示", None, None) if service.trial else model_settings()
        self._model = {"name": model or "未选择模型", "configured": bool(model and url and key)}

    def _run(self, run_id):
        row = self._service.details(run_id)
        if not row or row["executor"] != "local-files":
            raise ValueError("未找到该本地任务")
        return row

    def _detail(self, run_id):
        row = self._run(run_id)
        with closing(connect(self._service.db)) as db:
            op = db.execute(
                "SELECT request,state FROM tool_operations WHERE run_id=? ORDER BY rowid DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        row["operation"] = None
        if op:
            plan = json.loads(op["request"])
            row["operation"] = {"action": plan["action"], "path": plan["path"], "state": op["state"]}
            out = row["output"]
            # Runs recorded by the original desktop already contain the approved source mapping.
            if out and plan["action"] == "write_summary" and "citations" not in out:
                refs = dict.fromkeys((r["source"], r["line"]) for r in plan["args"]["items"])
                lines = [
                    line[6:].rsplit("  （来源：", 1)[0]
                    for line in out["preview"].splitlines()
                    if line.startswith("- [ ] ")
                ]
                out["citations"] = [
                    dict(source=src, line=num, text=text, sha256=plan["sources"].get(src))
                    for (src, num), text in zip(refs, lines)
                ]
        row.pop("segments", None)
        return row

    def snapshot(self, run_id=None):
        with self._lock:
            root = self._root
        rows = self._service.queue.workspace_runs(root)
        return {
            "root": str(root),
            "folder": root.name or str(root),
            "maximized": self._window is not None and str(self._window.native.WindowState) == "Maximized",
            "model": self._model,
            "trial": self._service.trial,
            "rows": rows,
            "recent": recent_conversations(rows),
            "record": self._detail(run_id) if run_id else None,
            "turns": conversation_turns(self._service.db, run_id) if run_id else [],
            "error": self._service.last_error,
        }

    def submit(self, instruction, expected_root, after_run=None):
        with self._lock:
            if expected_root != str(self._root):
                raise ValueError("工作目录已切换，请核对后重新提交")
            return self._service.submit(self._root, instruction, after_run)

    def confirm(self, run_id, op_id, digest):
        row = self._run(run_id)
        proposal = row["proposal"]
        if not proposal or (op_id, digest) != (proposal["op_id"], proposal["digest"]):
            raise ValueError("审批已处理或待写内容发生变化，请查看最新状态")
        self._service.confirm(run_id, op_id, digest)

    def cancel(self, run_id):
        self._run(run_id)
        self._service.queue.cancel(run_id)

    def files(self):
        with self._lock:
            return files_in(self._root, extensions=FILE_TYPES)

    def board(self):
        with self._lock, closing(connect(self._service.db)) as db:
            return select_tasks(board_rows(db, self._root), {})

    def read(self, name, run_id=None):
        root = Path(self._run(run_id)["root"]) if run_id else self._root
        if Path(name).suffix.lower() not in TEXT_TYPES:
            return file_preview(root, name)
        data, text = read_data(safe_path(root, name))
        return {"path": name, "text": text, "sha256": checksum(data), "root": str(root)}

    def open_file(self, name, run_id=None):
        root = Path(self._run(run_id)["root"]) if run_id else self._root
        path = safe_path(root, name, FILE_TYPES)
        if not path.is_file():
            raise ValueError("文件已移动或删除")
        if path.suffix.lower() in TEXT_TYPES:
            subprocess.Popen([str(Path(os.environ["SystemRoot"]) / "System32" / "notepad.exe"), str(path)])
        else:
            subprocess.Popen([str(Path(os.environ["SystemRoot"]) / "explorer.exe"), "/select,", str(path)])

    def pick_folder(self):
        if self._service.trial:
            raise ValueError("离线演示仅限本次报名样例目录")
        import webview

        choice = self._window.create_file_dialog(webview.FileDialog.FOLDER, directory=str(self._root))
        if not choice:
            return None
        with self._lock:
            self._candidate = Path(choice[0]).resolve()
            return str(self._candidate)

    def use_folder(self, candidate=None):
        if self._service.trial:
            raise ValueError("离线演示仅限本次报名样例目录")
        with self._lock:
            path = self._root
            if candidate:
                if (
                    self._candidate is None
                    or str(self._candidate) != candidate
                    or not self._candidate.is_dir()
                ):
                    raise ValueError("请使用系统窗口重新选择目录")
                path = self._candidate
            preference = self._service.data_dir / "workspace.json"
            temp = preference.with_suffix("." + uuid4().hex + ".tmp")
            try:
                temp.write_text(json.dumps(str(path), ensure_ascii=False), encoding="utf-8")
                temp.replace(preference)
            finally:
                temp.unlink(missing_ok=True)
            self._root = path
            self._candidate = None

    def window_action(self, action):
        window = self._window
        if action == "minimize":
            window.minimize()
        elif action == "maximize":
            if str(window.native.WindowState) == "Maximized":
                window.restore()
            else:
                window.maximize()
            return str(window.native.WindowState) == "Maximized"
        elif action == "close":
            # Let WebView2 deliver the bridge response before its control is disposed.
            Timer(0.15, window.destroy).start()


def launch(data_dir, workspace=None, *, model_call=None, trial=False):
    import webview

    if trial and workspace is None:
        raise ValueError("离线演示需要独立的样例目录")
    data_dir = data_dir.resolve()
    root = initial_workspace(data_dir, workspace)
    service = DesktopService(data_dir, model_call=model_call, trial=trial)
    bridge = DesktopBridge(service, root)
    ui = Path(__file__).with_name("desktop_ui") / "index.html"
    window = webview.create_window(
        "AgentOS · 文件工作台",
        ui.as_uri(),
        width=1440,
        height=900,
        min_size=(790, 570),
        frameless=True,
        easy_drag=False,
        shadow=True,
        text_select=True,
        background_color="#FAFBFE",
    )
    bridge._window = window
    window.expose(
        bridge.snapshot,
        bridge.submit,
        bridge.confirm,
        bridge.cancel,
        bridge.files,
        bridge.board,
        bridge.read,
        bridge.open_file,
        bridge.pick_folder,
        bridge.use_folder,
        bridge.window_action,
    )
    window.events.closed += service.close
    return window


def main():
    import webview

    parser = argparse.ArgumentParser(description="AgentOS 桌面文件工作台")
    parser.add_argument("--workspace", type=Path)
    parser.add_argument(
        "--data-dir", type=Path, default=Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AgentOS"
    )
    args = parser.parse_args()
    try:
        launch(args.data_dir, args.workspace)
        webview.start(gui="edgechromium")
    except Exception as exc:
        if os.name == "nt":
            ctypes.windll.user32.MessageBoxW(None, str(exc), "AgentOS 无法启动", 16)
        raise


if __name__ == "__main__":
    main()
