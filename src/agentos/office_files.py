"""Prepare bounded, deterministic office files for a specific approved workspace action."""
from datetime import date, datetime, timedelta, timezone
from email import policy
from email.errors import MessageError
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesParser
import io
import mimetypes
import os
from pathlib import Path, PurePosixPath
import stat
import tempfile
from uuid import NAMESPACE_URL, uuid5
import zipfile
import zlib

from .task_board import board_rows, iso_day, single_line
from .workspace_paths import DOCUMENT_TYPES, FILE_TYPES, checksum, safe_path, scoped_path

MAX_ITEM = 16 * 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024
MAX_ENTRIES = 100
FORMATS = {"pack_zip": ".zip", "export_calendar": ".ics", "draft_email": ".eml"}
FOLDERS = {"extract_zip", "organize_files"}
OFFICE_ACTIONS = set(FORMATS) | FOLDERS
TITLES = {"pack_zip": "生成 ZIP 压缩包", "extract_zip": "解压到新目录", "organize_files": "分类归档",
          "export_calendar": "生成日历提醒", "draft_email": "保存邮件草稿"}


def read_bytes(path, limit=MAX_TOTAL):
    if not path.is_file() or path.stat().st_size > limit:
        raise ValueError(f"文件不存在或超过 {limit // (1024*1024)} MiB：{path.name}")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("文件读取期间超过大小限制")
    return data


def names_list(names, *, empty=False):
    if not isinstance(names, list) or len(names) > MAX_ENTRIES or not names and not empty:
        raise ValueError("请提供具体文件清单，每次最多 100 个文件")
    if any(not isinstance(n, str) for n in names) or len({n.casefold() for n in names}) != len(names):
        raise ValueError("清单含重复或无效文件名")
    return names


def load_members(root, names, types, sources):
    members = {}
    size = 0
    for name in names:
        data = read_bytes(safe_path(root, name, types), min(MAX_ITEM, MAX_TOTAL - size))
        sources[name] = checksum(data)
        members[name] = data
        size += len(data)
    return members


def category(name):
    ext = PurePosixPath(name).suffix.lower()
    if ext in {".png", ".jpg", ".jpeg"}:
        return "图片"
    if ext in {".csv", ".xlsx"}:
        return "表格"
    if ext == ".pptx":
        return "演示文稿"
    return "文档"


def zip_bytes(members):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, data in members.items():
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return output.getvalue()


def unpack(root, data, *, selected=None, listing=False):
    result, seen, dirs, files = {}, {}, set(), set()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES or sum(i.file_size for i in entries) > MAX_TOTAL:
                raise ValueError("ZIP 超过 100 项或解压后超过 32 MiB")
            for info in entries:
                name = info.orig_filename.removesuffix("/")
                scoped_path(root, name)
                if (info.flag_bits & 1 or info.file_size > MAX_ITEM
                        or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFDIR, stat.S_IFREG)):
                    raise ValueError("不支持加密、链接或超限的 ZIP 条目")
                parts = name.split("/")
                for n in range(1, len(parts)+1):
                    full = "/".join(parts[:n])
                    folded = full.casefold()
                    if seen.setdefault(folded, full) != full or folded in files:
                        raise ValueError("ZIP 内含重名或冲突路径")
                    if n < len(parts) or info.is_dir():
                        dirs.add(folded)
                if info.is_dir():
                    continue
                if folded in dirs:
                    raise ValueError("ZIP 内文件与目录重名")
                files.add(folded)
                if selected is not None and name not in selected:
                    continue
                if not listing and PurePosixPath(name).suffix.lower() not in DOCUMENT_TYPES:
                    raise ValueError(f"不支持解包此文件类型：{name}")
                result[name] = info.file_size if listing else archive.read(info)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, zlib.error, EOFError) as exc:
        raise ValueError("ZIP 文件损坏或压缩方式不受支持") from exc
    if selected is not None and set(selected) != result.keys():
        raise ValueError("ZIP 中没有所选的全部文件")
    return result


def ical_escape(text):
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")


def ical_line(line):
    chunks, buf = [], bytearray()
    for ch in line:
        encoded = ch.encode("utf-8")
        if len(buf) + len(encoded) > 75:
            chunks.append(bytes(buf))
            buf = bytearray(b" ")
        buf.extend(encoded)
    return b"\r\n".join([*chunks, bytes(buf)])


def calendar(events, tasks, root, stamp):
    if not isinstance(events, list) or not 1 <= len(events) <= MAX_ENTRIES:
        raise ValueError("需要 1–100 个日历事件")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//AgentOS//Desktop//ZH", "CALSCALE:GREGORIAN"]
    preview, used = [], set()
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("日历事件需要包含事件字段")
        task = None
        if "task_id" in event:
            if type(event["task_id"]) is not int or event["task_id"] not in tasks:
                raise ValueError("请先查询任务板，使用有效的待办编号")
            task = tasks[event["task_id"]]
        title = single_line(event.get("title", task["title"] if task else ""))
        start = single_line(event.get("start", task["due"] if task else ""), 40)
        end = event.get("end", "")
        minutes = event.get("remind_minutes")
        if minutes is not None and (type(minutes) is not int or not 0 <= minutes <= 525600):
            raise ValueError("提醒提前量须为 0–525600 分钟")
        if len(start) == 10:
            day = date.fromisoformat(iso_day(start))
            until = date.fromisoformat(iso_day(end)) if end else day + timedelta(days=1)
            if until <= day:
                raise ValueError("全天事件的结束日期须晚于开始日期（不含结束日）")
            times = [f"DTSTART;VALUE=DATE:{day:%Y%m%d}", f"DTEND;VALUE=DATE:{until:%Y%m%d}"]
        else:
            begin = datetime.fromisoformat(start)
            finish = datetime.fromisoformat(end) if end else begin + timedelta(hours=1)
            if not begin.tzinfo or not finish.tzinfo or finish <= begin:
                raise ValueError("定时事件须带时区偏移，且结束晚于开始")
            times = [f"{label}:{dt.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}"
                     for label, dt in (("DTSTART", begin), ("DTEND", finish))]
        identity = f'{root}/task/{task["id"]}' if task else f"{root}/event/{title}/{start}"
        uid = str(uuid5(NAMESPACE_URL, identity)) + "@agentos.local"
        if uid in used:
            raise ValueError("同一事件重复出现")
        used.add(uid)
        lines.extend(["BEGIN:VEVENT", "UID:"+uid, "DTSTAMP:"+stamp, "SUMMARY:"+ical_escape(title), *times])
        if minutes is not None:
            lines.extend(["BEGIN:VALARM", f"TRIGGER:-PT{minutes}M", "ACTION:DISPLAY",
                          "DESCRIPTION:"+ical_escape(title), "END:VALARM"])
        lines.append("END:VEVENT")
        preview.append(f"{start}  {title}" + (f" → {end}" if end else "") +
                       (f" · 提前 {minutes} 分钟提醒" if minutes is not None else ""))
    lines.append("END:VCALENDAR")
    return b"\r\n".join(ical_line(line) for line in lines)+b"\r\n", "\n".join(preview)


def mail(args, members):
    addrs = args["to"]
    if not isinstance(addrs, list) or len(addrs) > 50:
        raise ValueError("收件人须为邮箱地址列表，可以留空")
    try:
        recipients = [Address(addr_spec=single_line(s, 254)) for s in addrs]
    except (MessageError, IndexError) as exc:
        raise ValueError("收件人邮箱地址无效") from exc
    if any(not a.domain or not a.username for a in recipients):
        raise ValueError("收件人邮箱地址无效")
    subject = single_line(args["subject"], 250)
    body = args["body"]
    if not isinstance(body, str) or not body.strip() or len(body) > 20000:
        raise ValueError("草稿正文须为 1–20000 字")
    msg = EmailMessage(policy=policy.SMTP)
    msg["X-Unsent"] = "1"
    if recipients:
        msg["To"] = recipients
    msg["Subject"] = subject
    msg.set_content(body)
    for name, data in members.items():
        main, sub = (mimetypes.guess_type(name)[0] or "application/octet-stream").split("/", 1)
        msg.add_attachment(data, maintype=main, subtype=sub, filename=PurePosixPath(name).name)
    if members:
        boundary = "agentos-" + checksum((subject+body+"\n".join(members)).encode())[:32]
        while boundary in body:
            boundary += "x"
        msg.set_boundary(boundary)
    return msg.as_bytes(), (f"收件人：{', '.join(addrs) or '待填写'}\n主题：{subject}\n"
                            f"附件：{', '.join(members) or '无'}\n\n{body}")


def office_plan(db, world, action, args, stamp):
    name = args["path"]
    path = scoped_path(world.root, name) if action in FOLDERS else safe_path(world.root, name, {FORMATS[action]})
    if path.exists() or not path.parent.is_dir():
        raise ValueError("请选择现有目录下尚未使用的输出名称")
    sources = {}
    if action == "export_calendar":
        rows = {r["id"]: r for r in board_rows(db, world.root)}
        data, preview = calendar(args["events"], rows, world.root, stamp)
        content = {"": data}
    elif action == "extract_zip":
        source = args["source"]
        data = read_bytes(safe_path(world.root, source, {".zip"}))
        sources[source] = checksum(data)
        selected = names_list(args["members"], empty=True)
        content = unpack(path, data, selected=set(selected) if selected else None)
        if not content:
            raise ValueError("所选 ZIP 没有可提取的文件")
        preview = "来源：" + source + "\n" + "\n".join(content)
    elif action == "draft_email":
        names = names_list(args.get("attachments", []), empty=True)
        if len({Path(n).name.casefold() for n in names}) != len(names):
            raise ValueError("附件不能有重名文件")
        members = load_members(world.root, names, DOCUMENT_TYPES | {".zip"}, sources)
        data, preview = mail(args, members)
        content = {"": data}
    else:
        members = load_members(world.root, names_list(args["files"]), DOCUMENT_TYPES, sources)
        if action == "pack_zip":
            content, preview = {"": zip_bytes(members)}, "\n".join(members)
        else:
            content = {category(n)+"/"+n: raw for n, raw in members.items()}
            preview = "\n".join(f"{n} → {category(n)}/{n}" for n in members)
    if sum(map(len, content.values())) > MAX_TOTAL:
        raise ValueError("产物超过 32 MiB，请减少文件或附件")
    return (dict(path=name, title=TITLES[action], preview=preview, original=None, sources=sources,
                 manifest={n: checksum(data) for n, data in content.items()}, stamp=stamp), content)


def publish(root, name, content, folder):
    target = scoped_path(root, name)
    if target.exists():
        raise ValueError("目标已存在")
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".agentos-") as tmp:
        staged = Path(tmp)/"output"
        if folder:
            staged.mkdir()
        for relative, data in content.items():
            file = scoped_path(staged, relative) if folder else staged
            file.parent.mkdir(parents=True, exist_ok=True)
            with file.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        if os.name == "nt":
            staged.rename(target)  # No replacement, including empty existing folders.
        elif not folder:
            os.link(staged, target)
        else:
            # Linux renameat2 atomically refuses a competing destination directory.
            import ctypes
            libc = ctypes.CDLL(None, use_errno=True)
            if not hasattr(libc, "renameat2"):
                raise ValueError("此平台不支持无覆盖的目录发布")
            if libc.renameat2(-100, os.fsencode(staged), -100, os.fsencode(target), 1):
                raise OSError(ctypes.get_errno(), "无法发布目录")


def file_preview(root, name):
    path = safe_path(root, name, FILE_TYPES)
    data = read_bytes(path)
    suffix = path.suffix.lower()
    if suffix == ".zip":
        content = unpack(root, data, listing=True)
        text = "\n".join(f"{n} · {size:,} 字节" for n, size in content.items())
    elif suffix == ".eml":
        msg = BytesParser(policy=policy.default).parsebytes(data)
        body = msg.get_body(preferencelist=("plain",))
        text = (f"收件人：{msg.get('To', '')}\n主题：{msg.get('Subject', '')}\n附件："
                + "、".join(a.get_filename() or "附件" for a in msg.iter_attachments())
                + "\n\n" + (str(body.get_content())[:22000] if body else ""))
    elif suffix == ".ics":
        text = data.decode("utf-8-sig")[:22000]
    else:
        text = f"{path.name}\n类型：{suffix}\n大小：{len(data):,} 字节"
    return dict(path=name, text=text, sha256=checksum(data), root=str(root), format=suffix[1:].upper())
