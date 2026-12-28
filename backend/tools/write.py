import shutil

from backend.storage import atomic_writer
from backend.config import get_active_workspace
from backend.tools.file_state import checked_write_target
from backend.tools._mutation import workspace_mutation


@workspace_mutation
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
    ws = get_active_workspace()
    target = checked_write_target(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with atomic_writer(target) as stream:
        if append and target.exists():
            with target.open("rb") as src:
                shutil.copyfileobj(src, stream)
                if src.tell() and not content.startswith("\n"):
                    src.seek(-1, 2)
                    if src.read(1) != b"\n":
                        content = "\n" + content
        stream.write(content.encode("utf-8"))

    return {
        "status": "ok",
        "path": str(target.relative_to(ws)),
        "bytes": len(content.encode("utf-8")),
        "mode": "append" if append else "overwrite",
    }
