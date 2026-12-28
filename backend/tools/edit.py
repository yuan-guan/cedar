from backend.storage import atomic_text
from backend.config import get_active_workspace
from backend.tools.file_state import checked_write_target
from backend.tools._mutation import workspace_mutation


@workspace_mutation
def replace_in_file(path: str, old_text: str, new_text: str, replace_all: bool = False) -> dict:
    """在工作区内对文件做精确文本替换（默认要求 old_text 唯一出现）。

    使用 newline='' 读写以保留原文件的换行符风格（CRLF 或 LF）。
    """
    if not old_text:
        raise ValueError("old_text 不能为空（若需整文件写入请使用 write_file）")

    ws = get_active_workspace().resolve()
    target = checked_write_target(path)
    if not target.exists():
        raise FileNotFoundError(f"文件不存在: {path}")
    if not target.is_file():
        raise ValueError(f"目标不是文件: {path}")

    with target.open("r", encoding="utf-8", newline="") as f:
        original = f.read()

    count = original.count(old_text)
    if count == 0:
        raise ValueError(f"未在 {path} 中找到 old_text 指定的原文，请先用 read_file 核对缩进与换行")
    if count > 1 and not replace_all:
        raise ValueError(
            f"old_text 在 {path} 中出现了 {count} 次、不唯一；"
            "请补充更多上下文使其唯一，或确认全部替换时传 replace_all=True"
        )

    updated = original.replace(old_text, new_text) if replace_all else original.replace(old_text, new_text, 1)
    replaced = count if replace_all else 1
    atomic_text(target, updated)

    return {
        "status": "ok",
        "path": str(target.relative_to(ws)),
        "replacements": replaced,
        "bytes": len(updated.encode("utf-8")),
    }
