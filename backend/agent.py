import asyncio
import json
import os
import re
import sys
import time
import traceback
import uuid
from pathlib import Path
from typing import Annotated, Dict, List, Optional, TypedDict

import aiosqlite
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from backend.config import (
    LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, CUSTOM_TOOLS_ENABLED,
    get_active_workspace, account_id, workspace_scope, workspace_available,
)
from backend.kb_job import start_rebuild
from backend.tools.custom_factory import BUILTIN_TOOL_NAMES, custom_tool_names, load_manifest, manifest_version
from backend.tools.read import read_file as _local_read_file
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

# 项目根目录（cedar/）：用于以子进程方式启动 MCP 服务端时定位模块
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 最大工具调用轮次（护栏：防止模型陷入无限工具循环）。每次新的用户消息会重置计数。
MAX_ITERATIONS = int(os.getenv("MAX_ITERATIONS", "10"))

# 单次 MCP 工具调用的超时（秒）。防止子进程卡死（如同步重建大目录）时无限挂起图节点。
MCP_TOOL_TIMEOUT = float(os.getenv("MCP_TOOL_TIMEOUT", "120"))

# 需要人工审批后才允许执行的变更类工具（全部经 LangGraph interrupt 暂停落盘）
APPROVAL_TOOLS = {"write_file", "replace_in_file", "move_file", "delete_file", "create_directory", "create_tool"}
_ACTION_VERB = {
    "write_file": "写入",
    "replace_in_file": "局部替换",
    "move_file": "移动/重命名",
    "delete_file": "删除",
    "create_directory": "新建目录",
    "create_tool": "创建新工具",
}
# 文件/目录内容发生实际改变的工具集合（用于 verify 判断用户文件变更任务是否真做了；create_tool 单独核算）
MUTATING_TOOLS = {"write_file", "replace_in_file", "move_file", "delete_file", "create_directory"}
MAX_VERIFY_RETRIES = int(os.getenv("MAX_VERIFY_RETRIES", "2"))

# 当前正在执行的流式运行上下文：key 为 thread_id（不含不可序列化对象进 checkpoint config）。
# 节点通过 config["configurable"]["thread_id"] 取回队列与工具轨迹收集器。
_RUN_CTX: Dict[str, dict] = {}


def _new_ctx(queue=None) -> dict:
    return {
        "queue": queue, "steps": [], "answer_text": "", "round_start_answer": "",
        "incomplete": False,
    }


def _ctx_from_config(config) -> Optional[dict]:
    if not config or not isinstance(config, dict):
        return None
    tid = (config.get("configurable") or {}).get("thread_id")
    return _RUN_CTX.get(tid) if tid else None


def _emit(ctx: Optional[dict], ev: dict) -> None:
    if ctx and ctx.get("queue") is not None:
        ctx["queue"].put_nowait(ev)


def _emit_note(ctx: Optional[dict], text: str) -> None:
    if text:
        _emit(ctx, {"type": "think_note", "text": text})


def _tool_desc(args: dict) -> str:
    for k in ("path", "src", "query", "pattern"):
        v = args.get(k)
        if v is not None and str(v).strip():
            return str(v)[:90]
    # create_tool 等以工具名为标识的参数优先显示工具名，避免轨迹里堆整段 JSON 代码
    nm = args.get("name")
    if isinstance(nm, str) and re.fullmatch(r"[a-z][a-z0-9_]{1,47}", nm):
        return nm
    s = json.dumps(args, ensure_ascii=False)
    return "" if s == "{}" else s[:90]


class MCPToolClient:
    """MCP 客户端：以 stdio 子进程方式连接本项目的 MCP 服务端，负责「发现工具」与「调用工具」。

    Agent 不再硬编码工具实现，而是透过标准 MCP 协议向服务端索取工具清单、
    并把模型的 tool_call 转交服务端执行。这样工具的声明与实现只存在于服务端一处。

    连接由一个常驻后台任务（_run）持有：stdio_client / ClientSession 的 enter 与 exit
    都在同一个 Task 内完成，避免 anyio 的「cancel scope 跨 Task」问题。
    """

    def __init__(self):
        self.session: Optional[ClientSession] = None
        self.openai_tools: List[dict] = []
        self._ready: asyncio.Event = asyncio.Event()
        self._shutdown: asyncio.Event = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._connected = False
        self._last_error: Optional[Exception] = None

    async def connect(self, timeout: float = 15.0) -> None:
        """确保 MCP 连接已建立（首次调用时拉起常驻子进程任务）。"""
        if self._connected:
            return
        # 若上一次启动失败（任务已结束但未连接），则重置后重试
        if self._task is None or (self._task.done() and not self._connected):
            self._ready = asyncio.Event()
            self._shutdown = asyncio.Event()
            self._last_error = None
            self._task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            raise RuntimeError("无法连接 MCP 服务端（超时）")
        if not self._connected:
            raise RuntimeError(f"MCP 连接失败: {self._last_error}")

    async def _run(self) -> None:
        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "backend.mcpsvc.server"],
            env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT), "CEDAR_MANAGED_MCP": "1"},
        )
        try:
            # 整个连接生命周期都在 _run 这一个 Task 内，enter/exit 不会跨 Task
            async with stdio_client(server_params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    self.session = session
                    self.openai_tools = [_to_openai(t) for t in tools]
                    self._connected = True
                    self._ready.set()
                    # 常驻，直到 close() 触发 _shutdown
                    await self._shutdown.wait()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # 子进程启动/运行异常：解除等待并记下错误
            self._last_error = e
            self._ready.set()
        finally:
            self._connected = False

    async def call_tool(self, name: str, arguments: dict, *, version=None) -> str:
        if name == "rebuild_knowledge":
            _, started = await asyncio.to_thread(start_rebuild, get_active_workspace())
            return "已启动后台索引重建" if started else "已有重建任务正在进行"
        if not self.session:
            raise RuntimeError("MCP 客户端尚未连接")
        meta = {"cedar_workspace": str(get_active_workspace()), "cedar_account": account_id()}
        if version:
            meta["cedar_manifest"] = version
        try:
            result = await asyncio.wait_for(
                self.session.call_tool(name, arguments, meta=meta), timeout=MCP_TOOL_TIMEOUT
            )
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"MCP 工具 {name} 调用超时（>{MCP_TOOL_TIMEOUT:.0f}s），已中止"
            )
        parts = []
        for content in result.content:
            text = getattr(content, "text", None)
            if text is not None:
                parts.append(text)
        text = "\n".join(parts) if parts else "(工具无文本返回)"
        return f"Error: {text}" if result.is_error else text

    async def refresh_tools(self) -> None:
        """向 MCP server 重新拉取最新工具清单（自造新工具 create_tool 注册后热加载）。"""
        if not self.session:
            return
        try:
            res = await asyncio.wait_for(self.session.list_tools(), timeout=10.0)
            self.openai_tools = [_to_openai(t) for t in res.tools]
        except Exception as e:
            _emit_note(None, f"刷新工具清单失败: {e}")

    async def close(self) -> None:
        """触发常驻任务优雅退出（stdio_client/ClientSession 在 _run 任务内自然退出）。"""
        self._shutdown.set()
        if self._task:
            try:
                await self._task
            except Exception:
                pass
            self._task = None
        self._connected = False


def _to_openai(tool) -> dict:
    """把 MCP 的 Tool 定义转换成 OpenAI function calling 所需的 schema。

    兼容 mcp 1.x(camelCase: inputSchema) 与 2.x(snake_case: input_schema)。
    """
    schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None)
    if hasattr(schema, "model_dump"):  # pydantic 对象 -> dict
        schema = schema.model_dump()
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": getattr(tool, "description", "") or "",
            "parameters": schema or {"type": "object", "properties": {}},
        },
    }


# 全局单例：跨多次请求复用同一条 MCP 连接（stdio 子进程）
MCP_CLIENT = MCPToolClient()


# ============================ LangGraph 图编排 ============================
#
# 把原先「手写 for 循环 + 冻结会话」的 ReAct 编排，改写为 LangGraph 的 StateGraph：
#   - call_model  节点：调用 LLM（带 MCP 工具清单），产出 assistant 消息
#   - tools       节点：执行「非写」类工具（read/list/search/rebuild）
#   - approval    节点：遇到 write/replace/move/delete 变更类工具时，用 interrupt() 暂停向用户要审批；
#                       批准后再真正写入，拒绝则回写错误；同批次的其它工具一并执行
#   - route_tools：条件边，根据上一条 assistant 消息决定走向（END / tools / approval）
#
# 写操作的「human-in-the-loop」用 LangGraph 原生的 interrupt() 实现，
# 配合 SQLite checkpointer，使「请求 → 审批 → 续跑」能跨 HTTP 请求保存上下文。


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
    declined: bool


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
        "JSON schema. Use safe_path(rel) for workspace paths. Creation and execution both require "
        "explicit human approval. Registration does not execute the tool."
    )


_TEXT_TOOL_TAG_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)


def _custom_names() -> set:
    return custom_tool_names() if CUSTOM_TOOLS_ENABLED else set()


def _known_tool_names() -> set:
    names = {t["function"]["name"] for t in MCP_CLIENT.openai_tools if "function" in t}
    allowed = BUILTIN_TOOL_NAMES | ({"create_tool"} | _custom_names() if CUSTOM_TOOLS_ENABLED else set())
    return names & allowed if names else allowed


def _needs_approval_for(name: str) -> bool:
    """内置写工具与 create_tool，以及所有自定义工具（代码有文件系统能力，不能当只读直通）。"""
    return name in MUTATING_TOOLS or (
        CUSTOM_TOOLS_ENABLED and name not in BUILTIN_TOOL_NAMES and name in _known_tool_names()
    )


def _is_tool_error_result(result: str) -> bool:
    """统一工具失败判定：Error 前缀、traceback，或 JSON 返回体里带非空 error / ok:false / success:false。"""
    s = (result or "").lstrip()
    if not s:
        return False
    low = s.lower()
    if low.startswith("error") or low.startswith("traceback"):
        return True
    if s.startswith("{") or s.startswith("```"):
        cand = s
        m = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", s, re.I)
        if m:
            cand = m.group(1).strip()
        try:
            obj = json.loads(cand)
        except Exception:
            obj = None
        if isinstance(obj, dict):
            if isinstance(obj.get("error"), str) and obj["error"].strip():
                return True
            if obj.get("ok") is False or obj.get("success") is False:
                return True
    return False


def _unwrap_reply_envelope(text: str) -> tuple:
    """把模型误输出的整段回复信封 JSON（{"message":...}/{"response":...}/{"error":...}）还原成自然语言。

    返回 (clean_text, was_envelope)。工具调用 JSON 与普通非 JSON 文本原样返回。
    """
    raw = text or ""
    s = raw.strip()
    cand = s
    m_fence = re.fullmatch(r"```(?:json)?\s*([\s\S]*?)\s*```", s, re.I)
    if m_fence:
        cand = m_fence.group(1).strip()
    if not (cand.startswith("{") and cand.endswith("}")):
        return raw, False
    try:
        obj = json.loads(cand)
    except Exception:
        return raw, False
    if not isinstance(obj, dict):
        return raw, False
    if "name" in obj and ("arguments" in obj or "parameters" in obj):
        return raw, False
    for key in ("message", "response", "answer", "reply"):
        v = obj.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip(), True
    if isinstance(obj.get("error"), str) and obj["error"].strip():
        msg = obj["error"].strip()
        return (msg if msg.startswith(("操作", "任务")) else f"操作未能完成：{msg}"), True
    return raw, False


def _strip_broken_json_tail(text: str) -> str:
    """清理模型截断残留的半截 JSON 骨架（如 {\n"name）或闭合不全的未执行工具块，保证回复可读。"""
    s, _ = _unwrap_reply_envelope(text or "")
    s = re.sub(r"<tool_call>[\s\S]*$", "", s).rstrip()
    last_open = s.rfind("{")
    if last_open != -1 and s.count("{") > s.count("}"):
        tail = s[last_open:]
        # 尾部存在未闭合的花括号块：若是 JSON 残片或短骨架则截掉
        if len(tail) < 400 or re.search(r'"\w+"', tail):
            s = s[:last_open].rstrip()
    # 去掉末尾孤零零的半截键名行（如单独一行 "name）
    s = re.sub(r'\n\s*"\w{0,20}$', "", s).rstrip()
    return s


def _coerce_call(obj):
    """把 {'name':..,'arguments':..} 或 {'function':{...}} 归一成 (name, args_dict)。"""
    if not isinstance(obj, dict):
        return None
    fn = obj.get("function") if isinstance(obj.get("function"), dict) else obj
    name = fn.get("name") or obj.get("name")
    args = fn.get("arguments", obj.get("arguments", {}))
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except json.JSONDecodeError:
            return None
    if not isinstance(name, str) or not isinstance(args, dict):
        return None
    return name, args


def _find_balanced_json_end(text: str, start: int) -> int:
    """从 text[start]=='{' 起找匹配右花括号后的半开位置（忽略字符串内部括号与转义），失败返回 -1。"""
    depth = 0
    in_str = False
    escape = False
    limit = min(len(text), start + 400000)
    for i in range(start, limit):
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    return i + 1
    return -1


def _extract_text_tool_calls(content: str):
    """把文本形式的工具调用还原成 OpenAI tool_calls。

    支持三种模型常见写法：
      1. <tool_call>{...}</tool_call>
      2. 独立成段或包在 ```json 代码块里的 JSON
      3. 混在中文开场白/解释正文中间的裸 JSON（{"name": ..., "arguments": {...}}，支持一次多个）

    只接受当前 MCP 工具清单中的 name，或带 arguments 参数对象且名字像工具标识符的「尝试调用」
    （后者会被交给 call_tools 返回「工具不存在」错误反馈给模型自我修正，而不是静默丢弃）。
    普通业务 JSON（如 {"name": "Alice", "age": 20}）一律保留为正常文本。
    返回 (calls, 去掉工具调用片段后的干净正文)。
    """
    text = content or ""
    known = _known_tool_names()
    found = []

    def _accept_tool_obj(obj) -> bool:
        c = _coerce_call(obj) if isinstance(obj, dict) else None
        if not c:
            return False
        name, _ = c
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]{0,63}", name):
            return False
        if name in known:
            return True
        # 未知工具名：必须显式带 arguments/parameters 字段才视为工具调用尝试（排除 {"name": "Alice"}）
        fn_dict = obj.get("function") if isinstance(obj.get("function"), dict) else obj
        has_args_key = "arguments" in fn_dict or "arguments" in obj or "parameters" in fn_dict
        return has_args_key

    for m in _TEXT_TOOL_TAG_RE.finditer(text):
        try:
            obj = json.loads(m.group(1))
            if _accept_tool_obj(obj):
                found.append(obj)
        except json.JSONDecodeError:
            continue
    rest = _TEXT_TOOL_TAG_RE.sub("", text)

    spans = []
    i = 0
    n = len(rest)
    scanned = 0
    while i < n and scanned < 500:
        idx = rest.find("{", i)
        if idx == -1:
            break
        scanned += 1
        end = _find_balanced_json_end(rest, idx)
        if end == -1:
            break
        try:
            obj = json.loads(rest[idx:end])
        except json.JSONDecodeError:
            obj = None
            i = idx + 1
            continue
        if _accept_tool_obj(obj):
            s_pos, e_pos = idx, end
            fm = re.search(r"```(?:json)?\s*$", rest[:s_pos])
            if fm:
                s_pos = fm.start()
            cm = re.match(r"\s*```", rest[e_pos:])
            if cm:
                e_pos += cm.end()
            spans.append((s_pos, e_pos))
            found.append(obj)
            i = end
        else:
            i = end

    if spans:
        out = rest
        for s_pos, e_pos in sorted(spans, reverse=True):
            left, right = out[:s_pos], out[e_pos:]
            if left.strip() and right.strip():
                out = left.rstrip() + "\n\n" + right.lstrip()
            else:
                out = left.rstrip() + right.lstrip()
        rest = re.sub(r"\n{3,}", "\n\n", out).strip()

    # 清理模型偶发输出的空占位骨架（{"name": "", "arguments": {}}，不含有效工具名）
    rest = re.sub(
        r"```(?:json)?\s*\{\s*\"name\"\s*:\s*\"\"\s*,\s*\"arguments\"\s*:\s*\{\s*\}\s*\}\s*```",
        "", rest, flags=re.S,
    )
    rest = re.sub(r'\{\s*"name"\s*:\s*""\s*,\s*"arguments"\s*:\s*\{\s*\}\s*\}', "", rest).strip()

    calls = []
    for i, obj in enumerate(found):
        coerced = _coerce_call(obj)
        if not coerced:
            continue
        name, args = coerced
        if not isinstance(args, dict):
            args = {}
        calls.append(
            {
                "id": f"call_local_{i}_{uuid.uuid4().hex[:6]}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }
        )
    return calls, rest


def _merge_tool_calls(native: list, text_calls: list) -> list:
    """合并「模型原生 tool_calls」与「正文里夹带解析出的 tool_calls」，按 (name, args) 去重避免重复执行。"""
    merged = []
    seen = set()

    def _key(tc):
        fn = tc.get("function", {})
        try:
            norm = json.dumps(json.loads(fn.get("arguments") or "{}"), sort_keys=True, ensure_ascii=False)
        except Exception:
            norm = fn.get("arguments") or "{}"
        return (fn.get("name"), norm)

    for tc in list(native or []) + list(text_calls or []):
        k = _key(tc)
        if k in seen:
            continue
        seen.add(k)
        merged.append(tc)
    return merged


async def _call_llm(messages: list) -> dict:
    """调用 OpenAI 兼容 LLM，返回 assistant 消息（OpenAI 格式，tool_calls 保留原始结构）。"""
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=LLM_API_KEY, base_url=LLM_BASE_URL)
    resp = await client.chat.completions.create(
        model=LLM_MODEL,
        messages=messages,
        tools=MCP_CLIENT.openai_tools,
        tool_choice="auto",
    )
    msg = resp.choices[0].message
    out = {"role": "assistant", "content": msg.content}
    native = [tc.model_dump() for tc in msg.tool_calls] if msg.tool_calls else []
    # 即使模型发了原生 tool_calls，也同步解析正文里夹带的其它调用（如 list 原生 + create/move 文本）
    text_calls, rest = _extract_text_tool_calls(msg.content or "")
    merged = _merge_tool_calls(native, text_calls)
    if merged:
        out["tool_calls"] = merged
    if merged or rest != (msg.content or ""):
        out["content"] = rest or ("工具调用已提交，执行结果见工具轨迹。" if merged else "已完成处理。")
    if not merged:
        clean_c, _ = _unwrap_reply_envelope(out.get("content") or "")
        if clean_c and clean_c != (out.get("content") or ""):
            out["content"] = clean_c
    return out


class _ThinkSplitter:
    """把流式正文里的 <think>...</think> 拆成 (正文, 思考)，并保留跨 chunk 的半截标签。"""

    def __init__(self):
        self.in_think = False
        self.buf = ""

    @staticmethod
    def _cut_partial(s: str, tag: str) -> str:
        for k in range(min(len(tag) - 1, len(s)), 0, -1):
            if s.endswith(tag[:k]):
                return s[:-k]
        return s

    def feed(self, chunk: str):
        s = (self.buf or "") + (chunk or "")
        self.buf = ""
        vis, thk = [], []
        while s:
            tag = "</think>" if self.in_think else "<think>"
            idx = s.find(tag)
            if idx == -1:
                safe = self._cut_partial(s, tag)
                (thk if self.in_think else vis).append(safe)
                self.buf = s[len(safe):]
                break
            (thk if self.in_think else vis).append(s[:idx])
            s = s[idx + len(tag):]
            self.in_think = not self.in_think
        return "".join(vis), "".join(thk)

    def flush(self):
        s, self.buf = self.buf or "", ""
        return ("", s) if self.in_think else (s, "")


def _safe_stream_prefix(text: str) -> str:
    """实时正文中可安全立即展示的前缀。

    遇到 <tool_call 或疑似工具调用裸 JSON（{"name": ...} / {"function": ...}）时先截流缓存，
    不在气泡里闪烁原始工具 JSON；回合结束后由 _extract_text_tool_calls 精确判定：
    真是工具调用则进入工具执行并把前言归入思考流，普通非工具 JSON 则由最终 answer 事件完整还原正文。
    """
    s = text or ""
    cut = s.find("<tool_call")
    if cut != -1:
        s = s[:cut]
    else:
        for k in range(min(10, len(s)), 0, -1):
            if "<tool_call".startswith(s[-k:]):
                s = s[:-k]
                break
    known = _known_tool_names()
    for m in re.finditer(r'\{\s*"(name|function)"\s*:', s):
        # 若紧随其后的工具名完整可见且不在已知工具集中，则不是工具调用，无需截流
        name_m = re.match(r'\{\s*"name"\s*:\s*"([^"\\]+)"', s[m.start():])
        if name_m and name_m.group(1) not in known:
            continue
        # {"function": {"name": ...}} 包装形式：就近查找内部 name
        if m.group(1) == 'function':
            win = s[m.end():m.end() + 120]
            inner = re.search(r'"name"\s*:\s*"([^"\\]+)"', win)
            if inner and inner.group(1) not in known:
                continue
            cut_at = m.start()
            break
        # name 值尚未完整读到（字符串未闭合）时保守截流
        cut_at = m.start()
        break
    else:
        cut_at = -1

    # 整段回复疑似 JSON 信封（{"message":...} / {"error":...}）时先截流，回合末由 answer 还原自然语言
    for em in re.finditer(r'\{\s*"(message|response|error)"\s*:', s):
        head = s[:em.start()].strip().strip("`").strip()
        if not head:
            cut_at = em.start() if cut_at == -1 else min(cut_at, em.start())
            break

    if cut_at != -1:
        fm = re.search(r"```(?:json)?\s*$", s[:cut_at])
        if fm:
            cut_at = fm.start()
        s = s[:cut_at]
    return s


async def _call_llm_stream(llm_messages: list, ctx: dict) -> dict:
    """流式调用 OpenAI 兼容 LLM：实时推送思考与正文 token，缓冲并提取工具调用。"""
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=LLM_API_KEY, base_url=LLM_BASE_URL)
    stream = await client.chat.completions.create(
        model=LLM_MODEL,
        messages=llm_messages,
        tools=MCP_CLIENT.openai_tools,
        tool_choice="auto",
        stream=True,
    )
    splitter = _ThinkSplitter()
    clean_full = ""
    raw_reasoning = ""
    emitted_safe = ""
    round_base = ctx.get("round_start_answer", "")
    tool_acc: Dict[int, dict] = {}

    def _push_clean(vis_text: str):
        nonlocal clean_full, emitted_safe
        clean_full += vis_text
        safe = _safe_stream_prefix(clean_full)
        if safe.startswith(emitted_safe) and len(safe) > len(emitted_safe):
            delta = safe[len(emitted_safe):]
            emitted_safe = safe
            ctx["answer_text"] = round_base + safe
            _emit(ctx, {"type": "answer_delta", "delta": delta})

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
            raw_reasoning += rc
            _emit(ctx, {"type": "think_delta", "delta": rc})
        if d.content:
            vis, thk = splitter.feed(d.content)
            if thk:
                _emit(ctx, {"type": "think_delta", "delta": thk})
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
        _emit(ctx, {"type": "think_delta", "delta": thk_tail})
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
    text_calls, rest = _extract_text_tool_calls(clean_full)
    merged = _merge_tool_calls(native_calls, text_calls)
    if merged:
        out["tool_calls"] = merged
        has_tools = True
        turn_text = rest
    if not turn_text.strip() and clean_full.strip():
        turn_text = "已完成处理，具体结果见工具执行结果。"

    # 回合结束做一致性收敛：带工具的回合把前言归入思考流，纯文本回合确保气泡精确无杂质。
    if has_tools:
        if turn_text.strip():
            clean_t, _ = _unwrap_reply_envelope(turn_text)
            _emit_note(ctx, "模型思路：" + clean_t.strip()[:500])
        ctx["answer_text"] = round_base
        _emit(ctx, {"type": "answer", "text": round_base})
    else:
        turn_text, _ = _unwrap_reply_envelope(turn_text)
        sep = "\n\n" if round_base and turn_text else ""
        ctx["answer_text"] = round_base + sep + turn_text
        out["content"] = ctx["answer_text"] or None
        _emit(ctx, {"type": "answer", "text": ctx["answer_text"]})
    return out


async def call_model(state: AgentState, config: RunnableConfig):
    """节点：构造 system + 历史，调用 LLM（有流式上下文时逐 token 推送）。"""
    workspace = get_active_workspace()
    system_prompt = SYSTEM_PROMPT.format(workspace=workspace)
    history = list(state.get("messages") or [])
    llm_messages = [{"role": "system", "content": system_prompt}] + history
    ctx = _ctx_from_config(config)
    round_no = state.get("iterations", 0) + 1
    if ctx is not None:
        ctx["round_start_answer"] = ctx.get("answer_text", "")
    _emit(ctx, {"type": "status", "label": f"第 {round_no} 轮模型推理中"})

    if ctx and ctx.get("queue") is not None:
        assistant = await _call_llm_stream(llm_messages, ctx)
    else:
        assistant = await _call_llm(llm_messages)

    tcs = assistant.get("tool_calls") or []
    if tcs:
        briefs = []
        for tc in tcs:
            args = _parse_args(tc)
            s = json.dumps(args, ensure_ascii=False)
            if s != "{}":
                if len(s) > 70:
                    s = s[:67] + "..."
                briefs.append(f"{tc['function']['name']}({s})")
            else:
                briefs.append(tc["function"]["name"])
        _emit_note(ctx, "规划调用工具：" + "、".join(briefs))

    return {
        "messages": [assistant],
        "iterations": state.get("iterations", 0) + 1,
    }


async def _run_one_tool(tc: dict, ctx: Optional[dict]) -> dict:
    """执行单个非写工具并实时推送 tool_start/tool_end 与工具结果摘要。"""
    name = tc["function"]["name"]
    args = _parse_args(tc)
    desc = _tool_desc(args)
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
    _emit(ctx, {"type": "tool_start", "id": tid, "tool": name, "desc": desc})
    if name not in BUILTIN_TOOL_NAMES - MUTATING_TOOLS or name not in _known_tool_names():
        known_list = "、".join(sorted(_known_tool_names()))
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
        ok = not _is_tool_error_result(result)
    step["state"] = "ok" if ok else "err"
    dt = time.monotonic() - t0
    brief = re.sub(r"\s+", " ", result).strip()
    if len(brief) > 110:
        brief = brief[:107] + "..."
    _emit(ctx, {"type": "tool_end", "id": tid, "tool": name, "state": step["state"], "desc": desc})
    _emit_note(ctx, f"{name} {'执行完成' if ok else '执行失败'}（{dt:.1f}s）：{brief}")
    return {"role": "tool", "tool_call_id": tc["id"], "content": result}


def _parse_args(tc: dict) -> dict:
    raw = tc.get("function", {}).get("arguments") or "{}"
    try:
        args = raw if isinstance(raw, dict) else json.loads(raw)
        return args if isinstance(args, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


async def call_tools(state: AgentState, config: RunnableConfig):
    """节点：执行「非变更」类只读工具（read / list / grep / file_info / git / search 等），实时上报轨迹。"""
    ctx = _ctx_from_config(config)
    last = (state.get("messages") or [])[-1]
    tool_calls = last.get("tool_calls") or []
    results = []
    for tc in tool_calls:
        name = tc["function"]["name"]
        if _needs_approval_for(name):
            results.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": "Error: mutating operations are handled via approval node.",
                }
            )
            continue
        results.append(await _run_one_tool(tc, ctx))
    return {"messages": results, "verify_retries": 0}


def _approval_item(tc: dict) -> dict:
    """把一条变更类 tool_call 转成前端审批卡所需的数据结构（落盘内容以原 tool_call 参数为准）。"""
    name = tc["function"]["name"]
    args = _parse_args(tc)
    item = {
        "tool_call_id": tc["id"],
        "tool": name,
        "path": args.get("path") or args.get("src") or "",
        "mode": "write",
        "content": "",
    }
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
    return item


async def _exec_approved_one(tc: dict, ctx: Optional[dict], note_prefix: str) -> dict:
    """执行单条已获放行（人工批准或自动批准）的变更工具并推送轨迹。"""
    name = tc["function"]["name"]
    args = _parse_args(tc)
    verb = _ACTION_VERB.get(name, "执行自定义工具" if name in _custom_names() else "变更")
    desc = _tool_desc(args)
    _emit(ctx, {"type": "tool_start", "id": tc["id"], "tool": name, "desc": desc})
    try:
        if name in APPROVAL_TOOLS:
            result = await MCP_CLIENT.call_tool(name, args)
        else:
            version = ctx["approved_versions"][tc["id"]]
            result = await MCP_CLIENT.call_tool(name, args, version=version)
    except Exception as e:
        result = f"Error executing {name}: {e}"
    ok = not _is_tool_error_result(result)
    st = {"tool": name, "desc": desc, "state": "ok" if ok else "err", "time": time.strftime("%H:%M:%S"), "tcId": tc["id"]}
    if name == "create_tool" and ok:
        await MCP_CLIENT.refresh_tools()
        created_name = args.get("name") or ""
        _emit_note(ctx, f"新工具 '{created_name}' 已热挂载进工具集，当前可用工具共 {len(MCP_CLIENT.openai_tools)} 个，下一轮可直接调用。")
    if ctx is not None:
        ctx["steps"].append(st)
    _emit(ctx, {"type": "tool_end", "id": tc["id"], "tool": name, "state": st["state"], "desc": desc})
    _emit_note(ctx, f"{note_prefix}，{verb}{'成功' if ok else '失败'} {desc}" + ("。" if ok else f"：{result[:110]}"))
    return {"role": "tool", "tool_call_id": tc["id"], "content": result}


async def approval_node(state: AgentState, config: RunnableConfig):
    """只有首次进入节点前持久化的策略能触发自动批准。恢复时先读取用户决定。"""
    ctx = _ctx_from_config(config)
    calls = state["messages"][-1]["tool_calls"]
    writes = [tc for tc in calls if _needs_approval_for(tc["function"]["name"])]
    write_ids = {tc["id"] for tc in writes}
    if len({tc["id"] for tc in calls}) != len(calls):
        raise ValueError("同批工具调用 ID 重复，已停止执行")

    # 混合批次中只要有自定义代码，整批都进入人工审批。
    auto = state.get("perm") == "auto" and all(
        tc["function"]["name"] in MUTATING_TOOLS for tc in writes
    )
    decision = {"action": "approve"}
    if not auto:
        _emit(ctx, {"type": "status", "label": f"等待变更审批（{len(writes)} 项）"})
        decision = interrupt({
            "type": "approval", "writes": [_approval_item(tc) for tc in writes],
            "workspace": str(get_active_workspace()),
        }) or {}

    # LangGraph 恢复会重跑节点，所有有副作用的调用必须位于 interrupt 之后。
    results = []
    declined = succeeded = failed = 0
    for tc in calls:
        if tc["id"] not in write_ids:
            results.append(await _run_one_tool(tc, ctx))
            continue
        allowed = decision.get("action") == "approve" or (
            decision.get("action") == "partial" and
            decision.get("decisions", {}).get(tc["id"]) is True
        )
        if allowed:
            result = await _exec_approved_one(tc, ctx, "自动批准执行" if auto else "审批通过")
            if _is_tool_error_result(result["content"]):
                failed += 1
            else:
                succeeded += 1
        else:
            declined += 1
            result = {"role": "tool", "tool_call_id": tc["id"], "content": "Error: user denied this operation."}
        results.append(result)
    if declined:
        # 拒绝是本轮终止条件，不能让模型或完成度检查重新发起被拒绝的操作。
        summary = f"本批变更已结束。成功 {succeeded} 项，失败 {failed} 项，按你的决定跳过 {declined} 项。"
        results.append({"role": "assistant", "content": summary})
        if ctx is not None:
            ctx["incomplete"] = bool(failed)
    return {"messages": results, "verify_retries": 0, "declined": bool(declined)}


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
    ctx = _ctx_from_config(config)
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
    return {"messages": results}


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
    custom_names = _custom_names()
    for tc, content in results:
        name = tc.get("function", {}).get("name", "")
        executed_names.append(name)
        is_err = _is_tool_error_result(content)
        if is_err:
            last_err_text = content[:220]
        if name in APPROVAL_TOOLS or name in custom_names:
            # 只用相同操作的成功重试消除失败，避免同文件另一处改动掩盖错误。
            args = _parse_args(tc)
            key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
            if is_err:
                target = args.get("path") or args.get("src") or args.get("name") or ""
                failed_changes[key] = f"{name} {target}".strip()[:180]
            else:
                failed_changes.pop(key, None)
        if re.search(r"(does not exist|No such file|FileNotFoundError|目录不存在|文件不存在|不存在)", content, re.I):
            target_missing_seen = True
        if "user denied" in content:
            denied = True
        if name in ("list_directory", "file_info") and not is_err:
            state_check_ok += 1
        if name == "create_tool" and not is_err:
            tool_created_ok += 1
            create_tool_ok += 1
        elif name in MUTATING_TOOLS or name in custom_names:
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
    clean_assistant, was_env = _unwrap_reply_envelope(last_assistant)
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
    ctx = _ctx_from_config(config)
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
        _emit(ctx, {"type": "answer", "text": summary})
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
        _emit(ctx, {"type": "answer", "text": combined})
        _emit_note(ctx, "已触发防死循环熔断：连续重复造工具未产生进展，主动终止本轮。")
        return {
            "messages": [{"role": "assistant", "content": combined}],
            "verify_decision": END,
            "verify_retries": retries,
        }

    if retries < MAX_VERIFY_RETRIES and iters < MAX_ITERATIONS:
        _emit(ctx, {"type": "status", "label": f"完成度核对未通过，退回继续执行（第 {retries + 1} 次自检）…"})
        _emit_note(ctx, f"完成度核对拦截：{reason}。未直接结束，退回模型补做实际操作。")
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
    base_text = _strip_broken_json_tail(aud["assistant_text"] or "")
    combined = (base_text + warn) if base_text else ("【任务未完全完成】" + reason + "。已停止自动重试，请以实际文件状态为准。")
    if ctx is not None:
        ctx["answer_text"] = combined
    _emit(ctx, {"type": "answer", "text": combined})
    _emit_note(ctx, "完成度核对结果：未完全完成（已用尽自检退回次数，如实标记未完成而非假报成功）。")
    return {
        "messages": [{"role": "assistant", "content": combined}],
        "verify_decision": END,
        "verify_retries": retries,
    }


def route_after_verify(state: AgentState) -> str:
    return state.get("verify_decision") or END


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
    if any(_needs_approval_for(tc["function"]["name"]) for tc in last["tool_calls"]):
        return "approval"
    return "tools"


def _build_graph(checkpointer):
    builder = StateGraph(AgentState)
    builder.add_node("call_model", call_model)
    builder.add_node("tools", call_tools)
    builder.add_node("approval", approval_node)
    builder.add_node("verify", verify_node)
    builder.add_node("finalize", finalize_node)
    builder.add_edge(START, "call_model")
    builder.add_conditional_edges(
        "call_model",
        route_tools,
        {"tools": "tools", "approval": "approval", "verify": "verify", "finalize": "finalize"},
    )
    builder.add_edge("tools", "call_model")
    builder.add_conditional_edges("approval", lambda state: END if state.get("declined") else "call_model", ["call_model", END])
    builder.add_conditional_edges(
        "verify",
        route_after_verify,
        {"call_model": "call_model", END: END},
    )
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=checkpointer)


# checkpoint 落盘文件：进程重启后会话上下文与待审批状态仍可恢复（含 interrupt 断点）
from backend.config import CEDAR_HOME
CHECKPOINT_DB = CEDAR_HOME / "checkpoints.sqlite"

# 编译后的图：懒加载单例。AsyncSqliteSaver 需要在运行中的事件循环里创建，
# 因此不能在模块 import 时构建，改为首次请求时在 _get_graph() 里初始化。
GRAPH = None
_GRAPH_LOCK = asyncio.Lock()


async def _get_graph():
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


async def close_agent():
    global GRAPH
    await MCP_CLIENT.close()
    async with _GRAPH_LOCK:
        if GRAPH is not None:
            await GRAPH.checkpointer.conn.close()
            GRAPH = None


async def ensure_connected():
    if not LLM_API_KEY:
        raise RuntimeError(
            "LLM_API_KEY is not configured. "
            "Please copy .env.example to .env and fill in your API key."
        )
    await MCP_CLIENT.connect()


def _extract_reply(messages: list) -> str:
    for m in reversed(messages):
        if m.get("role") == "assistant" and m.get("content"):
            cleaned = _strip_broken_json_tail(m["content"])
            if cleaned:
                return cleaned
    return "已达到最大工具调用轮次，模型未能给出最终答复。"


class TaskConflict(ValueError):
    """会话、工作区或待审批批次已发生变化。"""


async def run_agent_graph(
    message: str = None,
    session_id: str = None,
    approve: bool = False,
    deny: bool = False,
    decisions: dict = None,
    perm: str = None,
    _ctx: dict = None,
    approval_id: str = None,
) -> dict:
    """运行 Agent（LangGraph 图编排 + MCP 工具）。

    返回 dict：
      - {"reply": "...", "steps": [...]}               正常结束
      - {"need_approval": True, "action": {...}, "steps": [...]}  需要用户确认写操作
    """
    with workspace_scope(get_active_workspace()):
        return await _run_bound_task(message, session_id, approve, deny, decisions, perm, _ctx, approval_id)


async def _run_bound_task(message, session_id, approve, deny, decisions, perm, _ctx, approval_id):
    await ensure_connected()
    graph = await _get_graph()
    thread_key = session_id or "default"
    perm_val = perm if perm in ("ask", "auto") else "ask"
    config = {"configurable": {"thread_id": thread_key}}
    if thread_key in _RUN_CTX:
        raise TaskConflict("该会话已有任务正在执行")
    if sum((bool(message), bool(approve), bool(deny), decisions is not None)) != 1:
        raise TaskConflict("请提交一项明确的消息或审批决定")
    ctx = _ctx if _ctx is not None else _new_ctx(None)
    resuming = bool(approve or deny or decisions is not None)
    _RUN_CTX[thread_key] = ctx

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
            if len(pending) != 1 or pending[0].value.get("workspace") != str(ws):
                raise TaskConflict("没有属于当前工作区的待审批操作")
            if approval_id is not None and approval_id != pending[0].id:
                raise TaskConflict("审批卡已失效，请查看最新任务")
            ctx["approved_versions"] = {}
            for item in pending[0].value["writes"]:
                if decisions is not None and not decisions.get(item["tool_call_id"]):
                    continue
                if item["mode"] in ("tool", "custom") and not CUSTOM_TOOLS_ENABLED and not deny:
                    raise TaskConflict("自定义工具未启用，请拒绝原操作")
                if item["mode"] == "custom" and not deny:
                    manifest = load_manifest(item["tool"]) or {}
                    if not item.get("code") or item.get("version") != manifest_version(manifest):
                        raise TaskConflict("工具代码已改变，请拒绝并重新发起")
                    ctx["approved_versions"][item["tool_call_id"]] = item["version"]
        elif pending:
            raise TaskConflict("请先处理待审批操作，或新建会话")
        if decisions is not None:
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
                "declined": False, "verify_retries": 0,
            }, config)
        else:
            raise ValueError("缺少 message 或 approve/deny/decisions 参数")

        snapshot = await graph.aget_state(config)
        steps_out = [dict(s) for s in ctx.get("steps", [])]
        if snapshot.next:
            interrupts = [i for task in snapshot.tasks for i in task.interrupts]
            if len(interrupts) != 1:
                raise TaskConflict("任务状态异常，请重新发起任务")
            payload = {**interrupts[0].value, "approval_id": interrupts[0].id}
            return {"need_approval": True, "action": payload, "steps": steps_out}

        messages = snapshot.values.get("messages", [])
        return {"reply": _extract_reply(messages), "steps": steps_out, "incomplete": bool(ctx.get("incomplete"))}
    finally:
        if _RUN_CTX.get(thread_key) is ctx:
            _RUN_CTX.pop(thread_key, None)


async def stream_agent_graph(
    message: str = None,
    session_id: str = None,
    approve: bool = False,
    deny: bool = False,
    decisions: dict = None,
    perm: str = None,
    approval_id: str = None,
):
    """流式包装器：在独立任务里驱动同一张 LangGraph 图，边跑边 yield SSE 事件 dict。

    yield None 表示心跳（调用方转成 SSE 注释行 : ping），避免长推理期间连接空闲。
    客户端断开 / 取消时会 cancel 底层图任务。
    """
    q = asyncio.Queue()
    ctx = _new_ctx(q)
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
        )
    )
    try:
        yield {"type": "status", "label": "正在连接本地模型与工具环境…"}
        while True:
            if task.done() and q.empty():
                break
            try:
                ev = await asyncio.wait_for(q.get(), timeout=1.0)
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
