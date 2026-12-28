import asyncio
import json
from typing import Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from pathlib import Path
from backend.agent import run_agent_graph, stream_agent_graph
from backend.config import get_active_workspace

router = APIRouter()


class ChatRequest(BaseModel):
    message: str = None
    session_id: str = "default"
    approve: bool = False
    deny: bool = False
    # 逐条审批决策：{tool_call_id: bool}，未覆盖的写操作视为拒绝
    decisions: Optional[Dict[str, bool]] = None
    # 沙箱权限档位：ask=始终询问（人工审批），auto=帮我批准（沙箱内自动执行）
    perm: Optional[str] = None
    # 审批恢复时前端传来的该批待确认变更所属工作区，用于拦截跨项目误执行
    workspace: Optional[str] = None


def _guard_approval_workspace(req: ChatRequest) -> None:
    if req.approve or req.deny or req.decisions is not None:
        if req.workspace:
            cur_ws = Path(get_active_workspace()).resolve()
            ap_ws = Path(req.workspace).expanduser().resolve()
            if ap_ws != cur_ws:
                raise HTTPException(
                    status_code=409,
                    detail=f"跨项目审批已拦截：这批待确认变更属于 {ap_ws}，当前工作区是 {cur_ws}。请切回所属项目后再审批，避免写错目录。",
                )


def _scoped_sid(req: ChatRequest, request: Request) -> str:
    # 按登录用户隔离 LangGraph thread_id，避免跨账号串会话或复用他人待审批中断点
    user = getattr(request.state, "user", None) or {"id": 0}
    return f"u{user['id']}:{req.session_id}"


@router.post("/api/chat")
async def api_chat(req: ChatRequest, request: Request):
    """非流式兼容接口：与流式接口共用同一张 LangGraph 图与 checkpoint。"""
    _guard_approval_workspace(req)
    try:
        result = await run_agent_graph(
            message=req.message,
            session_id=_scoped_sid(req, request),
            approve=req.approve,
            deny=req.deny,
            decisions=req.decisions,
            perm=req.perm,
        )
        if result.get("need_approval"):
            return {
                "ok": True,
                "need_approval": True,
                "action": result["action"],
                "steps": result.get("steps", []),
            }
        return {
            "ok": True,
            "reply": result.get("reply", ""),
            "steps": result.get("steps", []),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/chat/stream")
async def api_chat_stream(req: ChatRequest, request: Request):
    """SSE 流式对话接口。

    事件类型（data: <json>）：
      status / think_delta / think_note / tool_start / tool_end /
      answer_delta / answer / done / error
    空行与 `: ping` 注释行为心跳；done 携带与非流式接口兼容的最终字段。
    """
    _guard_approval_workspace(req)
    sid = _scoped_sid(req, request)

    async def _gen():
        try:
            async for ev in stream_agent_graph(
                message=req.message,
                session_id=sid,
                approve=req.approve,
                deny=req.deny,
                decisions=req.decisions,
                perm=req.perm,
            ):
                if await request.is_disconnected():
                    break
                if ev is None:
                    yield ": ping\n\n"
                else:
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
        except asyncio.CancelledError:
            raise

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream; charset=utf-8",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
