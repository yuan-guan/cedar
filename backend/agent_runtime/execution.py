"""只读工具节点，也用于审批批次内的非变更调用。"""
import re
import time
import uuid
from typing import Optional

from langchain_core.runnables import RunnableConfig

from backend.tools.custom_factory import BUILTIN_TOOL_NAMES
from .context import AgentState, ctx_from_config, emit, emit_note
from .mcp_client import MCP_CLIENT
from .planning import current_plan, record_tool
from .tool_calls import (
    MUTATING_TOOLS, known_tool_names, needs_approval_for, is_tool_error_result, parse_args, tool_desc,
)


async def run_one_tool(tc: dict, ctx: Optional[dict]) -> dict:
    """执行单个非写工具并实时推送 tool_start/tool_end 与工具结果摘要。"""
    name = tc["function"]["name"]
    args = parse_args(tc)
    desc = tool_desc(args)
    tid = tc.get("id") or f"tc_{uuid.uuid4().hex[:8]}"
    t0 = time.monotonic()
    step = {
        "tool": name,
        "desc": desc,
        "state": "run",
        "time": time.strftime("%H:%M:%S"),
        "tcId": tid,
    }
    if ctx is not None:
        ctx["steps"].append(step)
    emit(ctx, {"type": "tool_start", "id": tid, "tool": name, "desc": desc})
    if name not in BUILTIN_TOOL_NAMES - MUTATING_TOOLS or name not in known_tool_names():
        known_list = "、".join(sorted(known_tool_names()))
        result = (
            f"Error: 工具 '{name}' 不存在，调用被拒绝执行。当前可用工具只有：{known_list}。"
            "请只使用当前已注册的工具，无法完成时说明限制。"
        )
        ok = False
    else:
        try:
            result = await MCP_CLIENT.call_tool(name, args)
        except Exception as e:
            result = f"Error calling {name}: {e}"
        ok = not is_tool_error_result(result)
    step["state"] = "ok" if ok else "err"
    dt = time.monotonic() - t0
    brief = re.sub(r"\s+", " ", result).strip()
    if len(brief) > 110:
        brief = brief[:107] + "..."
    emit(ctx, {"type": "tool_end", "id": tid, "tool": name, "state": step["state"], "desc": desc})
    emit_note(ctx, f"{name} {'执行完成' if ok else '执行失败'}（{dt:.1f}s）：{brief}")
    return {"role": "tool", "tool_call_id": tc["id"], "content": result}


async def call_tools(state: AgentState, config: RunnableConfig):
    """节点：执行「非变更」类只读工具（read / list / grep / file_info / git / search 等），实时上报轨迹。"""
    ctx = ctx_from_config(config)
    last = (state.get("messages") or [])[-1]
    tool_calls = last.get("tool_calls") or []
    results = []
    for tc in tool_calls:
        name = tc["function"]["name"]
        if needs_approval_for(name):
            results.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": "Error: mutating operations are handled via approval node.",
                }
            )
            continue
        results.append(await run_one_tool(tc, ctx))
    plan = current_plan(state)
    for item, result in zip(plan[-len(results):], results):
        record_tool(item, result["content"])
    return {"messages": results, "plan": plan, "verify_retries": 0}
