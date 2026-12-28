from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from backend.tools.read import read_file

router = APIRouter()


class ReadRequest(BaseModel):
    path: str
    offset: int = 1
    limit: int = 0


@router.post("/api/read")
def api_read(req: ReadRequest):
    """直接读文件接口。"""
    try:
        content = read_file(req.path, req.offset, req.limit)
        return {"ok": True, "content": content}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
