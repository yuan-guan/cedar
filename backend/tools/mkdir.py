from backend.config import get_active_workspace, ensure_within_workspace
from backend.tools._mutation import workspace_mutation


@workspace_mutation
def create_directory(path: str) -> dict:
    """在工作区内新建子目录（支持多级目录递归创建，已存在时幂等返回成功）。"""
    ws = get_active_workspace().resolve()
    target = ensure_within_workspace(ws / path)
    if target.exists() and not target.is_dir():
        raise FileExistsError(f"同名文件已存在，无法创建同名目录: {path}")
    if target == ws:
        return {"status": "ok", "path": "", "existed": True, "note": "工作区根目录已存在"}
    existed = target.exists()
    target.mkdir(parents=True, exist_ok=True)
    return {
        "status": "ok",
        "path": str(target.relative_to(ws)),
        "existed": existed,
    }
