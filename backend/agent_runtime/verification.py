"""按本轮工具结果核验模型结论，并限制自检重试次数。"""
import json
import os
import re

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END

from .context import AgentState, MAX_ITERATIONS, ctx_from_config, emit, emit_note
from .responses import strip_broken_json_tail, unwrap_reply_envelope
from .tool_calls import (
    APPROVAL_TOOLS, MUTATING_TOOLS, custom_names, is_tool_error_result, parse_args,
)

MAX_VERIFY_RETRIES = int(os.getenv("MAX_VERIFY_RETRIES", "2"))


# 用户在表达「变更类任务」意图的常见词（新建目录/移动/写入/修改/删除等），用于 verify 节点核对是否只跑了只读工具
_MUTATE_INTENT_RE = re.compile(
    r"(新建目录|新建子目录|建目录|建文件夹|创建.*(?:文件夹|目录|子目录)|新建.*文件夹|"
    r"移动|移到|搬到|写入|写进|保存到|另存为|修改文件|改成|替换.*内容|删除|删掉|移除|撤回|重命名|"
    r"写(?:个|一个|一份)[^。，\n]{0,24}(?:文件|脚本|网页|页面|代码文件)|画.*树|"
    r"生成.*(?:svg|文件|目录|脚本|html|网页|页面)|mk?dir)",
    re.I,
)
# 回复里暴露了「只说了要做，却还没实际调用工具」的特征（只认明确未来计划语气，不对普通代码示例误判）
_PENDING_PLAN_RE = re.compile(
    r"(现在我将|接下来我将|下一步我将|我将首先|下面我将|以下是.{0,15}工具调用|"
    r"下面给出.{0,10}调用|工具调用.{0,8}(?:JSON|json))",
    re.I,
)
_REAL_NAME_JSON_RE = re.compile(r'"name"\s*:\s*"[a-zA-Z_][a-zA-Z0-9_]+"\s*,\s*"arguments"\s*:')
# 模型诚实承认未完成/无法完成/被拒绝的表述（允许结束，不反复逼迫其重试）
_HONEST_LIMIT_RE = re.compile(
    r"(无法|未能|不能完成|工具不存在|不可用|不支持|未执行成功|没有执行|已被拒绝|被拒绝|已取消|失败原因|尚未完成|还未完成)"
)
_UNCERTAIN_CLAIM_RE = re.compile(
    r"(无法确认|无法判断|不确定|不能确定|没法确认|无法核实|请(?:你)?(?:手动)?(?:检查|查看|核实)|请.*确认.*是否)"
)
_STATUS_QUERY_RE = re.compile(
    r"(成功了吗|删了吗|删掉了吗|好了吗|完成了吗|生效了吗|是否.*(?:成功|删除|存在)|还在吗|还在不在)"
)


async def finalize_node(state: AgentState, config: RunnableConfig = None):
    """节点：轮次耗尽时的收尾。

    为最后一条 assistant 消息里悬空的 tool_calls 补回 tool 响应，并追加一条
    assistant 总结——保证历史符合 OpenAI 协议（tool_calls 之后必须跟 tool 消息），
    否则下一回合把这段历史发给 LLM 会直接报 400。
    """
    ctx = ctx_from_config(config)
    if ctx is not None:
        ctx["incomplete"] = True
    last = (state.get("messages") or [])[-1]
    results = [
        {
            "role": "tool",
            "tool_call_id": tc["id"],
            "content": "Error: 已达到最大工具调用轮次，该工具未被执行。",
        }
        for tc in last.get("tool_calls") or []
    ]
    results.append(
        {
            "role": "assistant",
            "content": (
                f"【任务未完全完成】已达到最大工具调用轮次（{MAX_ITERATIONS} 轮），上述任务可能未全部完成。"
                "请以工具调用轨迹和实际文件状态为准，或将剩余步骤拆小后分步下达。"
            ),
        }
    )
    plan = [dict(i) for i in state.get("plan") or []]
    for item in plan[-len(last["tool_calls"]):]:
        item.update(status="failed", evidence="已达到轮次上限，未执行", decision="not_executed")
    return {"messages": results, "plan": plan}


def _turn_audit(messages: list) -> dict:
    """审计自最后一条 user 消息以来本轮真正执行了哪些工具、成功与失败各多少。"""
    last_user_idx = -1
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "user":
            last_user_idx = i
            break
    tail = messages[last_user_idx + 1:] if last_user_idx >= 0 else messages
    tc_map = {}
    results = []
    for m in tail:
        for tc in m.get("tool_calls") or []:
            tc_map[tc.get("id")] = tc
        if m.get("role") == "tool":
            # 不同轮次的模型可能复用调用 ID，按实际执行顺序匹配。
            tc = tc_map.pop(m.get("tool_call_id"), {})
            results.append((tc, str(m.get("content") or "")))

    executed_names = []
    mutating_ok = 0
    tool_created_ok = 0
    mutating_err = 0
    read_only_ok = 0
    state_check_ok = 0
    create_tool_ok = 0
    target_missing_seen = False
    last_err_text = ""
    denied = False
    failed_changes = {}
    custom_tools = custom_names()
    for tc, content in results:
        name = tc.get("function", {}).get("name", "")
        executed_names.append(name)
        is_err = is_tool_error_result(content)
        if is_err:
            last_err_text = content[:220]
        if name in APPROVAL_TOOLS or name in custom_tools:
            # 只用相同操作的成功重试消除失败，避免同文件另一处改动掩盖错误。
            args = parse_args(tc)
            key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
            if is_err:
                target = args.get("path") or args.get("src") or args.get("name") or ""
                failed_changes[key] = f"{name} {target}".strip()[:180]
            else:
                failed_changes.pop(key, None)
        if name not in custom_tools and re.search(r"(does not exist|No such file|FileNotFoundError|目录不存在|文件不存在|不存在)", content, re.I):
            target_missing_seen = True
        if "user denied" in content:
            denied = True
        if name in ("list_directory", "file_info") and not is_err:
            state_check_ok += 1
        if name == "create_tool" and not is_err:
            tool_created_ok += 1
            create_tool_ok += 1
        # 插件只接触临时副本，不能充当宿主变更或路径不存在的证据。
        elif name in MUTATING_TOOLS:
            if is_err:
                mutating_err += 1
            else:
                mutating_ok += 1
        elif not is_err:
            read_only_ok += 1

    last_assistant = ""
    for m in reversed(tail):
        if m.get("role") == "assistant" and m.get("content"):
            last_assistant = m["content"]
            break
    clean_assistant, was_env = unwrap_reply_envelope(last_assistant)
    user_text = str(messages[last_user_idx].get("content") or "") if last_user_idx >= 0 else ""
    return {
        "executed_names": executed_names,
        "mutating_ok": mutating_ok,
        "tool_created_ok": tool_created_ok,
        "mutating_err": mutating_err,
        "failed_changes": list(failed_changes.values()),
        "read_only_ok": read_only_ok,
        "state_check_ok": state_check_ok,
        "create_tool_ok": create_tool_ok,
        "target_missing_seen": target_missing_seen,
        "last_err_text": last_err_text,
        "uncertain_reply": bool(_UNCERTAIN_CLAIM_RE.search(clean_assistant or "")),
        "was_envelope": was_env,
        "denied": denied,
        "assistant_text": clean_assistant,
        "user_text": user_text,
    }


def _verify_diagnose(aud: dict) -> tuple:
    """返回 (是否未达成, 原因说明)。核心：变更意图必须对应成功的变更工具结果；结果结论必须有磁盘核实支撑。"""
    text = (aud["assistant_text"] or "").strip()
    user_text = aud["user_text"] or ""
    has_pending_raw = bool(_PENDING_PLAN_RE.search(text) or _REAL_NAME_JSON_RE.search(text))
    status_query = bool(_STATUS_QUERY_RE.search(user_text))
    # 「删除成功了吗」属于状态确认而非再次执行删除；明确命令「再删一次/重新删」仍算变更意图
    again_mut = bool(re.search(r"(再删|重新删|继续删|帮我删|请删|去删|删掉它)", user_text))
    wants_mut = bool(_MUTATE_INTENT_RE.search(user_text)) and (not status_query or again_mut)
    wants_new_tool = bool(re.search(r"(创建|新建|写|做).{0,8}(?:工具|tool|插件)", user_text, re.I))
    effective_ok = aud.get("tool_created_ok", 0) if wants_new_tool and not re.search(r"(然后|并把|再|之后)", user_text) else aud["mutating_ok"]
    # 变更已成功执行且无残留工具 JSON 时，不因一句泛泛计划话反复退回重做
    has_pending_plan = has_pending_raw and (effective_ok == 0 or bool(_REAL_NAME_JSON_RE.search(text)))
    is_delete_intent = bool(re.search(r"(删除|删掉|移除)", user_text))
    # 删除目标已不存在（工具返回 FileNotFoundError/does not exist）且已用 list_directory 核实磁盘：删除目标实际已达成
    goal_already_met = is_delete_intent and bool(aud.get("target_missing_seen")) and aud.get("state_check_ok", 0) > 0
    missing_mut = wants_mut and effective_ok == 0 and not goal_already_met and not _HONEST_LIMIT_RE.search(text)

    del_move_related = bool(re.search(r"(删除|删掉|移除|移动|移到|撤回)", user_text))
    needs_state_ground = status_query or (del_move_related and (
        aud.get("uncertain_reply") or aud.get("mutating_err", 0) > 0 or effective_ok == 0 or aud.get("was_envelope")
    ))
    unverified_claim = (
        needs_state_ground
        and not aud.get("denied")
        and aud.get("state_check_ok", 0) == 0
    )
    bad_envelope = bool(aud.get("was_envelope"))

    if not (has_pending_plan or missing_mut or unverified_claim or bad_envelope):
        return False, ""

    reasons = []
    if missing_mut:
        reasons.append(
            f"用户要求执行文件/目录变更，但本轮成功执行的变更工具数为 0"
            f"（实际调用：{ '、'.join(aud['executed_names']) or '无' }；只读工具成功 {aud['read_only_ok']} 次、"
            f"变更失败 {aud['mutating_err']} 次，磁盘状态未发生所需改变）"
        )
    if unverified_claim:
        reasons.append(
            "用户对删除/移动结果存在疑问（或你在回复中表示无法确认、要求用户自行检查），但你本轮一次都没有调用 "
            "list_directory 或 file_info 核实磁盘真实状态。必须先调用 list_directory（查父目录或当前目录）或 "
            "file_info（查目标路径）确认目标现在到底存不存在，再根据真实返回明确告诉用户成功还是未删除。"
        )
    if bad_envelope:
        reasons.append(
            '你的回复被包成了 JSON 对象（如 {"message":...} / {"error":...}），用户看不懂也不该看到原始 JSON 信封；'
            "请直接用自然语言中文说明执行结果"
        )
    if has_pending_plan:
        reasons.append("你的回复仍在描述「接下来要创建/移动/调用工具」的计划或残留工具 JSON 说明，但对应工具并未在本轮发起并执行成功")
    return True, "；".join(reasons)


async def verify_node(state: AgentState, config: RunnableConfig):
    """完成度核对节点：模型准备直接结束前，核对用户目标是否被真实工具结果支撑。

    - 若只跑了 list/read 等只读操作却准备宣布变更完成，或正文还停留在「我将要调用…」，退回 call_model 补做；
    - 最多退回 MAX_VERIFY_RETRIES 次（且受 MAX_ITERATIONS 总轮次约束）；
    - 仍未达成时如实标记 incomplete，并明确告知用户未完全完成，绝不装成绿色全部完成。
    """
    ctx = ctx_from_config(config)
    messages = state.get("messages") or []
    retries = int(state.get("verify_retries", 0) or 0)
    aud = _turn_audit(messages)
    unmet, reason = _verify_diagnose(aud)
    iters = int(state.get("iterations", 0) or 0)

    failures = aud["failed_changes"]
    if failures and (aud["mutating_ok"] or not unmet):
        # 已成功的写入可能不可重复，不能让模型重新执行整批操作。
        details = "、".join(failures[:5]) + (" 等" if len(failures) > 5 else "")
        summary = f"任务未完全完成。有 {len(failures)} 项变更失败且未确认重试成功，包括 {details}。请查看工具轨迹。"
        if ctx is not None:
            ctx.update(incomplete=True, answer_text=summary)
        emit(ctx, {"type": "answer", "text": summary})
        return {
            "messages": [{"role": "assistant", "content": summary}],
            "verify_decision": END,
            "verify_retries": retries,
        }

    if not unmet:
        return {"verify_decision": END, "verify_retries": retries}

    ct_loop = aud.get("create_tool_ok", 0) >= 2 and aud.get("mutating_ok", 0) == 0
    # 硬熔断：同一轮已反复自造/覆盖工具至少 4 次仍无有效变更，直接停止重试，避免烧满轮次死循环
    hard_loop_stop = aud.get("create_tool_ok", 0) >= 4 and aud.get("mutating_ok", 0) == 0
    if hard_loop_stop:
        if ctx is not None:
            ctx["incomplete"] = True
        err_brief = (aud.get("last_err_text") or "自定义工具多次执行失败").replace("\n", " ")[:180]
        combined = (
            f"我已主动停止这次任务：本轮已经连续创建或修改自定义工具 {aud['create_tool_ok']} 次仍未成功，"
            f"为避免陷入死循环不再继续重试。\n\n最后一次报错信息：{err_brief}\n\n"
            "建议：当前要删除的目标很可能已经不存在，或者工具定义有误。你可以直接让我先用 list_directory 检查目标现状，或换个方式描述需求。"
        )
        if ctx is not None:
            ctx["answer_text"] = combined
        emit(ctx, {"type": "answer", "text": combined})
        emit_note(ctx, "已触发防死循环熔断：连续重复造工具未产生进展，主动终止本轮。")
        return {
            "messages": [{"role": "assistant", "content": combined}],
            "verify_decision": END,
            "verify_retries": retries,
        }

    if retries < MAX_VERIFY_RETRIES and iters < MAX_ITERATIONS:
        emit(ctx, {"type": "status", "label": f"完成度核对未通过，退回继续执行（第 {retries + 1} 次自检）…"})
        emit_note(ctx, f"完成度核对拦截：{reason}。未直接结束，退回模型补做实际操作。")
        feedback = (
            "[系统完成度核对未通过——这不是用户的新问题，而是流程对上一轮执行的质检反馈] "
            f"未通过原因：{reason}。用户原始要求是：{aud['user_text'][:300]}。"
            "请你立即调用可用的真实工具完成剩余变更，拿到工具成功返回后再向用户确认结果。"
            "可用指引：新建目录用 create_directory；把文件移到新子目录可直接调用一次 "
            "move_file(src='原文件.svg', dst='tree/原文件.svg')（move_file 会自动创建目标父目录）；"
            "写文件用 write_file 同样会自动创建父目录。若现有工具无法完成该任务，"
            "请如实说明限制，不得绕开审批。"
            "若要确认删除/移动是否成功，立即调用 list_directory（path 传 '.' 或父目录）或 file_info 查看目标路径是否还在，"
            "不要只凭之前的工具返回猜测。最终回复必须用自然语言中文直接说明结果，禁止用 {message/error/response} 之类的 JSON 包装。"
            "禁止只写计划或工具 JSON 文字而不发起调用，禁止假称已完成。"
        )
        if ct_loop or aud.get("create_tool_ok", 0) >= 1:
            feedback += (
                "\n【防死循环特别约束】你已经调用过 create_tool 造/改工具。严禁再用 create_tool(overwrite=True) "
                "反复重写同一个删除/处理工具（最多只允许再改一次参数名笔误）。若报错为 FileNotFoundError 或提示路径 "
                "does not exist，说明目标已经被删除或本来就不存在——请先调一次 list_directory 确认，确认目标不在后直接用"
                "自然语言告诉用户『该目录已不存在/已删除成功』并结束，不要再造任何新工具！"
            )
        return {
            "messages": [{"role": "system", "content": feedback}],
            "verify_retries": retries + 1,
            "verify_decision": "call_model",
        }

    # 重试预算耗尽仍未完成：如实标记并明示，绝不标成已完成
    if ctx is not None:
        ctx["incomplete"] = True
    warn = (
        f"\n\n【任务未完全完成 · 自检提示】系统核对发现：{reason}。"
        "因此不能认定上述操作已成功执行，请以实际文件状态与下方工具轨迹为准。"
    )
    base_text = strip_broken_json_tail(aud["assistant_text"] or "")
    combined = (base_text + warn) if base_text else ("【任务未完全完成】" + reason + "。已停止自动重试，请以实际文件状态为准。")
    if ctx is not None:
        ctx["answer_text"] = combined
    emit(ctx, {"type": "answer", "text": combined})
    emit_note(ctx, "完成度核对结果：未完全完成（已用尽自检退回次数，如实标记未完成而非假报成功）。")
    return {
        "messages": [{"role": "assistant", "content": combined}],
        "verify_decision": END,
        "verify_retries": retries,
    }


def route_after_verify(state: AgentState) -> str:
    return state.get("verify_decision") or END
