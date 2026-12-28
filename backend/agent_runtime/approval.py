"""审批卡、恢复校验和变更执行。"""
import json
import time
from typing import Optional

from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from backend import config
from backend.config import get_active_workspace
from backend.tools.custom_factory import load_manifest, manifest_version, prepare_tool
from backend.tools.read import read_file as _local_read_file
from .context import AgentState, TaskConflict, ctx_from_config, emit, emit_note
from .execution import run_one_tool
from .mcp_client import MCP_CLIENT
from .outcomes import MAX_WRITE_RETRIES, execute_change
from .planning import current_plan, record_tool, summarize
from .tool_calls import (
    APPROVAL_TOOLS, MUTATING_TOOLS, custom_names, needs_approval_for,
    parse_args, tool_desc,
)

_ACTION_VERB = {
    "write_file": "写入",
    "replace_in_file": "局部替换",
    "move_file": "移动/重命名",
    "delete_file": "删除",
    "create_directory": "新建目录",
    "create_tool": "创建新工具",
}


def validate_resume(pending, ws, approval_id, decisions, deny) -> dict:
    """校验断点并返回本次获准执行的自定义工具版本。"""
    if len(pending) != 1 or pending[0].value.get("workspace") != str(ws):
        raise TaskConflict("没有属于当前工作区的待审批操作")
    if approval_id is not None and approval_id != pending[0].id:
        raise TaskConflict("审批卡已失效，请查看最新任务")
    approved_versions = {}
    for item in pending[0].value["writes"]:
        if decisions is not None and not decisions.get(item["tool_call_id"]):
            continue
        if item["mode"] in ("tool", "custom") and not config.CUSTOM_TOOLS_ENABLED and not deny:
            raise TaskConflict("自定义工具未启用，请拒绝原操作")
        if item["mode"] == "tool" and not deny:
            try:
                _, fingerprint = prepare_tool(**item["proposal"])
            except (OSError, TypeError, ValueError, KeyError) as exc:
                raise TaskConflict("插件注册申请无效或已变化，请拒绝并重新发起") from exc
            if fingerprint != item.get("version"):
                raise TaskConflict("待安装插件或原版本已改变，请拒绝并重新发起")
            approved_versions[item["tool_call_id"]] = fingerprint
        if item["mode"] == "custom" and not deny:
            manifest = load_manifest(item["tool"]) or {}
            if not manifest or not item.get("code") or item.get("version") != manifest_version(manifest):
                raise TaskConflict("插件代码、版本或权限已改变，请拒绝并重新发起")
            approved_versions[item["tool_call_id"]] = item["version"]
    return approved_versions


def _approval_item(tc: dict) -> dict:
    """把一条变更类 tool_call 转成前端审批卡所需的数据结构（落盘内容以原 tool_call 参数为准）。"""
    name = tc["function"]["name"]
    args = parse_args(tc)
    item = {
        "tool_call_id": tc["id"],
        "tool": name,
        "path": args.get("path") or args.get("src") or "",
        "mode": "write",
        "content": "",
    }
    manifest = None
    if name not in APPROVAL_TOOLS:
        item["mode"] = "custom"
        manifest = load_manifest(name) or {}
        item["code"] = manifest.get("code", "")
        item["version"] = manifest_version(manifest)
        item["path"] = args.get("path") or args.get("src") or ""
        item["content"] = json.dumps(args, ensure_ascii=False, indent=2)
    elif name == "create_tool":
        item["mode"] = "tool"
        item["path"] = args.get("name") or ""
        item["content"] = args.get("code") or ""
        try:
            manifest, item["version"] = prepare_tool(**args)
            item["proposal"] = args
        except (TypeError, ValueError, OSError) as exc:
            item["invalid"] = str(exc)
    elif name == "create_directory":
        item["mode"] = "mkdir"
    elif name == "write_file":
        item["mode"] = "append" if args.get("append") else "write"
        item["content"] = args.get("content", "")
    elif name == "replace_in_file":
        item["mode"] = "replace"
        item["replace_all"] = bool(args.get("replace_all"))
        item["old_text"] = args.get("old_text", "")
        item["content"] = args.get("new_text", "")
    elif name == "move_file":
        item["mode"] = "move"
        item["dst"] = args.get("dst", "")
        item["overwrite"] = bool(args.get("overwrite", False))
    elif name == "delete_file":
        item["mode"] = "delete"
        try:
            item["content"] = _local_read_file(item["path"], 1, 30)[:800]
        except Exception:
            item["content"] = ""
    if manifest:
        item.update(plugin_version=manifest["version"], permissions=manifest["permissions"],
                    parameters=manifest["parameters"], entry=manifest["entry"], timeout=manifest["timeout"],
                    enabled=manifest["enabled"])
    return item


async def _exec_approved_one(tc: dict, ctx: Optional[dict], note_prefix: str, item: dict) -> dict:
    """执行单条已获放行（人工批准或自动批准）的变更工具并推送轨迹。"""
    name = tc["function"]["name"]
    args = parse_args(tc)
    verb = _ACTION_VERB.get(name, "执行自定义工具" if name in custom_names() else "变更")
    desc = tool_desc(args)
    emit(ctx, {"type": "tool_start", "id": tc["id"], "tool": name, "desc": desc})
    if name in MUTATING_TOOLS:
        result = await execute_change(tc, item, args)
    else:
        try:
            version = ctx["approved_versions"][tc["id"]]
            result = await MCP_CLIENT.call_tool(name, args, version=version)
        except Exception as e:
            result = f"Error executing {name}: {e}"
        record_tool(item, result)
        if item["status"] == "failed":
            item["evidence"] = result[:500]
    ok = item["status"] == "succeeded"
    label = {"succeeded": "成功", "failed": "失败", "pending_verification": "待核验"}[item["status"]]
    st = {"tool": name, "desc": desc, "state": "ok" if ok else "err", "time": time.strftime("%H:%M:%S"), "tcId": tc["id"]}
    if name == "create_tool" and ok:
        created_name = args.get("name") or ""
        emit_note(ctx, f"已保存当前账号和项目的插件 {created_name}。")
    if ctx is not None:
        ctx["steps"].append(st)
    emit(ctx, {"type": "tool_end", "id": tc["id"], "tool": name, "state": st["state"], "desc": desc})
    emit_note(ctx, f"{note_prefix}，{verb}{label} {desc}" + ("。" if ok else f"：{result[:110]}"))
    return {"role": "tool", "tool_call_id": tc["id"], "content": result}


async def approval_node(state: AgentState, config: RunnableConfig):
    """只有首次进入节点前持久化的策略能触发自动批准。恢复时先读取用户决定。"""
    ctx = ctx_from_config(config)
    calls = state["messages"][-1]["tool_calls"]
    plan = current_plan(state)
    batch = plan[-len(calls):]
    if len({tc["id"] for tc in calls}) != len(calls):
        raise ValueError("同批工具调用 ID 重复，已停止执行")

    # 仅恢复的首批使用已校验的原卡。不能因工具清单变化而把人工审批改成自动批准。
    pending = ctx.pop("pending_approval", None) if ctx else None
    decision = {"action": "approve"}
    if pending is not None:
        write_ids = {item["tool_call_id"] for item in pending["writes"]}
        auto = False
    else:
        writes = [tc for tc, item in zip(calls, batch, strict=True)
                  if item["status"] != "skipped" and needs_approval_for(tc["function"]["name"])]
        write_ids = {tc["id"] for tc in writes}
        auto = state.get("perm") == "auto" and all(
            tc["function"]["name"] in MUTATING_TOOLS for tc in writes
        )
        if writes and not auto:
            pending = {
                "type": "approval", "writes": [_approval_item(tc) for tc in writes],
                "workspace": str(get_active_workspace()),
            }
    if pending is not None:
        emit(ctx, {"type": "status", "label": f"等待变更审批（{len(write_ids)} 项）"})
        decision = interrupt(pending) or {}

    # LangGraph 恢复会重跑节点，所有有副作用的调用必须位于 interrupt 之后。
    results = []
    for tc, item in zip(calls, batch, strict=True):
        if item["status"] == "skipped":
            results.append({"role": "tool", "tool_call_id": tc["id"], "content": item["evidence"]})
            continue
        if tc["id"] not in write_ids:
            result = await run_one_tool(tc, ctx)
            record_tool(item, result["content"])
            results.append(result)
            continue
        allowed = decision.get("action") == "approve" or (
            decision.get("action") == "partial" and
            decision.get("decisions", {}).get(tc["id"]) is True
        )
        if allowed:
            item["decision"] = "auto" if auto else "approved"
            result = await _exec_approved_one(tc, ctx, "自动批准执行" if auto else "审批通过", item)
        else:
            item.update(decision="denied", status="denied", evidence="用户拒绝，未调用工具")
            result = {"role": "tool", "tool_call_id": tc["id"], "content": "Error: user denied this operation."}
        results.append(result)

    # 有未完成或拒绝的变更时直接结束，避免模型重放整个批次。
    stop = any(i["decision"] != "not_required" and i["status"] != "succeeded" for i in batch)
    if stop:
        results.append({"role": "assistant", "content": summarize(plan)})
    return {"messages": results, "plan": plan, "verify_retries": 0, "stop_batch": stop}


async def retry_node(state: AgentState, config: RunnableConfig):
    """只读取当前检查点中的原始参数。整批不回到模型，也不重放审批。"""
    ctx = ctx_from_config(config)
    plan = current_plan(state)
    for item in plan:
        if not item.get("retryable"):
            continue
        if (item["status"] != "failed" or item["decision"] not in ("approved", "auto")
                or item["tool"] not in ("write_file", "replace_in_file")
                or item["attempts"] > MAX_WRITE_RETRIES):
            raise TaskConflict("该操作不允许重试")
        await _exec_approved_one(item["_retry"]["call"], ctx, "重试已批准的变更", item)
    reply = summarize(plan)
    emit(ctx, {"type": "answer", "text": reply})
    return {"messages": [{"role": "assistant", "content": reply}], "plan": plan, "retrying": False}
