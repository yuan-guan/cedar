"""按账号、项目保存插件。对话审批和 MCP 执行都按同一份规范化清单校验。"""
import json
import os
import uuid
from contextvars import ContextVar

from backend import config
from backend.storage import atomic_text
from ._mutation import workspace_mutation
from .plugin_spec import (
    check_name, manifest_version, specification,
    validate_arguments, version_key,
)
from .plugin_sandbox import run_isolated

approved_manifest = ContextVar("approved_manifest", default=None)


def registry_dir():
    project = config.encode_project_dirname(config.get_active_workspace())
    return config.CEDAR_HOME / "plugins" / f"u{config.account_id()}" / project


def manifest_path(name):
    check_name(name)
    return registry_dir() / f"{name}.json"


def read_installed(name):
    path = manifest_path(name)
    if path.is_symlink():
        raise ValueError("插件清单不能是符号链接")
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("name") != name:
        raise ValueError("插件文件名与清单不一致")
    spec = specification(name, data.get("description"), data.get("code"), data.get("parameters"),
                         data.get("timeout"), data.get("version"), data.get("permissions"))
    if (not isinstance(data.get("enabled"), bool) or not isinstance(data.get("revision"), str)
            or data != dict(spec, enabled=data["enabled"], revision=data["revision"])):
        raise ValueError("无效的插件清单")
    return data


def load_manifest(name):
    if not config.CUSTOM_TOOLS_ENABLED:
        return None
    try:
        data = read_installed(name)
        return data if data and data["enabled"] else None
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        return None


def list_custom_manifests():
    if not config.CUSTOM_TOOLS_ENABLED:
        return []
    return [m for p in sorted(registry_dir().glob("*.json")) if (m := load_manifest(p.stem))]


def custom_tool_names():
    return {m["name"] for m in list_custom_manifests()}


def prepare_tool(name, description="", code="", parameters=None, overwrite=False, timeout=25.0,
                 version=None, permissions=None):
    if not isinstance(overwrite, bool):
        raise ValueError("overwrite 必须是布尔值")
    old = read_installed(name)
    if old and not overwrite:
        raise ValueError(f"插件 {name} 已存在，升级需设置 overwrite=true")
    if version is None and old:
        major, minor, patch = version_key(old["version"])
        version = f"{major}.{minor}.{patch + 1}"
    elif version is None:
        version = "1.0.0"
    if old and version_key(version) <= version_key(old["version"]):
        raise ValueError("升级版本必须高于当前版本")
    spec = specification(name, description, code, parameters, timeout, version, permissions)
    spec["enabled"] = old["enabled"] if old else True
    return spec, manifest_version({"previous": old, "proposal": spec})


def _save(data):
    data["revision"] = uuid.uuid4().hex
    path = manifest_path(data["name"])
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_text(path, json.dumps(data, ensure_ascii=False, indent=2))
    return data


@workspace_mutation
def create_tool(name, description, code, parameters=None, overwrite=False, timeout=25.0,
                version=None, permissions=None):
    if not config.CUSTOM_TOOLS_ENABLED:
        raise PermissionError("自定义工具未启用")
    data, fingerprint = prepare_tool(name, description, code, parameters, overwrite, timeout, version, permissions)
    if os.getenv("CEDAR_MANAGED_MCP") == "1" and approved_manifest.get() != fingerprint:
        raise ValueError("待安装插件或原版本与审批时不一致，请重新审批")
    return _save(data)


@workspace_mutation
def manage_plugin(action, name):
    data = read_installed(name)
    if action == "import-legacy":
        if data:
            raise ValueError("已有同名插件，不能覆盖")
        source = config.PROJECT_ROOT / "backend" / "custom_tools" / f"{name}.json"
        if source.is_symlink():
            raise ValueError("旧清单不能是符号链接")
        old = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(old, dict) or old.get("name") != name:
            raise ValueError("旧清单名称不符")
        data, _ = prepare_tool(name, old.get("description", ""), old.get("code"),
                               old.get("parameters"), timeout=old.get("timeout", 25))
        data["enabled"] = False
        return _save(data)
    if not data:
        raise ValueError("当前账号与项目没有此插件")
    if action == "remove":
        manifest_path(name).unlink()
        return None
    if action not in ("enable", "disable"):
        raise ValueError("未知操作")
    data["enabled"] = action == "enable"
    return _save(data)


def execute_custom_tool(name, arguments):
    data = load_manifest(name)
    if not data:
        return "Error: 当前项目未启用该插件或清单无效"
    if os.getenv("CEDAR_MANAGED_MCP") == "1" and manifest_version(data) != approved_manifest.get():
        return "Error: 插件与审批时不一致，请重新审批"
    try:
        validate_arguments(data["parameters"], arguments)
        return run_isolated(data, arguments)
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        return f"Error: 插件 {name} 执行失败，{exc}"
