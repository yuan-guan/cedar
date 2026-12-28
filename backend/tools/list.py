import os
from pathlib import Path

from backend.config import get_active_workspace, ensure_within_workspace


def list_directory(path: str = "") -> list:
    """
    列出工作目录内指定目录的文件清单（递归）。

    Args:
        path: 相对工作目录的目录路径，留空则列出整个工作区。

    Returns:
        文件相对路径列表（按字母顺序）。
    """
    if path:
        target = ensure_within_workspace(get_active_workspace() / path)
    else:
        target = get_active_workspace().resolve()

    if not target.exists():
        return []
    if not target.is_dir():
        raise ValueError(f"Not a directory: {path}")

    files = []
    for root, _dirs, filenames in os.walk(target):
        rel_root = Path(root).relative_to(target)
        for filename in filenames:
            file_path = rel_root / filename
            files.append(str(file_path.as_posix()))

    return sorted(files)
