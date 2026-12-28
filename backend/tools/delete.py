import shutil
from datetime import datetime
from pathlib import Path

from backend.config import PROJECT_ROOT, CEDAR_HOME, get_active_workspace, ensure_within_workspace

# 删除前自动备份到项目本地回收目录（位于工作区之外、已加入 .gitignore，可人工找回）
TRASH_DIR = CEDAR_HOME / "trash"


def delete_file(path: str) -> dict:
    """软删除工作区内单个文件：先把原内容备份到项目回收目录，再删除文件。

    仅支持单个文件，拒绝删除目录或工作区根目录。
    """
    ws = get_active_workspace().resolve()
    raw = Path(ws) / (path or "")
    if raw.is_symlink():
        raise ValueError("不支持删除符号链接，请直接对实际文件路径操作")
    target = ensure_within_workspace(raw)
    if target == ws:
        raise ValueError("不允许删除工作区根目录")
    if not target.exists():
        raise FileNotFoundError(f"目标文件不存在: {path}")
    if target.is_dir():
        raise IsADirectoryError("出于安全考虑不支持删除目录，delete_file 仅用于删除单个具体文件")

    rel = target.relative_to(ws)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = TRASH_DIR / stamp
    backup_path = backup_dir / rel
    n = 1
    while backup_path.exists():
        backup_dir = TRASH_DIR / f"{stamp}_{n}"
        backup_path = backup_dir / rel
        n += 1

    backup_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(target), str(backup_path))
    target.unlink()

    try:
        backup_display = str(backup_path)
    except ValueError:
        backup_display = str(backup_path)
    return {
        "status": "ok",
        "path": rel.as_posix(),
        "deleted": True,
        "backup_path": backup_display,
        "message": f"文件已删除，原内容已备份至 {backup_display}，需要时可恢复。",
    }
