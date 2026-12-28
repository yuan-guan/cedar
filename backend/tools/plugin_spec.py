"""只解析声明和 Python AST。宿主不执行插件源码。"""
import ast
import hashlib
import json
import math
import re

BUILTIN_TOOL_NAMES = {
    "read_file", "write_file", "list_directory", "search_knowledge", "rebuild_knowledge",
    "grep_search", "file_info", "git_status", "git_diff",
    "replace_in_file", "move_file", "delete_file", "create_directory",
}
PLUGIN_DISPATCH = "cedar_run_plugin"
RESERVED_TOOL_NAMES = BUILTIN_TOOL_NAMES | {"create_tool", PLUGIN_DISPATCH}
_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
          "array": list, "object": dict}


def manifest_version(manifest: dict) -> str:
    serialized = json.dumps(manifest, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    return hashlib.sha256(serialized).hexdigest()


def check_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,47}", name):
        raise ValueError("工具名须为小写字母开头的 2 至 48 位小写字母、数字或下划线")
    if name in RESERVED_TOOL_NAMES:
        raise ValueError(f"不能覆盖内置工具 {name}")


def version_key(version):
    if not isinstance(version, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", version):
        raise ValueError("版本号须符合 主版本号.次版本号.修订号")
    return tuple(map(int, version.split(".")))


def permissions_for(value):
    if value is None:
        value = {}
    if not isinstance(value, dict) or value.keys() - {"read", "network"}:
        raise ValueError("权限只支持 read 文件列表和 network=false")
    if value.get("network", False) is not False:
        raise ValueError("当前隔离环境不允许插件联网")
    paths = value.get("read", [])
    if not isinstance(paths, list) or len(paths) > 32:
        raise ValueError("read 应列出最多 32 个文件")
    for path in paths:
        if (not isinstance(path, str) or len(path) > 1024 or "\\" in path
                or any(ord(c) < 32 for c in path) or any(p in ("", ".", "..") for p in path.split("/"))):
            raise ValueError("read 仅允许工作区内明确的相对文件路径")
    return {"read": sorted(set(paths)), "network": False}


def validate_tool_spec(name, code, parameters):
    check_name(name)
    if not isinstance(code, str) or not code.strip() or len(code.encode()) > 128 * 1024:
        raise ValueError("插件代码不能为空或超过 128 KiB")
    try:
        tree = ast.parse(code)
    except (SyntaxError, RecursionError) as exc:
        raise ValueError(f"无法解析插件代码 {exc}") from exc
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    names = [n.name for n in funcs]
    entry = "run" if "run" in names else (names[0] if len(names) == 1 else "main")
    if names.count(entry) != 1:
        raise ValueError("请定义唯一的 run 函数作为入口")
    args = next(n.args for n in funcs if n.name == entry)
    if args.posonlyargs or args.vararg or args.kwarg:
        raise ValueError("入口仅支持具名参数")
    if parameters is None:
        parameters = {}
    if not isinstance(parameters, dict):
        raise ValueError("parameters 必须是对象")
    props = parameters.get("properties", parameters)
    if not isinstance(props, dict) or parameters.get("type", "object") != "object":
        raise ValueError("parameters 必须描述一个对象")
    arguments = args.args + args.kwonlyargs
    if props.keys() - {a.arg for a in arguments}:
        raise ValueError("清单包含入口未声明的参数")
    required = [a.arg for a in args.args[:len(args.args) - len(args.defaults)]]
    required.extend(a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is None)
    schema = {}
    for arg in arguments:
        spec = props.get(arg.arg, {})
        if isinstance(spec, str):
            spec = {"type": spec}
        if not isinstance(spec, dict):
            raise ValueError("参数定义必须是对象或类型名称")
        ann = getattr(arg.annotation, "id", "")
        inferred = {"int": "integer", "float": "number", "bool": "boolean",
                    "list": "array", "dict": "object"}.get(ann, "string")
        kind = spec.get("type", inferred)
        if not isinstance(kind, str) or kind not in _TYPES:
            raise ValueError(f"不支持的参数类型 {kind}")
        schema[arg.arg] = {"type": kind}
        if isinstance(spec.get("description"), str):
            schema[arg.arg]["description"] = spec["description"]
    return {"type": "object", "properties": schema, "required": required, "additionalProperties": False}, entry


def validate_arguments(schema, arguments):
    props = schema["properties"]
    if (not isinstance(arguments, dict) or arguments.keys() - props.keys()
            or set(schema["required"]) - arguments.keys()):
        raise ValueError("调用参数与插件清单不匹配")
    for key, value in arguments.items():
        kind = props[key]["type"]
        if not isinstance(value, _TYPES[kind]) or (isinstance(value, bool) and kind != "boolean"):
            raise ValueError(f"参数 {key} 应为 {kind}")


def specification(name, description, code, parameters, timeout, version, permissions):
    schema, entry = validate_tool_spec(name, code, parameters)
    version_key(version)
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 2 <= timeout <= 60:
        raise ValueError("超时须在 2 至 60 秒之间")
    if not isinstance(description, str):
        raise ValueError("工具说明必须是字符串")
    return dict(name=name, description=description.strip()[:600] or f"自定义工具 {name}",
                code=code, entry=entry, parameters=schema, timeout=float(timeout),
                version=version, permissions=permissions_for(permissions))
