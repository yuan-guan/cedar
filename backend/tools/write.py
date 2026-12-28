import os
from pathlib import Path
from backend.config import get_active_workspace, ensure_within_workspace


def write_file(path: str, content: str, append: bool = False) -> dict:
    """
    向工作目录内指定文件写入内容。

    Args:
        path: 相对工作目录的文件路径。
        content: 要写入的内容。
        append: 为 True 时追加，为 False 时覆盖。

    Returns:
        包含写入结果信息的字典。
    """
    target = ensure_within_workspace(get_active_workspace() / path)
    target.parent.mkdir(parents=True, exist_ok=True)

    # 追加时补一个换行分隔：本地小模型经常不带前导 \n，直接追加会把两行粘在一起
    if append and target.exists() and target.stat().st_size > 0:
        try:
            with target.open("rb") as f:
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n" and not content.startswith("\n"):
                    content = "\n" + content
        except OSError:
            pass

    mode = "a" if append else "w"
    with target.open(mode, encoding="utf-8") as f:
        f.write(content)

    return {
        "status": "ok",
        "path": str(target.relative_to(get_active_workspace())),
        "bytes": len(content.encode("utf-8")),
        "mode": "append" if append else "overwrite",
    }
