from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from backend.tools.write import write_file

router = APIRouter()


class WriteRequest(BaseModel):
    path: str
    content: str
    append: bool = False


@router.post("/api/write")
def api_write(req: WriteRequest):
    """直接写文件接口。"""
    try:
        result = write_file(req.path, req.content, req.append)
        return {"ok": True, **result}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
