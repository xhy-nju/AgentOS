"""Workspace-scoped file tools used by the desktop B2 worker."""
import csv
import difflib
import io
import json
import os
import re
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from pathlib import Path
import tempfile
from urllib.parse import quote

from .runtime import ToolReply
from .tool_gate import connect, encode
from .office_files import FOLDERS, OFFICE_ACTIONS, office_plan, publish, read_bytes, unpack
from .task_board import BOARD_SCHEMA, board_plan, board_rows, describe, save_tasks, select_tasks

from .workspace_paths import FILE_TYPES, TEXT_TYPES as TYPES, checksum, is_link, safe_path, scoped_path

MAX_BYTES = 256 * 1024
SKIP = {"node_modules", "__pycache__", "venv"}
MAX_LINES = 500
DECIMAL_VALUE = re.compile(r"[+-]?(?:[0-9]{1,24}(?:\.[0-9]{0,18})?|\.[0-9]{1,18})")
WRITE_TYPES = {
    "edit_note": {".md", ".txt"}, "write_note": {".md", ".txt"},
    "write_summary": {".md"}, "export_csv": {".csv"},
}


def files_in(root, *, limit=200, extensions=TYPES):
    names = []
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP
                         and not is_link(Path(directory) / d))
        for file in sorted(files):
            if file.startswith(".") or Path(file).suffix.lower() not in extensions:
                continue
            name = (Path(directory) / file).relative_to(root).as_posix()
            try:
                safe_path(root, name, extensions)
            except ValueError:
                continue
            names.append(name)
            if len(names) >= limit:
                return names
    return names


def read_data(path):
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("单个文件超过 256 KiB")
    try:
        return data, data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("请将文件另存为 UTF-8 或 UTF-8 BOM") from exc


def csv_data(text):
    records = csv.DictReader(io.StringIO(text, newline=""))
    columns = records.fieldnames
    if not columns or any(not c for c in columns) or len(set(columns)) != len(columns):
        raise ValueError("CSV 需要非空且不重复的列名")
    rows = list(records)
    if any(None in row or None in row.values() for row in rows):
        raise ValueError("CSV 数据行与表头列数不一致")
    return columns, rows


def sort_value(value):
    value = value.strip()
    try:
        return 0, datetime.fromisoformat(value).isoformat()
    except ValueError:
        for fmt in ("%Y/%m/%d", "%Y-%m-%d", "%Y年%m月%d日"):
            try:
                return 0, datetime.strptime(value, fmt).isoformat()
            except ValueError:
                pass
    if DECIMAL_VALUE.fullmatch(value):
        return 1, Decimal(value)
    return 2, value.casefold()


def search_workspace(root, query, folder):
    if not isinstance(query, str) or not query.strip() or len(query) > 160 or "\n" in query or "\r" in query:
        raise ValueError("请输入 1–160 字的单行关键词")
    scope = root if folder in ("", ".") else scoped_path(root, folder)
    if not scope.is_dir() or any(part in SKIP for part in scope.relative_to(root).parts):
        raise ValueError("请选择可搜索的工作区目录")
    names = files_in(scope, limit=201)
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    citations = []
    count = scanned = skipped = matched_files = 0
    for name in names[:200]:
        relative = (scope / name).relative_to(root).as_posix()
        try:
            data, text = read_data(safe_path(root, relative))
        except (OSError, ValueError):
            skipped += 1
            continue
        scanned += 1
        digest = None
        for number, line in enumerate(re.split(r"\r\n|\r|\n", text), 1):
            match = pattern.search(line)
            if not match:
                continue
            if digest is None:
                matched_files += 1
                digest = checksum(data)
            count += 1
            if len(citations) < 50:
                start, end = max(0, match.start()-70), min(len(line), match.end()+140)
                snippet = ("…" if start else "") + line[start:end] + ("…" if end < len(line) else "")
                citations.append(dict(source=relative, line=number, text=snippet, sha256=digest))
    return dict(kind="search", query=query, folder=scope.relative_to(root).as_posix(), count=count,
                matched_files=matched_files, scanned=scanned, skipped=skipped, capped=len(names)>200,
                citations=citations)


def initialize(path):
    with closing(connect(path)) as db:
        db.execute(BOARD_SCHEMA)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS local_reads (
                run_id TEXT, path TEXT, digest TEXT NOT NULL, PRIMARY KEY(run_id,path));
            CREATE TABLE IF NOT EXISTS local_results (
                run_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS local_read_candidates (
                run_id TEXT, path TEXT, digest TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(run_id,path));
            CREATE TABLE IF NOT EXISTS local_events (
                id INTEGER PRIMARY KEY, run_id TEXT, action TEXT, detail TEXT,
                at TEXT DEFAULT (strftime('%H:%M:%S','now','localtime')));
            CREATE INDEX IF NOT EXISTS local_events_run ON local_events(run_id,id);
            CREATE TABLE IF NOT EXISTS local_snapshots (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL, root TEXT NOT NULL);
        """)


def put_result(db, run_id, payload):
    db.execute("INSERT OR REPLACE INTO local_results VALUES (?,?)", (run_id, encode(payload)))


class LocalWorld:
    docs = {}

    def __init__(self, db, claim):
        self.db = db
        self.root = Path(claim.root).resolve()
        self.run_id = claim.run_id
        self.task_id = claim.task_id

    def event(self, action, detail):
        with closing(connect(self.db)) as db:
            db.execute("INSERT INTO local_events(run_id,action,detail) VALUES (?,?,?)",
                       (self.run_id, action, detail))

    def post(self, endpoint, **fields):
        # Checkpoint the workspace binding. Restoring must never roll back a user's files.
        with closing(connect(self.db)) as db:
            if endpoint == "/task_completed":
                return bool(db.execute("SELECT 1 FROM local_results WHERE run_id=?", (self.run_id,)).fetchone())
            state = fields["state_id"]
            if endpoint == "/save_state":
                db.execute("INSERT INTO local_snapshots VALUES (?,?,?)", (state, self.run_id, str(self.root)))
            elif endpoint == "/agentos/load_snapshot":
                if fields["run_id"] != self.run_id or not db.execute(
                    "SELECT 1 FROM local_snapshots WHERE id=? AND run_id=? AND root=?",
                    (state, self.run_id, str(self.root))).fetchone():
                    raise ValueError("恢复记录与当前工作目录不匹配")
            else:
                raise ValueError("未知的本地环境请求")
            return state

    def read(self, name):
        path = safe_path(self.root, name)
        data, text = read_data(path)
        with closing(connect(self.db)) as db:
            db.execute("INSERT OR REPLACE INTO local_reads VALUES (?,?,?)", (self.run_id, name, checksum(data)))
        if path.suffix.lower() == ".csv":
            columns, rows = csv_data(text)
            return {"columns": columns, "count": len(rows), "sample": rows[:12],
                    "values": {k: list(dict.fromkeys(row[k] for row in rows))[:24] for k in columns}}
        lines = text.splitlines()
        if len(lines) > MAX_LINES or len(text) > 22000:
            raise ValueError("笔记超过演示工具的读取范围（500 行、22000 字符）")
        return {"path": name, "lines": [{"line": i, "text": line} for i, line in enumerate(lines, 1)]}

    def observed(self, name, extensions):
        data, text = read_data(safe_path(self.root, name, extensions))
        digest = checksum(data)
        with closing(connect(self.db)) as db:
            row = db.execute("SELECT digest FROM local_reads WHERE run_id=? AND path=?", (self.run_id, name)).fetchone()
        if not row or row[0] != digest:
            raise ValueError(f"请先读取当前版本的 {name}，文件可能已变更")
        return data, text, digest

    def selected_rows(self, name, args):
        _, text, digest = self.observed(name, {".csv"})
        columns, rows = csv_data(text)
        total = len(rows)
        filters, order = args["filters"], args.get("sort_by", "")
        if not isinstance(filters, list) or not isinstance(order, str) or (order and order not in columns):
            raise ValueError("筛选或排序列不在 CSV 表头中")
        if type(args.get("descending", False)) is not bool:
            raise ValueError("排序方向 descending 必须为布尔值")
        for term in filters:
            col, values = term["column"], term["values"]
            if col not in columns or not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise ValueError("请使用 CSV 原列名和筛选值")
            accepted = {v.strip().casefold() for v in values}
            rows = [r for r in rows if r[col].strip().casefold() in accepted]
        if order:
            rows.sort(key=lambda r: sort_value(r[order]), reverse=bool(args.get("descending", False)))
        return columns, rows, total, digest

    def table(self, args):
        name = args["path"]
        columns, rows, total, digest = self.selected_rows(name, args)
        result = {"kind": "table", "path": name, "columns": columns, "count": len(rows), "total": total,
                  "rows": rows[:100], "filters": args["filters"], "sort_by": args["sort_by"],
                  "descending": bool(args.get("descending"))}
        return self.stage_read(result, digest)

    def aggregate(self, args):
        name, group, metric = args["path"], args.get("group_by", ""), args.get("sum_column", "")
        deliver = args.get("deliver", True)
        if type(deliver) is not bool or not isinstance(group, str) or not isinstance(metric, str):
            raise ValueError("统计列必须为文本，交付选项必须为布尔值")
        columns, rows, total, digest = self.selected_rows(name, args)
        if (group and group not in columns) or (metric and metric not in columns):
            raise ValueError("请使用 CSV 中实际存在的分组列或求和列")
        buckets = {} if group else {"全部": [0, Decimal(0)]}
        with localcontext() as context:
            context.prec = 60
            for row in rows:
                key = row[group] if group else "全部"
                bucket = buckets.setdefault(key, [0, Decimal(0)])
                bucket[0] += 1
                if metric:
                    value = row[metric].strip()
                    if not DECIMAL_VALUE.fullmatch(value):
                        raise ValueError(f"列“{metric}”含空值、非十进制数字或超长数字，无法准确求和")
                    bucket[1] += Decimal(value)
        groups = [dict(label=k, rows=v[0], sum=format(v[1], "f") if metric else None)
                  for k, v in sorted(buckets.items())[:100]]
        stats = dict(kind="stats", path=name, group_by=group, sum_column=metric,
                     filters=args["filters"], matched=len(rows), total=total, count=len(buckets), groups=groups)
        self.stage_read(stats, digest)
        if deliver:
            return self.finish_readonly(name)
        return {"groups": groups, "group_count": len(buckets), "matched": len(rows),
                "next": "这是后续操作的统计依据，继续执行用户要求的操作。"}

    def search(self, args):
        result = search_workspace(self.root, args["query"], args.get("folder", "."))
        with closing(connect(self.db)) as db:
            db.execute("INSERT OR REPLACE INTO local_read_candidates VALUES (?,?,?,?)",
                       (self.run_id, ".", "", encode(result)))
        return {"count": result["count"], "matches": [
            {k: hit[k] for k in ("source", "line", "text")} for hit in result["citations"][:8]],
            "next": "搜索结果可用 finish_readonly(path='.') 交付；继续写文件时先读取所需来源。"}

    def note_lines(self, args):
        name, selected = args["path"], args["lines"]
        _, text, digest = self.observed(name, {".md", ".txt"})
        lines = text.splitlines()
        if not isinstance(selected, list) or any(type(n) is not int or not 1 <= n <= len(lines) for n in selected):
            raise ValueError("请使用已读笔记中的实际行号")
        selected = sorted(set(selected))
        result = {"kind": "excerpt", "path": name, "count": len(selected),
                  "preview": "\n".join(f"第 {n} 行　{lines[n-1]}" for n in selected)}
        return self.stage_read(result, digest)

    def stage_read(self, result, digest):
        # A model may gather excerpts from several files before proposing a summary.
        with closing(connect(self.db)) as db:
            db.execute("INSERT OR REPLACE INTO local_read_candidates VALUES (?,?,?,?)",
                       (self.run_id, result["path"], digest, encode(result)))
        return {"path": result["path"], "count": result["count"],
                "next": "只读查询使用 finish_readonly 交付；要求修改或创建文件时继续使用写入工具。"}

    def finish_readonly(self, name):
        with closing(connect(self.db)) as db:
            row = db.execute("SELECT payload,digest FROM local_read_candidates WHERE run_id=? AND path=?",
                             (self.run_id, name)).fetchone()
            if not row:
                raise ValueError("请先暂存本轮要交付的查询结果")
            result = json.loads(row["payload"])
            if name == ".":
                result = search_workspace(self.root, result["query"], result["folder"])
            elif checksum(read_data(safe_path(self.root, name))[0]) != row["digest"]:
                raise ValueError("请先从当前文件版本筛选或摘录，再交付查询结果")
            else:
                result["sha256"] = row["digest"]
            put_result(db, self.run_id, result)
        return "已交付只读查询结果"

    def proposal(self, action, args):
        name = args["path"]
        path = safe_path(self.root, name, WRITE_TYPES[action])
        sources = {}
        citations = []
        metadata = {}
        before, original, bom = "", None, False
        creating = action in {"write_summary", "export_csv"} or (action == "write_note" and args["mode"] == "create")
        if creating:
            if path.exists():
                raise ValueError("目标文件已存在，请选择新的文件名")
            if not path.parent.is_dir():
                raise ValueError("输出目录不存在")
        if action == "edit_note":
            data, before, original = self.observed(name, {".md", ".txt"})
            old, new = args["old_line"], args["new_line"]
            lines = before.splitlines(keepends=True)
            matches = [i for i, line in enumerate(lines) if line.rstrip("\r\n") == old]
            if (len(matches) != 1 or not isinstance(new, str) or len(new.splitlines()) != 1
                    or "\n" in new or "\r" in new or old == new):
                raise ValueError("需要唯一匹配的原行和一行修改后的不同内容")
            i = matches[0]
            lines[i] = new + lines[i][len(old):]
            after = "".join(lines)
            bom = data.startswith(b"\xef\xbb\xbf")
        elif action == "write_note":
            content = args["content"]
            if not isinstance(content, str) or not content.strip() or args["mode"] not in ("create", "append"):
                raise ValueError("笔记需要非空正文和 create 或 append 模式")
            if args["mode"] == "append":
                data, before, original = self.observed(name, WRITE_TYPES[action])
                bom = data.startswith(b"\xef\xbb\xbf")
            ending = re.search(r"\r\n|\r|\n", before)
            newline = ending.group() if ending else "\n"
            separator = newline if before and not before.endswith(("\r", "\n")) and not content.startswith(("\r", "\n")) else ""
            after = before + separator + re.sub(r"\r\n|\r|\n", newline, content)
            metadata = {"mode": args["mode"]}
        elif action == "export_csv":
            source = args["source"]
            columns, rows, total, digest = self.selected_rows(source, args)
            sources[source] = digest
            stream = io.StringIO(newline="")
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)
            after, bom = stream.getvalue(), True
            metadata = {"source": source, "count": len(rows), "total": total,
                        "filters": args["filters"], "sort_by": args["sort_by"], "descending": args["descending"]}
        else:
            refs, title = args["items"], args["title"].strip()
            if not title or len(title.splitlines()) != 1 or not isinstance(refs, list) or not refs:
                raise ValueError("清单需要标题及来自纪要的具体行")
            lines = ["# " + title, ""]
            seen = set()
            for ref in refs:
                source, line = ref["source"], ref["line"]
                if (source, line) in seen:
                    continue
                seen.add((source, line))
                _, body, sources[source] = self.observed(source, {".md", ".txt"})
                contents = body.splitlines()
                if type(line) is not int or not 1 <= line <= len(contents):
                    raise ValueError(f"{source} 中没有该来源行")
                quote_text = contents[line-1].strip().removeprefix("- ").removeprefix("[ ] ").strip()
                if not quote_text or quote_text.startswith("#"):
                    raise ValueError("请引用行动项正文，不能只引用标题")
                relative = Path(os.path.relpath(self.root / source, path.parent)).as_posix()
                citations.append(dict(source=source, line=line, text=quote_text, sha256=sources[source]))
                lines.append(f"- [ ] {quote_text}  （来源：[{source} 第 {line} 行]({quote(relative)}#L{line})）")
            after = "\n".join(lines) + "\n"
        if len(after.encode("utf-8-sig" if bom else "utf-8")) > MAX_BYTES:
            raise ValueError("输出超过单个文件大小限制")
        return dict(path=name, before=before, after=after, original=original, bom=bom, sources=sources, citations=citations, metadata=metadata,
                    diff="\n".join(difflib.unified_diff(before.splitlines(), after.splitlines(),
                                                        fromfile=name, tofile=name, lineterm="")))

    def workspace_plan(self, db, action, args, stamp):
        if action == "update_tasks":
            return board_plan(db, self, args), None
        return office_plan(db, self, action, args, stamp)

    def apply_workspace(self, db, request, op_id):
        action, args = request["action"], request["args"]
        plan, content = self.workspace_plan(db, action, args, request.get("stamp"))
        if any(request.get(k) != v for k, v in plan.items()):
            raise ValueError("任务板、来源或输出内容在审批后已变化，请重新提交")
        folder = action in FOLDERS
        if action == "update_tasks":
            # Changes, receipt and run result commit together under the existing write lock.
            save_tasks(db, self.root, plan["changes"])
        else:
            db.execute("UPDATE tool_operations SET state='in_flight' WHERE run_id=? AND op_id=?",
                       (self.run_id, op_id))
            db.commit()
            publish(self.root, plan["path"], content, folder)
            target = scoped_path(self.root, plan["path"])
            if folder and {f.relative_to(target).as_posix() for f in target.rglob("*") if f.is_file()} != set(content):
                return ToolReply("needs_review", "输出目录内容需要核查", True)
            for rel, digest in plan["manifest"].items():
                path = scoped_path(target, rel) if rel else target
                if checksum(read_bytes(path)) != digest:
                    return ToolReply("needs_review", "产物与审批版本不同，请打开目录核查", True)
            db.execute("BEGIN IMMEDIATE")
        result = dict(kind="workspace_action", action=action, path=plan["path"], title=plan["title"],
                      preview=plan["preview"], folder=folder, sha256=plan.get("manifest", {}).get(""))
        put_result(db, self.run_id, result)
        db.execute("INSERT INTO local_events(run_id,action,detail) VALUES (?,?,?)",
                   (self.run_id, "verified", plan["path"]))
        db.execute("UPDATE tool_operations SET state='done',result=? WHERE run_id=? AND op_id=?",
                   (encode({"path": plan["path"]}), self.run_id, op_id))
        db.commit()
        return ToolReply("ok", "操作完成，结果已核对", True)

    def write(self, action, args, op_id, previous_wait):
        workspace_action = action in OFFICE_ACTIONS or action == "update_tasks"
        with closing(connect(self.db)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM tool_operations WHERE run_id=? AND op_id=?",
                             (self.run_id, op_id)).fetchone()
            if row is None:
                if previous_wait:
                    raise ValueError("缺少原写入计划")
                if workspace_action:
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    plan, _ = self.workspace_plan(db, action, args, stamp)
                    if action == "update_tasks" and not plan["changes"]:
                        put_result(db, self.run_id, dict(kind="workspace_action", action=action, path="任务板",
                                   title="任务板已是最新", preview=plan["preview"]))
                        db.commit()
                        return ToolReply("ok", "相同待办已跳过", False)
                else:
                    plan = self.proposal(action, args)
                request = dict(action=action, args=args, root=str(self.root), **plan)
                digest = checksum(encode([self.run_id, op_id, request]).encode())
                db.execute("INSERT INTO tool_operations(run_id,op_id,digest,request,state) VALUES (?,?,?,?,'pending')",
                           (self.run_id, op_id, digest, encode(request)))
                db.commit()
                return ToolReply("needs_approval", encode({"path": plan["path"], "digest": digest}), False)
            request = json.loads(row["request"])
            if (request["args"] != args or request["action"] != action or request["root"] != str(self.root)
                    or row["digest"] != checksum(encode([self.run_id, op_id, request]).encode())):
                raise ValueError("待写内容与原审批不一致")
            if row["state"] == "done":
                return ToolReply("ok", "原写入已完成", False)
            if row["state"] != "approved" or previous_wait != "needs_approval":
                return ToolReply("needs_review", "缺少有效审批，或上次写入结果待核对", False)
            if workspace_action:
                try:
                    return self.apply_workspace(db, request, op_id)
                except (ValueError, OSError) as exc:
                    state = db.execute("SELECT state FROM tool_operations WHERE run_id=? AND op_id=?",
                                       (self.run_id, op_id)).fetchone()[0]
                    if state == "in_flight":
                        return ToolReply("needs_review", str(exc), True)
                    raise
            path = safe_path(self.root, request["path"], WRITE_TYPES[action])
            current = checksum(read_data(path)[0]) if path.exists() else None
            if current != request["original"]:
                raise ValueError("目标文件在审批前后已变化，已停止写入")
            for source, digest in request["sources"].items():
                if checksum(read_data(safe_path(self.root, source))[0]) != digest:
                    raise ValueError(f"来源文件已变化：{source}")
            db.execute("UPDATE tool_operations SET state='in_flight' WHERE run_id=? AND op_id=?", (self.run_id, op_id))
            db.commit()
            new = request["after"].encode("utf-8-sig" if request["bom"] else "utf-8")
            temp = None
            try:
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, prefix=".agentos-") as stream:
                    temp = Path(stream.name)
                    stream.write(new)
                    stream.flush()
                    os.fsync(stream.fileno())
                if request["original"] is None:
                    if os.name == "nt":
                        os.rename(temp, path)  # Windows refuses to replace an existing destination.
                    else:
                        os.link(temp, path)
                else:
                    if checksum(read_data(path)[0]) != request["original"]:
                        raise ValueError("写入前目标文件已变化，已停止替换")
                    os.replace(temp, path)
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)
            try:
                verified = read_data(path)[0] == new
            except (OSError, ValueError):
                verified = False
            if not verified:
                return ToolReply("needs_review", "写入结果无法核实，请打开原文件检查", True)
            result = {"kind": "file", "path": request["path"], "preview": request["after"],
                      "diff": request["diff"], "sha256": checksum(new), "action": action,
                      "metadata": request.get("metadata", {})}
            if "citations" in request:
                result["citations"] = request["citations"]
            db.execute("BEGIN IMMEDIATE")
            put_result(db, self.run_id, result)
            db.execute("INSERT INTO local_events(run_id,action,detail) VALUES (?,?,?)",
                       (self.run_id, "verified", request["path"]))
            db.execute("UPDATE tool_operations SET state='done',result=? WHERE run_id=? AND op_id=?",
                       (encode({"sha256": checksum(new)}), self.run_id, op_id))
            db.commit()
        return ToolReply("ok", "已写入并重新读取核对", True)

    def dispatch(self, *, run_id, operation_id, call, previous_wait):
        if run_id != self.run_id:
            return ToolReply("denied", "运行 ID 不匹配", False)
        action = call["function"]["name"]
        try:
            args = json.loads(call["function"]["arguments"])
            if not isinstance(args, dict):
                raise ValueError("工具参数必须为对象")
            self.event(action, str(args.get("path", "")))
            if action == "list_files":
                value = files_in(self.root, extensions=FILE_TYPES)
            elif action == "list_tasks":
                with closing(connect(self.db)) as db:
                    rows = select_tasks(board_rows(db, self.root), args)
                    value = {"count": len(rows), "items": rows[:100]}
                    if args.get("deliver", True):
                        put_result(db, self.run_id, dict(kind="tasks", title=f"找到 {len(rows)} 项待办",
                                   items=rows[:100], count=len(rows), preview="\n".join(map(describe, rows[:100]))))
            elif action == "list_zip":
                name = args["path"]
                members = unpack(self.root, read_bytes(safe_path(self.root, name, {".zip"})), listing=True)
                value = {"path": name, "files": members}
                if args.get("deliver", True):
                    with closing(connect(self.db)) as db:
                        put_result(db, self.run_id, dict(kind="zip_list", path=name, title="压缩包清单",
                                   preview="\n".join(f"{n} · {s} 字节" for n, s in members.items())))
            elif action == "read_file":
                value = self.read(args["path"])
            elif action == "filter_csv":
                value = self.table(args)
            elif action == "aggregate_csv":
                value = self.aggregate(args)
            elif action == "search_workspace":
                value = self.search(args)
            elif action == "show_note_lines":
                value = self.note_lines(args)
            elif action == "finish_readonly":
                value = self.finish_readonly(args["path"])
            elif action == "reply_to_user":
                text = args["text"]
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("回复内容为空")
                with closing(connect(self.db)) as db:
                    put_result(db, self.run_id, {"kind": "message", "text": text.strip()})
                value = "回复已送达"
            elif action in WRITE_TYPES or action in OFFICE_ACTIONS or action == "update_tasks":
                return self.write(action, args, operation_id, previous_wait)
            elif action == "explain_failure":
                return ToolReply("failed", str(args["reason"])[:1000], False)
            else:
                return ToolReply("denied", "工具未获授权", False)
            return ToolReply("ok", encode(value), True)
        except (ValueError, KeyError, TypeError, OverflowError, OSError, csv.Error) as exc:
            self.event(action, str(exc))
            return ToolReply("failed", f"{action}：{exc}", True)
