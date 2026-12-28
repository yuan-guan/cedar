"""LangGraph 路由、编译及 SQLite 检查点生命周期。"""
import asyncio

import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph

from backend.config import CEDAR_HOME
from .approval import approval_node, retry_node
from .execution import call_tools
from .model import call_model
from .planning import plan_batch
from .context import AgentState, MAX_ITERATIONS
from .tool_calls import needs_approval_for
from .verification import finalize_node, route_after_verify, verify_node


def route_tools(state: AgentState):
    """条件边：根据上一条 assistant 消息决定走向。

    注意顺序：先看有没有 tool_calls，再判轮次；无 tool_calls 时先进入 verify
    完成度核对节点，核对通过后才真正 END。
    """
    messages = state.get("messages") or []
    last = messages[-1] if messages else None
    if not last or last.get("role") != "assistant" or not last.get("tool_calls"):
        return "verify"
    if state.get("iterations", 0) >= MAX_ITERATIONS:
        return "finalize"
    if any(needs_approval_for(tc["function"]["name"]) for tc in last["tool_calls"]):
        return "approval"
    return "tools"


def _build_graph(checkpointer):
    builder = StateGraph(AgentState)
    builder.add_node("call_model", call_model)
    builder.add_node("plan", plan_batch)
    builder.add_node("tools", call_tools)
    builder.add_node("approval", approval_node)
    builder.add_node("verify", verify_node)
    builder.add_node("finalize", finalize_node)
    builder.add_node("retry", retry_node)
    builder.add_conditional_edges(START, lambda s: "retry" if s.get("retrying") else "call_model",
                                  ["call_model", "retry"])
    builder.add_edge("retry", END)
    builder.add_edge("call_model", "plan")
    builder.add_conditional_edges(
        "plan",
        route_tools,
        {"tools": "tools", "approval": "approval", "verify": "verify", "finalize": "finalize"},
    )
    builder.add_edge("tools", "call_model")
    builder.add_conditional_edges("approval", lambda state: END if state.get("stop_batch") else "call_model", ["call_model", END])
    builder.add_conditional_edges(
        "verify",
        route_after_verify,
        {"call_model": "call_model", END: END},
    )
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=checkpointer)


# checkpoint 落盘文件：进程重启后会话上下文与待审批状态仍可恢复（含 interrupt 断点）
CHECKPOINT_DB = CEDAR_HOME / "checkpoints.sqlite"

# 编译后的图：懒加载单例。AsyncSqliteSaver 需要在运行中的事件循环里创建，
# 因此不能在模块 import 时构建，改为首次请求时在 get_graph() 里初始化。
GRAPH = None
_GRAPH_LOCK = asyncio.Lock()


async def get_graph():
    global GRAPH
    if GRAPH is None:
        async with _GRAPH_LOCK:
            if GRAPH is None:
                CHECKPOINT_DB.parent.mkdir(parents=True, exist_ok=True)
                conn = await aiosqlite.connect(str(CHECKPOINT_DB))
                checkpointer = AsyncSqliteSaver(conn)
                await checkpointer.setup()
                GRAPH = _build_graph(checkpointer)
    return GRAPH


async def close_graph():
    global GRAPH
    async with _GRAPH_LOCK:
        if GRAPH is not None:
            await GRAPH.checkpointer.conn.close()
            GRAPH = None
