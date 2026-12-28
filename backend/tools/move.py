import shutil

from backend.config import get_active_workspace, ensure_within_workspace
from backend.tools._mutation import workspace_mutation


@workspace_mutation
def move_file(src: str, dst: str, overwrite: bool = False) -> dict:
    """在工作区内移动或重命名文件/目录（src → dst，均须在沙箱工作区内）。"""
    ws = get_active_workspace().resolve()
    s = ensure_within_workspace(ws / src)
    d = ensure_within_workspace(ws / dst)

    if s == d:
        raise ValueError("源路径与目标路径相同，无需移动")
    if not s.exists():
        raise FileNotFoundError(f"源路径不存在: {src}")
    if d == ws:
        raise ValueError("不允许移动/覆盖工作区根目录本身")

    # 防止把目录移动到它自己的子目录下造成死循环
    if s.is_dir() and d.is_relative_to(s):
        raise ValueError("不能将目录移动到它自身的子目录中")

    existed = d.exists()
    if existed and not overwrite:
        raise FileExistsError(f"目标位置已存在: {dst}（如需覆盖同名文件请传 overwrite=True）")

    d.parent.mkdir(parents=True, exist_ok=True)
    if existed:
        if d.is_dir():
            raise IsADirectoryError("出于安全考虑，不支持覆盖已存在的目录，请先换一个目标目录名")
        if not s.is_file() or not d.is_file():
            raise ValueError("仅支持普通文件之间的覆盖移动")
        # 同一文件系统原子替换，跨卷覆盖安全失败，不预先删除目标。
        s.replace(d)
    else:
        shutil.move(str(s), str(d))
    return {
        "status": "ok",
        "src": str(s.relative_to(ws)),
        "dst": str(d.relative_to(ws)),
        "overwritten": existed,
    }
