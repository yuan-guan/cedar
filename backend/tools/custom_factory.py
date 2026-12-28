"""Agent 自造工具（自定义动态 MCP 工具）的持久化、校验与子进程执行管理。

- 每个自定义工具保存为 backend/custom_tools/<name>.json，项目重启后自动重新挂载到 MCP；
- 自定义工具代码在独立子进程中执行（cwd = 当前工作区、超时强杀、stdout 隔离），避免模型写的
  死循环或崩溃拖死 MCP 服务主进程；
- 代码报错时返回 "Error: ..." 文本供模型阅读并自我修正（可通过 overwrite=True 重写工具）。
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from contextvars import ContextVar
from typing import Any, Dict, Optional

from backend.config import CUSTOM_TOOLS_ENABLED
from backend.storage import atomic_text

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
CUSTOM_TOOLS_DIR = PROJECT_ROOT / "backend" / "custom_tools"
RUNNER_SCRIPT = PROJECT_ROOT / "backend" / "mcpsvc" / "custom_runner.py"

BUILTIN_TOOL_NAMES = {
    "read_file", "write_file", "list_directory", "search_knowledge", "rebuild_knowledge",
    "grep_search", "file_info", "git_status", "git_diff",
    "replace_in_file", "move_file", "delete_file", "create_directory",
}
RESERVED_TOOL_NAMES = BUILTIN_TOOL_NAMES | {"create_tool"}

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")

# JSON Schema 类型 -> Python 注解字符串（用于在 MCP 内生成带类型注解的包装函数以通过参数校验）
_TYPE_MAP = {
    "string": "str",
    "integer": "int",
    "number": "float",
    "boolean": "bool",
    "array": "list",
    "object": "dict",
}


# 由内置 MCP 服务从请求元数据绑定，不能从模型提供的工具参数覆盖。
approved_manifest = ContextVar("approved_manifest", default=None)


def manifest_version(manifest: dict) -> str:
    serialized = json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(serialized).hexdigest()


def manifest_path(name: str) -> Path:
    return CUSTOM_TOOLS_DIR / f"{name}.json"


def load_manifest(name: str) -> dict | None:
    p = manifest_path(name)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def list_custom_manifests() -> list[dict]:
    if not CUSTOM_TOOLS_ENABLED or not CUSTOM_TOOLS_DIR.exists():
        return []
    out = []
    for p in sorted(CUSTOM_TOOLS_DIR.glob("*.json")):
        try:
            m = json.loads(p.read_text(encoding="utf-8"))
            if (isinstance(m, dict) and m.get("name") == p.stem and _NAME_RE.fullmatch(p.stem)
                    and p.stem not in RESERVED_TOOL_NAMES and m.get("code")):
                out.append(m)
        except Exception:
            continue
    return out


def custom_tool_names() -> set[str]:
    return {m["name"] for m in list_custom_manifests()}


def validate_tool_spec(name: str, code: str, parameters: dict | None) -> tuple[dict, str]:
    """校验元数据与代码 AST，返回规范化后的 (parameters_schema, entry_function_name)。"""
    if not _NAME_RE.fullmatch(name or ""):
        raise ValueError("工具名必须是小写字母开头的 snake_case（2~48位小写字母/数字/下划线），如 batch_rename")
    if name in RESERVED_TOOL_NAMES:
        raise ValueError(f"'{name}' 是内置工具名，不能覆盖；请换一个新的工具名，或在自定义工具里换名")

    if not isinstance(code, str) or not code.strip():
        raise ValueError("code 不能为空：请编写定义 Python 函数的完整代码")
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        raise ValueError(f"Python 代码语法错误（第 {e.lineno} 行）: {e.msg}")

    top_funcs = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
    if "run" in top_funcs:
        entry = "run"
    elif len(top_funcs) == 1:
        # 模型常把入口函数命名为具体动作（如 def batch_rename(...)），自动识别为入口
        entry = top_funcs[0]
    elif "main" in top_funcs:
        entry = "main"
    else:
        raise ValueError(
            "代码里未找到明确的入口函数：请定义 def run(...)，或只定义一个顶层 def 函数作为工具入口"
        )

    props = {}
    req = []
    if parameters is not None:
        if not isinstance(parameters, dict):
            raise ValueError("parameters 必须是 JSON Schema 对象，例如 {\"type\":\"object\",\"properties\":{...},\"required\":[...]}")
        if "properties" in parameters and isinstance(parameters["properties"], dict):
            props = parameters["properties"]
            req = list(parameters.get("required") or [])
        else:
            # 兼容模型直接传 {"arg1": "string", ...} 简写形式
            for k, v in parameters.items():
                props[k] = {"type": v} if isinstance(v, str) else (v if isinstance(v, dict) else {"type": "string"})
    # 以 Python 入口函数真实签名为准自动对齐 JSON Schema，避免模型写了 def run(path)
    # 却把 required 写成 [] 导致运行时 TypeError: missing required positional argument
    fn_def = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == entry)
    pos_args = list(getattr(fn_def.args, "posonlyargs", [])) + list(fn_def.args.args)
    pos_args = [a for a in pos_args if a.arg != "self"]
    n_def = len(fn_def.args.defaults)
    req_py = {a.arg for a in pos_args[:max(0, len(pos_args) - n_def)]}
    all_py = [a.arg for a in pos_args] + [a.arg for a in fn_def.args.kwonlyargs if a.arg != "self"]

    def _infer_type(arg_node: ast.arg) -> str:
        ann = arg_node.annotation
        if isinstance(ann, ast.Name):
            return {"int": "integer", "float": "number", "bool": "boolean", "list": "array", "dict": "object", "str": "string"}.get(ann.id, "string")
        return "string"

    for a in pos_args:
        if a.arg not in props or not isinstance(props[a.arg], dict):
            props[a.arg] = {"type": _infer_type(a)}
    for a in fn_def.args.kwonlyargs:
        if a.arg not in props or not isinstance(props[a.arg], dict):
            props[a.arg] = {"type": _infer_type(a)}
    # 可选参数若模型提供了 default 而函数签名也有默认，schema default 以函数签名为准不强塞 repr
    req = [p for p in all_py if p in req_py]
    # 剔除 Python 签名里根本不存在（或 *args/**kwargs 之外的死键）的 required，避免 wrapper 传不存在参数
    req = [p for p in req if p in props]
    schema = {"type": "object", "properties": props, "required": req}
    return schema, entry


def create_tool(
    name: str,
    description: str,
    code: str,
    parameters: dict | None = None,
    overwrite: bool = False,
    timeout: float = 25.0,
) -> dict:
    """创建或更新一个自定义工具（保存定义文件；运行挂载由 MCP server 包装层负责）。"""
    if not CUSTOM_TOOLS_ENABLED:
        raise PermissionError("自定义工具未启用")
    schema, entry = validate_tool_spec(name, code, parameters)
    mp = manifest_path(name)
    if mp.exists() and not overwrite:
        raise ValueError(f"自定义工具 '{name}' 已存在；如需修改升级请传 overwrite=True 重新提交完整代码")

    try:
        t_val = float(timeout)
    except (TypeError, ValueError):
        t_val = 25.0
    t_val = max(2.0, min(t_val, 60.0))

    CUSTOM_TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": name,
        "description": (description or f"自定义工具 {name}").strip()[:600],
        "parameters": schema,
        "code": code,
        "entry": entry,
        "timeout": t_val,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    atomic_text(mp, json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest


def delete_custom_tool_file(name: str) -> bool:
    mp = manifest_path(name)
    if mp.exists():
        mp.unlink()
        return True
    return False


def execute_custom_tool(name: str, arguments: dict) -> str:
    """在隔离子进程中执行自定义工具，返回结果文本或 'Error: ...' 供模型自我修正。"""
    if not CUSTOM_TOOLS_ENABLED or name not in custom_tool_names():
        return "Error: 自定义工具未启用或未注册"
    manifest = load_manifest(name)
    if not manifest:
        return f"Error: 自定义工具 '{name}' 不存在或定义文件已丢失。"

    from backend.config import get_active_workspace

    if os.getenv("CEDAR_MANAGED_MCP") == "1" and manifest_version(manifest) != approved_manifest.get():
        return "Error: 工具版本与审批时不一致，请重新审批"
    timeout = max(2.0, min(60.0, float(manifest.get("timeout", 25.0))))
    cwd = str(get_active_workspace().resolve())
    try:
        proc = subprocess.run(
            [sys.executable, "-I", str(RUNNER_SCRIPT)],
            input=json.dumps({"manifest": manifest, "arguments": arguments or {}}, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd,
            env={"PATH": os.defpath, "LANG": "en_US.UTF-8"},
        )
    except subprocess.TimeoutExpired:
        return f"Error: 自定义工具 '{name}' 执行超时（>{timeout:.0f}s），已强制终止子进程。请检查是否有死循环，并用 create_tool(overwrite=True) 修正代码。"
    except Exception as e:
        return f"Error: 启动自定义工具 '{name}' 子进程失败: {e}"

    lines = [ln for ln in (proc.stdout or "").strip().splitlines() if ln.strip()]
    payload = None
    for ln in reversed(lines):
        try:
            cand = json.loads(ln)
            if isinstance(cand, dict) and "ok" in cand:
                payload = cand
                break
        except json.JSONDecodeError:
            continue

    if payload is None:
        err_tail = (proc.stderr or proc.stdout or "(无输出)").strip()[-1200:]
        return f"Error: 自定义工具 '{name}' 异常退出（exit={proc.returncode}）：{err_tail}"

    if not payload.get("ok"):
        msg = payload.get("error", "未知异常")
        tb_last = (payload.get("traceback") or "").strip().splitlines()
        extra = f" | 位置: {tb_last[-1]}" if tb_last else ""
        out_logs = (payload.get("stdout") or "").strip()
        log_part = f"\n此前 print 输出：{out_logs[-800:]}" if out_logs else ""
        return f"Error: 自定义工具 '{name}' 运行报错：{msg}{extra}{log_part}。请分析原因并用 create_tool(overwrite=True) 修正后重试。"

    result = payload.get("result")
    res_text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
    out_logs = (payload.get("stdout") or "").strip()
    if out_logs:
        res_text = f"{res_text}\n[print 输出]\n{out_logs[-1500:]}"
    return res_text or "(工具执行成功，无返回值)"


def build_typed_wrapper(tool_name: str, parameters: dict, invoke_fn) -> tuple[Any, str]:
    """根据 parameters JSON Schema 动态生成带类型注解的 Python 包装函数，交给 FastMCP 注册。

    返回 (wrapper_fn, source_preview)。FastMCP 会据此生成精确的 inputSchema 并做 Pydantic 参数校验。
    """
    props = (parameters or {}).get("properties") or {}
    required = set((parameters or {}).get("required") or [])

    arg_lines = []
    call_kwargs = []
    for pname, pspec in props.items():
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", pname):
            continue
        pspec = pspec if isinstance(pspec, dict) else {}
        py_t = _TYPE_MAP.get(str(pspec.get("type") or ""), "Any")
        if pname in required:
            default_part = ""
            pass_line = f"    if {pname} is not None or True:\n        _kw[{json.dumps(pname)}] = {pname}\n"
        else:
            if "default" in pspec and pspec["default"] is not None:
                default_part = f" = {repr(pspec['default'])}"
            else:
                default_part = " = None"
            py_t = f"Optional[{py_t}]"
            pass_line = f"    if {pname} is not None:\n        _kw[{json.dumps(pname)}] = {pname}\n"
        arg_lines.append(f"{pname}: {py_t}{default_part}")
        call_kwargs.append(pass_line)

    args_sig = ("*, " + ", ".join(arg_lines)) if arg_lines else ""
    src = f"def _dyn_tool({args_sig}) -> Any:\n    _kw = {{}}\n" + "".join(call_kwargs) + "    return _invoke(_kw)\n"
    ns = {"Any": Any, "Optional": __import__("typing").Optional, "_invoke": invoke_fn}
    exec(compile(src, f"<custom_tool:{tool_name}>", "exec"), ns)
    return ns["_dyn_tool"], src
