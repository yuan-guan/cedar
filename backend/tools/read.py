from pathlib import Path
from backend.config import get_active_workspace, ensure_within_workspace


def read_file(path: str, offset: int = 1, limit: int = 0) -> str:
    """
    读取工作目录内指定文件的内容。

    Args:
        path: 相对工作目录的文件路径。
        offset: 起始行号（从 1 开始），默认 1。
        limit: 读取的最大行数，0 表示不限制。
    """
    target = ensure_within_workspace(get_active_workspace() / path)
    if not target.exists():
        raise FileNotFoundError(f"File not found: {path}")
    if not target.is_file():
        raise ValueError(f"Not a file: {path}")

    with target.open("r", encoding="utf-8", errors="ignore") as f:
        lines = f.readlines()

    start = max(0, offset - 1)
    end = len(lines) if limit <= 0 else start + limit
    selected = lines[start:end]

    return "".join(selected)
