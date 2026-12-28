"""知识库管理接口：后台异步重建 + 进度轮询。

- POST /api/kb/rebuild  启动（或复用）当前工作区的后台索引构建，立即返回
- GET  /api/kb/progress 读取当前工作区的构建进度（前端轮询）
"""

from fastapi import APIRouter, HTTPException

from backend.config import get_active_workspace
from backend.kb_job import start_rebuild
from backend.kb_state import read_job

router = APIRouter()


@router.post("/api/kb/rebuild")
def api_rebuild_kb():
    """触发当前工作区的知识库后台重建（不阻塞，立即返回）。"""
    ws = get_active_workspace()
    try:
        job, started_new = start_rebuild(ws)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    if started_new:
        return {"ok": True, "started_new": True, "message": "重建任务已启动，正在后台索引…", "job": job}
    return {"ok": True, "started_new": False, "message": "已有重建任务正在进行", "job": job}


@router.get("/api/kb/progress")
def api_kb_progress():
    """读取当前工作区的知识库构建进度。"""
    ws = get_active_workspace()
    return {"ok": True, **read_job(ws)}
