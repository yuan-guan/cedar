"""可持久化的图状态，以及仅在本次请求有效的事件队列和轨迹。"""
import os
from typing import Annotated, Dict, Optional, TypedDict

# 最大工具调用轮次（护栏：防止模型陷入无限工具循环）。每次新的用户消息会重置计数。
MAX_ITERATIONS = int(os.getenv("MAX_ITERATIONS", "10"))


def _concat_messages(left, right):
    """messages 通道的 reducer：始终追加，不做去重。"""
    return list(left or []) + list(right or [])


class AgentState(TypedDict):
    messages: Annotated[list, _concat_messages]
    iterations: int
    perm: str
    verify_retries: int
    verify_decision: str
    workspace: str
    stop_batch: bool
    plan: list
    retrying: bool


class TaskConflict(ValueError):
    """会话、工作区或待审批批次已发生变化。"""


# 当前正在执行的请求上下文：key 为 thread_id（不含不可序列化对象进 checkpoint config）。
# 节点通过 config["configurable"]["thread_id"] 取回队列与工具轨迹收集器。
RUN_CONTEXTS: Dict[str, dict] = {}


def new_ctx(queue=None) -> dict:
    return {
        "queue": queue, "steps": [], "answer_text": "", "round_start_answer": "",
        "incomplete": False,
    }


def ctx_from_config(config) -> Optional[dict]:
    if not config or not isinstance(config, dict):
        return None
    tid = (config.get("configurable") or {}).get("thread_id")
    return RUN_CONTEXTS.get(tid) if tid else None


def emit(ctx: Optional[dict], ev: dict) -> None:
    if ctx and ctx.get("queue") is not None:
        ctx["queue"].put_nowait(ev)


def emit_note(ctx: Optional[dict], text: str) -> None:
    if text:
        emit(ctx, {"type": "think_note", "text": text})
