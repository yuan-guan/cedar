"""把每轮工具调用编入当前任务。检查点内的私有字段不发送到客户端。"""
import hashlib
import json

from .context import AgentState
from .tool_calls import MUTATING_TOOLS, is_tool_error_result, needs_approval_for, parse_args

_CONDITIONS = {
    "write_file": "目标文件内容与请求一致",
    "replace_in_file": "精确替换后的完整内容一致",
    "move_file": "源路径消失，目标与原对象一致",
    "delete_file": "原路径消失，备份内容与原文件一致",
    "create_directory": "目标目录存在",
    "create_tool": "工具注册成功",
}


def plan_batch(state: AgentState) -> dict:
    calls = state["messages"][-1].get("tool_calls") or []
    if len({tc["id"] for tc in calls}) != len(calls):
        raise ValueError("同批工具调用 ID 重复，已停止执行")
    items = list(state.get("plan") or [])
    seen = {i["_operation"] for i in items if i.get("_operation") and i["status"] == "succeeded"}
    auto = state.get("perm") == "auto" and all(
        not needs_approval_for(tc["function"]["name"]) or tc["function"]["name"] in MUTATING_TOOLS
        for tc in calls
    )
    for tc in calls:
        tool = tc["function"]["name"]
        args = parse_args(tc)
        target = args.get("path") or args.get("src") or args.get("name") or args.get("query") or ""
        condition = _CONDITIONS.get(tool, "工具返回有效结果")
        if tool == "move_file":
            target = f"{target} → {args.get('dst', '')}"
        if tool == "write_file" and args.get("append"):
            condition = "原内容保留，请求的内容仅追加一次"
        decision = "not_required"
        if needs_approval_for(tool):
            decision = "auto" if auto else "pending"
        item = {
            "id": len(items) + 1, "tool_call_id": tc["id"], "tool": tool,
            "target": str(target), "condition": condition, "decision": decision,
            "status": "awaiting_approval" if decision == "pending" else "planned",
            "attempts": 0, "evidence": "", "retryable": False,
        }
        # 同一轮用户任务中，模型可能换一个调用 ID 重新要求相同的变更。
        if tool in MUTATING_TOOLS:
            operation = json.dumps([tool, args], sort_keys=True, ensure_ascii=False)
            key = hashlib.sha256(operation.encode()).hexdigest()
            item["_operation"] = key
            if key in seen:
                item.update(status="skipped", decision="not_executed", evidence="与本轮已有操作重复，未再次执行")
            seen.add(key)
        items.append(item)
    return {"plan": items}


def current_plan(state: AgentState) -> list:
    # v0.3.0 的审批断点中只有原始调用，首次恢复时补建当前批次。
    items = state.get("plan") or plan_batch(state)["plan"]
    return [dict(item) for item in items]


def public_plan(state: AgentState) -> dict:
    messages = state.get("messages") or []
    goal = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
    return {
        "goal": goal,
        "items": [{k: v for k, v in item.items() if not k.startswith("_")}
                  for item in state.get("plan") or []],
    }


def record_tool(item: dict, result: str) -> None:
    """只读工具与插件以工具报告为依据，不把返回的文件原文写入计划。"""
    failed = is_tool_error_result(result)
    item.update(attempts=item["attempts"] + 1, status="failed" if failed else "succeeded",
                evidence="工具返回错误" if failed else "工具已返回结果")


def summarize(items: list) -> str:
    changes = [i for i in items if i["decision"] != "not_required"]
    failures = [i for i in changes if i["status"] == "failed"]
    pending = sum(i["status"] == "pending_verification" for i in changes)
    succeeded = sum(i["status"] == "succeeded" for i in changes)
    declined = sum(i["status"] == "denied" for i in changes)
    skipped = sum(i["status"] == "skipped" for i in changes)
    title = "任务未完全完成" if failures or pending else "本批变更已结束"
    summary = f"{title}。成功 {succeeded} 项，失败 {len(failures)} 项，待核验 {pending} 项，按你的决定跳过 {declined} 项。"
    if skipped:
        summary += f"另有 {skipped} 项重复操作未执行。"
    if failures:
        summary += "失败项包括 " + "、".join(f"{i['tool']} {i['target']}" for i in failures[:5]) + "。"
    return summary
