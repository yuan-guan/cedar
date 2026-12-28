"""对话 API 的公共入口，负责会话互斥、审批恢复和 SSE 事件。"""
import asyncio
import traceback

from langgraph.types import Command

from backend.config import LLM_API_KEY, get_active_workspace, workspace_scope, workspace_available
from backend.agent_runtime.approval import validate_resume
from backend.agent_runtime.context import MAX_ITERATIONS, TaskConflict, RUN_CONTEXTS, new_ctx
from backend.agent_runtime.graph import close_graph, get_graph
from backend.agent_runtime.mcp_client import MCP_CLIENT
from backend.agent_runtime.responses import extract_reply
from backend.agent_runtime.planning import public_plan


async def close_agent():
    await MCP_CLIENT.close()
    await close_graph()


async def ensure_connected():
    if not LLM_API_KEY:
        raise RuntimeError(
            "LLM_API_KEY is not configured. "
            "Please copy .env.example to .env and fill in your API key."
        )
    await MCP_CLIENT.connect()


async def run_agent_graph(
    message: str = None,
    session_id: str = None,
    approve: bool = False,
    deny: bool = False,
    decisions: dict = None,
    perm: str = None,
    _ctx: dict = None,
    approval_id: str = None,
    retry_id: str = None,
) -> dict:
    """运行 Agent（LangGraph 图编排 + MCP 工具）。

    返回 dict：
      - {"reply": "...", "steps": [...]}               正常结束
      - {"need_approval": True, "action": {...}, "steps": [...]}  需要用户确认写操作
    """
    with workspace_scope(get_active_workspace()):
        return await _run_bound_task(message, session_id, approve, deny, decisions, perm, _ctx, approval_id, retry_id)


async def _run_bound_task(message, session_id, approve, deny, decisions, perm, _ctx, approval_id, retry_id):
    await ensure_connected()
    graph = await get_graph()
    thread_key = session_id or "default"
    perm_val = perm if perm in ("ask", "auto") else "ask"
    config = {"configurable": {"thread_id": thread_key}, "recursion_limit": 4 * MAX_ITERATIONS + 8}
    if thread_key in RUN_CONTEXTS:
        raise TaskConflict("该会话已有任务正在执行")
    if sum((bool(message), bool(approve), bool(deny), decisions is not None, retry_id is not None)) != 1:
        raise TaskConflict("请单独提交消息、审批决定或重试请求")
    ctx = _ctx if _ctx is not None else new_ctx(None)
    resuming = bool(approve or deny or decisions is not None)
    RUN_CONTEXTS[thread_key] = ctx

    try:
        previous = await graph.aget_state(config)
        ws = get_active_workspace()
        if not workspace_available(ws):
            raise TaskConflict("请先选择有效工作目录")
        pending = [i for task in previous.tasks for i in task.interrupts]
        bound = previous.values.get("workspace")
        if bound and bound != str(ws):
            raise TaskConflict("此会话属于其他工作区，请切回原项目或新建会话")
        if resuming:
            ctx["approved_versions"] = validate_resume(pending, ws, approval_id, decisions, deny)
            ctx["pending_approval"] = pending[0].value
        elif pending:
            raise TaskConflict("请先处理待审批操作，或新建会话")
        if retry_id is not None:
            if (previous.next or not bound or retry_id != previous.config["configurable"]["checkpoint_id"]
                    or not any(i["retryable"] for i in previous.values.get("plan") or [])):
                raise TaskConflict("重试请求已过期，或没有可重试的变更")
            await graph.ainvoke({"retrying": True}, config)
        elif decisions is not None:
            await graph.ainvoke(
                Command(resume={"action": "partial", "decisions": decisions}), config
            )
        elif approve or deny:
            decision = {"action": "approve" if approve else "deny"}
            await graph.ainvoke(Command(resume=decision), config)
        elif message:
            await graph.ainvoke({
                "messages": [{"role": "user", "content": message}],
                "iterations": 0, "perm": perm_val, "workspace": str(ws),
                "stop_batch": False, "retrying": False, "verify_retries": 0, "plan": [],
            }, config)
        else:
            raise ValueError("缺少 message 或 approve/deny/decisions 参数")

        snapshot = await graph.aget_state(config)
        steps_out = [dict(s) for s in ctx.get("steps", [])]
        plan = public_plan(snapshot.values)
        if snapshot.next:
            interrupts = [i for task in snapshot.tasks for i in task.interrupts]
            if len(interrupts) != 1:
                raise TaskConflict("任务状态异常，请重新发起任务")
            payload = {**interrupts[0].value, "approval_id": interrupts[0].id}
            return {"need_approval": True, "action": payload, "steps": steps_out, "plan": plan}

        messages = snapshot.values.get("messages", [])
        unresolved = any(i["status"] in ("failed", "pending_verification") and i["decision"] != "not_required"
                         for i in snapshot.values.get("plan") or [])
        result = {"reply": extract_reply(messages), "steps": steps_out, "plan": plan,
                  "incomplete": unresolved or bool(ctx.get("incomplete"))}
        if any(i["retryable"] for i in snapshot.values.get("plan") or []):
            result["retry_id"] = snapshot.config["configurable"]["checkpoint_id"]
        return result
    finally:
        if RUN_CONTEXTS.get(thread_key) is ctx:
            RUN_CONTEXTS.pop(thread_key, None)


async def stream_agent_graph(
    message: str = None,
    session_id: str = None,
    approve: bool = False,
    deny: bool = False,
    decisions: dict = None,
    perm: str = None,
    approval_id: str = None,
    retry_id: str = None,
):
    """流式包装器：在独立任务里驱动同一张 LangGraph 图，边跑边 yield SSE 事件 dict。

    yield None 表示心跳（调用方转成 SSE 注释行 : ping），避免长推理期间连接空闲。
    客户端断开 / 取消时会 cancel 底层图任务。
    """
    q = asyncio.Queue()
    ctx = new_ctx(q)
    task = asyncio.create_task(
        run_agent_graph(
            message=message,
            session_id=session_id,
            approve=approve,
            deny=deny,
            decisions=decisions,
            perm=perm,
            _ctx=ctx,
            approval_id=approval_id,
            retry_id=retry_id,
        )
    )
    # 完成标记排在最后一个事件之后，避免每次结束都等到心跳超时。
    finished = object()
    task.add_done_callback(lambda _: q.put_nowait(finished))
    try:
        yield {"type": "status", "label": "正在连接本地模型与工具环境…"}
        while True:
            try:
                ev = await asyncio.wait_for(q.get(), timeout=1.0)
                if ev is finished:
                    break
                yield ev
            except asyncio.TimeoutError:
                yield None
        res = await task
        yield {"type": "done", "ok": True, **res}
    except asyncio.CancelledError:
        task.cancel()
        raise
    except TaskConflict as e:
        yield {"type": "error", "detail": str(e)}
    except Exception as e:
        traceback.print_exc()
        if not task.done():
            task.cancel()
        yield {"type": "error", "detail": str(e)}
    finally:
        if not task.done():
            task.cancel()
