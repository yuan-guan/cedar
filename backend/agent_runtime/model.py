"""普通与流式模型调用，输出 LangGraph 的 assistant 消息。"""
import json
import uuid
from typing import Dict

from langchain_core.runnables import RunnableConfig

from backend.config import CUSTOM_TOOLS_ENABLED, LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, get_active_workspace
from .context import AgentState, ctx_from_config, emit, emit_note
from .mcp_client import MCP_CLIENT
from .responses import (
    ThinkSplitter, extract_text_tool_calls, merge_tool_calls, safe_stream_prefix, unwrap_reply_envelope,
)
from .tool_calls import parse_args

SYSTEM_PROMPT = (
    "You are a helpful file assistant running on the user's machine. "
    "All your file operations are confined to a single workspace directory. "
    f"The absolute path of your workspace is: {{workspace}}\n"
    "You can only read, write and list files within this workspace; you have no access to any "
    "other directory. "
    "When the user asks where you are, which directory you are in, or asks to list/show files, "
    "you MUST call the list_directory tool to return real results — never invent, guess, or "
    "state a path other than the workspace above. "
    "When asked to modify a file, always read it first if needed. "
    "For small targeted edits prefer replace_in_file over overwriting the whole file with write_file; "
    "never set replace_all=True unless the user clearly wants every occurrence replaced. "
    "Use grep_search for exact text/regex code search, file_info for file sizes/metadata, "
    "and git_status/git_diff for repository state. "
    "All mutating tools (write_file, replace_in_file, move_file, delete_file, create_directory) are "
    "restricted to the workspace and either pause for human approval or run automatically under "
    "auto-approval, according to permission settings. "
    "To create a subdirectory use create_directory; note that write_file and move_file BOTH create "
    "missing parent directories automatically, so moving a file into a new folder can be done directly "
    "with one move_file(src, 'new_dir/filename') call without mkdir. Never invent tool names. "
    "When the user asks about the *content* of documents or code in the workspace "
    "(e.g. 'what does this doc say', 'where is X defined', 'how does this feature work'), "
    "you should first call the search_knowledge tool to retrieve relevant snippets, then answer "
    "based on them. After the user adds or changes many files, you may call rebuild_knowledge "
    "first to refresh the index. Actual read/write/list operations still use the corresponding tools. "
    "Always answer in the same language as the user's latest message: if the user writes in Chinese, "
    "answer in Chinese. "
    "NEVER write tool calls as raw JSON or markdown code blocks inside your text answer; always invoke "
    "tools through native tool calls. To create a file (such as an SVG, script, or HTML page), call write_file "
    "directly instead of pasting the code into chat. "
    "Never claim a file was created, moved or modified before the corresponding tool call has executed and "
    "returned success; only confirm success in your final answer after the tool result confirms it. "
    "Before ending your turn, verify your own result: if the user asked to create/move/edit/delete and you "
    "only ran read-only tools (like list_directory or read_file), or you only described what you plan to do "
    "without calling the tools, the task is NOT done — call the real tools now. "
    "DISK TRUTH CHECK: After deleting, moving, or modifying files/directories — and whenever the user asks "
    "whether an operation succeeded or you are unsure about a result — you MUST call list_directory or "
    "file_info first to check the actual target path on disk before answering. Never reply 'I cannot confirm' "
    "or 'please check it yourself' without checking with those read-only tools first. "
    "PLAIN TEXT REPLIES ONLY: Always write your reply to the user as plain natural language in the user's "
    "language. NEVER wrap your reply in a JSON object envelope such as {{\"message\": ...}}, {{\"response\": ...}}, "
    "or {{\"error\": ...}} — JSON is only for tool calls, never for conversational answers. "
    "Respect denied operations. Never retry a rejected change. Answer concisely."
)
if CUSTOM_TOOLS_ENABLED:
    SYSTEM_PROMPT += (
        " When necessary create_tool can register a Python function def run(...) with a matching "
        "JSON schema. List specific relative file paths in permissions.read. Only copies of those files "
        "are available via safe_path(rel). No network or host writes. Creation and execution both require "
        "explicit human approval. Registration does not execute the tool."
    )


async def _call_llm(messages: list) -> dict:
    """调用 OpenAI 兼容 LLM，返回 assistant 消息（OpenAI 格式，tool_calls 保留原始结构）。"""
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=LLM_API_KEY, base_url=LLM_BASE_URL)
    resp = await client.chat.completions.create(
        model=LLM_MODEL,
        messages=messages,
        tools=MCP_CLIENT.tools_for_workspace(),
        tool_choice="auto",
    )
    msg = resp.choices[0].message
    out = {"role": "assistant", "content": msg.content}
    native = [tc.model_dump() for tc in msg.tool_calls] if msg.tool_calls else []
    # 即使模型发了原生 tool_calls，也同步解析正文里夹带的其它调用（如 list 原生 + create/move 文本）
    text_calls, rest = extract_text_tool_calls(msg.content or "")
    merged = merge_tool_calls(native, text_calls)
    if merged:
        out["tool_calls"] = merged
    if merged or rest != (msg.content or ""):
        out["content"] = rest or ("工具调用已提交，执行结果见工具轨迹。" if merged else "已完成处理。")
    if not merged:
        clean_c, _ = unwrap_reply_envelope(out.get("content") or "")
        if clean_c and clean_c != (out.get("content") or ""):
            out["content"] = clean_c
    return out


async def _call_llm_stream(llm_messages: list, ctx: dict) -> dict:
    """流式调用 OpenAI 兼容 LLM：实时推送思考与正文 token，缓冲并提取工具调用。"""
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=LLM_API_KEY, base_url=LLM_BASE_URL)
    stream = await client.chat.completions.create(
        model=LLM_MODEL,
        messages=llm_messages,
        tools=MCP_CLIENT.tools_for_workspace(),
        tool_choice="auto",
        stream=True,
    )
    splitter = ThinkSplitter()
    clean_full = ""
    emitted_safe = ""
    round_base = ctx.get("round_start_answer", "")
    tool_acc: Dict[int, dict] = {}

    def _push_clean(vis_text: str):
        nonlocal clean_full, emitted_safe
        clean_full += vis_text
        safe = safe_stream_prefix(clean_full)
        if safe.startswith(emitted_safe) and len(safe) > len(emitted_safe):
            delta = safe[len(emitted_safe):]
            emitted_safe = safe
            ctx["answer_text"] = round_base + safe
            emit(ctx, {"type": "answer_delta", "delta": delta})

    async for ch in stream:
        if not ch.choices:
            continue
        d = ch.choices[0].delta
        extra = getattr(d, "model_extra", None) or {}
        rc = (
            getattr(d, "reasoning_content", None)
            or extra.get("reasoning_content")
            or extra.get("reasoning")
        )
        if rc:
            emit(ctx, {"type": "think_delta", "delta": rc})
        if d.content:
            vis, thk = splitter.feed(d.content)
            if thk:
                emit(ctx, {"type": "think_delta", "delta": thk})
            if vis:
                _push_clean(vis)
        for tc in d.tool_calls or []:
            idx = getattr(tc, "index", None)
            idx = 0 if idx is None else idx
            cur = tool_acc.setdefault(
                idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
            )
            if getattr(tc, "id", None):
                cur["id"] = tc.id
            fn = getattr(tc, "function", None)
            if fn:
                if fn.name:
                    cur["function"]["name"] += fn.name
                if fn.arguments:
                    cur["function"]["arguments"] += fn.arguments

    vis_tail, thk_tail = splitter.flush()
    if thk_tail:
        emit(ctx, {"type": "think_delta", "delta": thk_tail})
    if vis_tail:
        _push_clean(vis_tail)

    out = {"role": "assistant", "content": clean_full or None}
    native_calls = [tool_acc[i] for i in sorted(tool_acc) if tool_acc[i]["function"]["name"]]
    for i, tc in enumerate(native_calls):
        if not tc["id"]:
            tc["id"] = f"call_{uuid.uuid4().hex[:10]}"
        args_str = tc["function"]["arguments"] or "{}"
        try:
            parsed = json.loads(args_str)
            tc["function"]["arguments"] = json.dumps(parsed, ensure_ascii=False)
        except json.JSONDecodeError:
            tc["function"]["arguments"] = "{}"
        out["content"] = clean_full or None

    has_tools = False
    turn_text = clean_full
    # 原生 tool_calls 与正文夹带 JSON 合并去重（解决 list 走原生、create/move 写在正文导致丢失的问题）
    text_calls, rest = extract_text_tool_calls(clean_full)
    merged = merge_tool_calls(native_calls, text_calls)
    if merged:
        out["tool_calls"] = merged
        has_tools = True
        turn_text = rest
    if not turn_text.strip() and clean_full.strip():
        turn_text = "已完成处理，具体结果见工具执行结果。"

    # 回合结束做一致性收敛：带工具的回合把前言归入思考流，纯文本回合确保气泡精确无杂质。
    if has_tools:
        if turn_text.strip():
            clean_t, _ = unwrap_reply_envelope(turn_text)
            emit_note(ctx, "模型思路：" + clean_t.strip()[:500])
        ctx["answer_text"] = round_base
        emit(ctx, {"type": "answer", "text": round_base})
    else:
        turn_text, _ = unwrap_reply_envelope(turn_text)
        sep = "\n\n" if round_base and turn_text else ""
        ctx["answer_text"] = round_base + sep + turn_text
        out["content"] = ctx["answer_text"] or None
        emit(ctx, {"type": "answer", "text": ctx["answer_text"]})
    return out


async def call_model(state: AgentState, config: RunnableConfig):
    """节点：构造 system + 历史，调用 LLM（有流式上下文时逐 token 推送）。"""
    workspace = get_active_workspace()
    system_prompt = SYSTEM_PROMPT.format(workspace=workspace)
    history = list(state.get("messages") or [])
    llm_messages = [{"role": "system", "content": system_prompt}] + history
    ctx = ctx_from_config(config)
    round_no = state.get("iterations", 0) + 1
    if ctx is not None:
        ctx["round_start_answer"] = ctx.get("answer_text", "")
    emit(ctx, {"type": "status", "label": f"第 {round_no} 轮模型推理中"})

    if ctx and ctx.get("queue") is not None:
        assistant = await _call_llm_stream(llm_messages, ctx)
    else:
        assistant = await _call_llm(llm_messages)

    tcs = assistant.get("tool_calls") or []
    if tcs:
        briefs = []
        for tc in tcs:
            args = parse_args(tc)
            s = json.dumps(args, ensure_ascii=False)
            if s != "{}":
                if len(s) > 70:
                    s = s[:67] + "..."
                briefs.append(f"{tc['function']['name']}({s})")
            else:
                briefs.append(tc["function"]["name"])
        emit_note(ctx, "规划调用工具：" + "、".join(briefs))

    return {
        "messages": [assistant],
        "iterations": state.get("iterations", 0) + 1,
    }
