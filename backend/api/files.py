from pathlib import Path

from fastapi import APIRouter, HTTPException

from backend.config import get_active_workspace, ensure_within_workspace

router = APIRouter()


def _build_tree(path, base_path=None):
    """递归构建文件树结构。"""
    if base_path is None:
        base_path = path

    if not path.exists():
        return None

    rel_path = path.relative_to(base_path) if path != base_path else Path(".")

    if path.is_file():
        return {"name": path.name, "type": "file", "path": str(rel_path)}

    children = []
    try:
        # 排除隐藏目录和系统目录
        exclude_dirs = {".git", "__pycache__", ".venv", "node_modules", ".idea", ".pytest_cache"}

        for item in sorted(path.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if item.name.startswith(".") and item.is_dir():
                continue
            if item.name in exclude_dirs:
                continue

            child = _build_tree(item, base_path)
            if child:
                children.append(child)
    except PermissionError:
        pass

    return {"name": path.name, "type": "directory", "path": str(rel_path), "children": children}


def _build_children_tree(workspace_path: Path):
    """
    只构建树的工作区子节点（不包括工作区目录本身）。
    例如：如果工作区是 /path/to/workspace/
         且里面包含 README.md 和 src/ 目录
         则返回这些子节点的列表，而不是包含工作区根目录名的树
    """
    if not workspace_path.exists():
        return None

    # 排除隐藏文件和 macOS 系统文件
    exclude_files = {".DS_Store", ".metadata"}
    exclude_dirs = {".git", "__pycache__", ".venv", "node_modules", ".idea", ".pytest_cache"}

    children = []
    try:
        for item in sorted(workspace_path.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            # 跳过隐藏目录和系统目录
            if item.name.startswith(".") and item.is_dir():
                continue
            if item.name in exclude_dirs:
                continue

            # 跳过隐藏文件和 macOS 系统文件
            if item.name.startswith("."):
                continue
            if item.name in exclude_files:
                continue

            child = _build_tree(item, workspace_path)
            if child:
                children.append(child)
    except PermissionError:
        pass

    return children


@router.get("/api/files")
def api_files():
    """获取工作区的文件树结构（只显示工作区内的内容，不包含工作区目录本身）。"""
    try:
        workspace = get_active_workspace().resolve()
        if not workspace.exists():
            return {"ok": True, "tree": None}

        # 获取工作区的直接子节点列表
        children = _build_children_tree(workspace)

        # 如果有文件，返回列表；否则返回 null
        return {"ok": True, "tree": children if children else None}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
