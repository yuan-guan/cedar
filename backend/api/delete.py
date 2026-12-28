import os
import shutil

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.config import get_active_workspace, ensure_within_workspace

router = APIRouter()


class DeleteRequest(BaseModel):
    path: str


@router.post("/api/delete")
def api_delete(req: DeleteRequest):
    """删除工作区内的文件或目录。"""
    try:
        target = ensure_within_workspace(get_active_workspace() / req.path)

        if not target.exists():
            raise FileNotFoundError(f"File not found: {req.path}")

        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()

        return {"ok": True, "message": f"Deleted: {req.path}"}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
