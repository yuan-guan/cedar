"""工具清单、参数与返回值的统一判定。"""
import json
import re

from backend import config
from backend.tools.custom_factory import custom_tool_names
from backend.tools.plugin_spec import BUILTIN_TOOL_NAMES
from .mcp_client import MCP_CLIENT

# 文件/目录内容发生实际改变的工具集合（用于 verify 判断用户文件变更任务是否真做了；create_tool 单独核算）
MUTATING_TOOLS = {"write_file", "replace_in_file", "move_file", "delete_file", "create_directory"}
APPROVAL_TOOLS = MUTATING_TOOLS | {"create_tool"}


def custom_names() -> set:
    return custom_tool_names() if config.CUSTOM_TOOLS_ENABLED else set()


def known_tool_names() -> set:
    names = {t["function"]["name"] for t in MCP_CLIENT.openai_tools if "function" in t}
    allowed = BUILTIN_TOOL_NAMES | ({"create_tool"} if config.CUSTOM_TOOLS_ENABLED else set())
    return ((names & allowed) if names else allowed) | custom_names()


def needs_approval_for(name: str) -> bool:
    """内置写操作、插件注册和插件调用均进入审批流程。"""
    return name in MUTATING_TOOLS or (
        config.CUSTOM_TOOLS_ENABLED and name not in BUILTIN_TOOL_NAMES and name in known_tool_names()
    )


def is_tool_error_result(result: str) -> bool:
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


def parse_args(tc: dict) -> dict:
    raw = tc.get("function", {}).get("arguments") or "{}"
    try:
        args = raw if isinstance(raw, dict) else json.loads(raw)
        return args if isinstance(args, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def tool_desc(args: dict) -> str:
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
