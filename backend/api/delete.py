from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.tools.delete import delete_file

router = APIRouter()


class DeleteRequest(BaseModel):
    path: str


@router.post("/api/delete")
def api_delete(req: DeleteRequest):
    """和对话工具共用单文件回收流程。"""
    try:
        return {"ok": True, **delete_file(req.path)}
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
