from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.tools.list import list_directory

router = APIRouter()


class ListRequest(BaseModel):
    path: str = ""


@router.post("/api/list")
def api_list(req: ListRequest):
    """列出工作区内文件。"""
    try:
        files = list_directory(req.path)
        return {"ok": True, "files": files}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
