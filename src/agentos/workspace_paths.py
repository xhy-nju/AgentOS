"""Workspace path and file-type rules shared by desktop tools and previews."""
import hashlib
from pathlib import PureWindowsPath
import stat

TEXT_TYPES = {".md", ".txt", ".csv"}
DOCUMENT_TYPES = TEXT_TYPES | {".pdf", ".docx", ".xlsx", ".pptx", ".png", ".jpg", ".jpeg", ".ics"}
FILE_TYPES = DOCUMENT_TYPES | {".zip", ".eml"}


def checksum(data):
    return hashlib.sha256(data).hexdigest()


def is_link(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def scoped_path(root, name):
    if not isinstance(name, str) or not name or "\\" in name:
        raise ValueError("请输入工作目录内的相对路径，子目录用 / 分隔")
    parts = name.split("/")
    if any(p.startswith(".") or p.endswith((" ", ".")) or not p or PureWindowsPath(p).is_reserved()
           or any(c in '<>:"|?*' or ord(c) < 32 for c in p) for p in parts):
        raise ValueError("此路径不在可操作的工作文件范围内")
    path = root
    for part in parts:
        path = path / part
        if is_link(path):
            raise ValueError("工作目录中的链接不可用作工具路径")
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError("路径超出工作目录")
    return resolved


def safe_path(root, name, extensions=TEXT_TYPES):
    resolved = scoped_path(root, name)
    if resolved.suffix.lower() not in extensions:
        raise ValueError("文件类型不受此操作支持")
    return resolved
