import os
import stat
from datetime import datetime
from pathlib import Path

from backend.config import get_active_workspace, ensure_within_workspace


def _fmt_size(n: int) -> str:
    units = ["B", "KB", "MB", "GB"]
    v = float(n)
    for u in units:
        if v < 1024 or u == units[-1]:
            return f"{v:.1f} {u}" if u != "B" else f"{int(v)} B"
        v /= 1024
    return f"{n} B"


def _fmt_mode(mode: int) -> str:
    out = ""
    for flag, ch in ((stat.S_IRUSR, "r"), (stat.S_IWUSR, "w"), (stat.S_IXUSR, "x")):
        out += ch if mode & flag else "-"
    return out


def file_info(path: str) -> dict:
    """返回工作区内文件/目录的元信息（大小、行数、修改时间、权限、目录项统计等）。"""
    workspace = get_active_workspace().resolve()
    target = ensure_within_workspace(workspace / (path or "."))
    rel = str(target.relative_to(workspace)) if target != workspace else "."

    info = {
        "path": rel,
        "exists": target.exists(),
        "is_symlink": target.is_symlink(),
    }
    if not target.exists():
        return info

    st = target.lstat()
    info.update({
        "type": "directory" if target.is_dir() else ("file" if target.is_file() else "other"),
        "size_bytes": st.st_size,
        "size_human": _fmt_size(st.st_size),
        "modified_at": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "permissions": _fmt_mode(st.st_mode),
        "writable": os.access(target, os.W_OK),
    })

    if target.is_dir():
        try:
            entries = list(target.iterdir())
            files = sum(1 for e in entries if e.is_file())
            dirs = sum(1 for e in entries if e.is_dir())
            info["direct_children"] = len(entries)
            info["child_files"] = files
            info["child_dirs"] = dirs
            info["entries_preview"] = sorted(e.name for e in entries)[:50]
        except OSError as e:
            info["entries_error"] = str(e)
    elif target.is_file():
        try:
            raw = target.read_bytes()[: 8 * 1024 * 1024]
            if b"\x00" in raw[:4096]:
                info["binary"] = True
            else:
                info["binary"] = False
                info["lines"] = raw.count(b"\n") + (1 if raw and not raw.endswith(b"\n") else 0)
        except OSError:
            pass
    return info
