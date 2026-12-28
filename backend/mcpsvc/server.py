import sys
import os
from pathlib import Path
from typing import Any, List, Optional

# 确保 backend 包可被导入（无论以模块方式 import 还是 `python -m` 直接运行）
# 注意：PROJECT_ROOT 必须是 cedar/（项目根）而不是 backend/，
# 否则会把 backend/ 加入 sys.path 并让 backend/mcp 被误当作顶层 mcp 包，
# 从而遮蔽第三方 mcp 库，导致 `from mcp.server.mcpserver import MCPServer` 失败。
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp.server.mcpserver import MCPServer

from backend.tools.read import read_file
from backend.tools.write import write_file
from backend.tools.file_state import write_guard
from backend.tools.list import list_directory
from backend.tools.kb import search_knowledge
from backend.config import CUSTOM_TOOLS_ENABLED, workspace_scope, get_active_workspace, workspace_available
from backend.kb_job import start_rebuild
from backend.tools.search import grep_search
from backend.tools.info import file_info
from backend.tools.git import git_status, git_diff
from backend.tools.edit import replace_in_file
from backend.tools.move import move_file
from backend.tools.mkdir import create_directory
from backend.tools.delete import delete_file


class WorkspaceServer(MCPServer):
    """内置客户端从协议元数据绑定任务目录，模型无法通过工具参数选择根目录。"""

    async def call_tool(self, name, arguments, context=None):
        if os.getenv("CEDAR_MANAGED_MCP") == "1":
            meta = context.request_context.meta or {}
            ws = Path(meta["cedar_workspace"])
            if not workspace_available(ws):
                raise ValueError("任务工作区不可用")
            token = approved_manifest.set(meta.get("cedar_manifest"))
            guard_token = write_guard.set(meta.get("cedar_write_guard"))
            try:
                with workspace_scope(ws, meta["cedar_account"]):
                    return await super().call_tool(name, arguments, context)
            finally:
                write_guard.reset(guard_token)
                approved_manifest.reset(token)
        with workspace_scope() as ws:
            if not workspace_available(ws):
                raise ValueError("工作目录不可用，请重新选择")
            return await super().call_tool(name, arguments, context)


mcp = WorkspaceServer(name="cedar")


def _safe(fn, *args, **kwargs) -> Any:
    """工具执行异常转成 `Error: 具体原因` 文本返回，让模型能看到原因并自我修正参数。"""
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool(
    name="read_file",
    description="读取工作区内指定文件的内容。参数：path 为相对工作区的路径，offset 为起始行(1-based)，limit 为读取行数(0 表示全部)。",
)
def tool_read_file(path: str, offset: int = 1, limit: int = 0) -> Any:
    """读取工作区内文件的内容，返回文本。"""
    return _safe(read_file, path, offset, limit)


@mcp.tool(
    name="write_file",
    description="向工作区内写入文件。path 为相对路径（父目录不存在时会自动创建，无需先 mkdir）；content 为要写入的内容；append 为 True 时追加、为 False 时覆盖。注意：这是一个会修改文件的写操作。",
)
def tool_write_file(path: str, content: str, append: bool = False) -> Any:
    """向工作区写入文件，返回写入结果信息。"""
    return _safe(write_file, path, content, append)


@mcp.tool(
    name="create_directory",
    description="在工作区内新建子目录或文件夹（支持多级递归创建，已存在则直接成功）。path 为相对目录路径，例如 'tree'。注意：这是修改工作区目录结构的变更操作；另外 write_file 和 move_file 也会自动创建目标父目录。",
)
def tool_create_directory(path: str) -> Any:
    return _safe(create_directory, path)


@mcp.tool(
    name="list_directory",
    description="递归列出工作区内（或某个子目录下）的所有文件。path 留空表示列出整个工作区。",
)
def tool_list_directory(path: str = "") -> Any:
    """列出工作区文件，返回相对路径列表。"""
    return _safe(list_directory, path)


@mcp.tool(
    name="search_knowledge",
    description=(
        "检索工作区内文档 / 代码的内容（混合检索：向量语义 + 关键词 BM25，RRF 融合重排序）。"
        "当用户询问某文档讲了什么、某函数在哪里定义、某段逻辑如何实现，或按『字面关键词』"
        "查找内容时调用；返回最相关的若干文本片段、文件路径，并标注命中方式（语义 / 关键词 / 两者）。"
    ),
)
def tool_search_knowledge(query: str, top_k: int = 5) -> str:
    """混合检索工作区内容，返回 top_k 个相关片段。"""
    return search_knowledge(query, top_k)


@mcp.tool(
    name="rebuild_knowledge",
    description="重新索引工作区的全部文本 / Markdown 文件（用户大量增改文件后调用以刷新知识库）。",
)
def tool_rebuild_knowledge() -> str:
    """独立 stdio 客户端在本进程调度，Cedar 对话由后端直接调度。"""
    try:
        _, started = start_rebuild(get_active_workspace())
        return "已启动后台索引重建" if started else "已有重建任务正在进行"
    except Exception as exc:
        return f"Error: 重建知识库失败: {exc}"


@mcp.tool(
    name="grep_search",
    description=(
        "在工作区内按正则或字面关键词搜索文件内容（返回相对路径与行号）。"
        "参数：pattern 为搜索词或正则；path 限定搜索的子目录或文件（留空为整个工作区）；"
        "include 过滤文件名如 '*.py' 或 '*.java,*.xml'；ignore_case 是否忽略大小写；"
        "context_lines 命中行前后各带几行上下文（默认 1）；max_results 最大命中条数（默认 60）。"
        "查找精确函数名、配置项、报错关键字时优先用它，无需依赖知识库索引时效。"
    ),
)
def tool_grep_search(
    pattern: str,
    path: str = "",
    include: str = "",
    ignore_case: bool = False,
    context_lines: int = 1,
    max_results: int = 60,
) -> Any:
    return _safe(grep_search, pattern, path, include, ignore_case, context_lines, max_results)


@mcp.tool(
    name="file_info",
    description=(
        "查看工作区内文件或目录的元信息：是否存在、类型、字节大小、修改时间、权限、"
        "文本行数（文件）或直属子文件/子目录数量（目录）。写文件前判断是否已存在、"
        "或查看大文件大小行数时使用。path 为相对工作区的路径。"
    ),
)
def tool_file_info(path: str) -> Any:
    return _safe(file_info, path)


@mcp.tool(
    name="git_status",
    description="查看工作区 Git 分支、未暂存/已暂存/未跟踪文件状态（只读 git status --short --branch）。path 可指定工作区内某个子目录。",
)
def tool_git_status(path: str = "") -> Any:
    return _safe(git_status, path)


@mcp.tool(
    name="git_diff",
    description=(
        "查看工作区 Git 未提交差异内容（只读 git diff）。"
        "staged=True 时查看已 git add 暂存的差异；file 指定相对工作区的单个文件路径时只看该文件的 diff。"
        "适合修改代码后自检改动范围。"
    ),
)
def tool_git_diff(path: str = "", staged: bool = False, file: str = "") -> Any:
    return _safe(git_diff, path, staged, file)


@mcp.tool(
    name="replace_in_file",
    description=(
        "对已有文件做精确局部文本替换（比 write_file 整文件覆盖更精准，改几行代码优先用它）。"
        "参数：path 相对路径；old_text 必须精确匹配的原文（含缩进换行）；new_text 替换后的文本；"
        "replace_all=True 时替换全部出现位置，否则要求 old_text 在文件中唯一，否则报错。"
        "注意：这是修改文件操作，需经用户人工审批后才执行。"
    ),
)
def tool_replace_in_file(path: str, old_text: str, new_text: str, replace_all: bool = False) -> Any:
    return _safe(replace_in_file, path, old_text, new_text, replace_all)


@mcp.tool(
    name="move_file",
    description=(
        "在工作区内移动或重命名文件/目录。参数：src 源相对路径；dst 目标相对路径；"
        "overwrite 为 True 时允许覆盖同名文件（不支持覆盖已有目录，默认 False 遇同名报错）。"
        "目标父目录不存在时会自动创建，要把文件移到新子目录可直接 move_file(src, '新目录/文件名')。"
        "注意：需经用户人工审批后才执行。"
    ),
)
def tool_move_file(src: str, dst: str, overwrite: bool = False) -> Any:
    return _safe(move_file, src, dst, overwrite)


@mcp.tool(
    name="delete_file",
    description=(
        "删除工作区内单个指定文件（不支持删除目录或符号链接）。"
        "安全机制：执行前会先把原文件备份到本地回收目录（默认 ~/.cedar/trash），删错可恢复。"
        "注意：这是不可逆风险操作，必须经用户人工审批后才执行。path 为相对工作区的文件路径。"
    ),
)
def tool_delete_file(path: str) -> Any:
    return _safe(delete_file, path)


# ---------------------------------------------------------------------------
# 自造工具（动态工具工厂）：模型缺什么工具可以自己写 Python 函数生成新工具，
# 保存后当场注册进运行中的 MCP server，客户端热刷新 list_tools 后即可直接调用。
# ---------------------------------------------------------------------------
from backend.tools.custom_factory import (  # noqa: E402
    RESERVED_TOOL_NAMES, approved_manifest,
    build_typed_wrapper,
    create_tool as _create_tool_impl,
    execute_custom_tool as _execute_custom_tool,
    list_custom_manifests as _list_custom_manifests,
)


def _mount_custom_tool(manifest: dict) -> None:
    """把一份自定义工具 manifest 动态挂载为运行中 MCP server 的原生工具（支持同名热替换）。"""
    name = manifest["name"]
    if not CUSTOM_TOOLS_ENABLED or name in RESERVED_TOOL_NAMES:
        raise ValueError("禁止加载此自定义工具")
    invoke = (lambda kw, _n=name: _execute_custom_tool(_n, kw))
    wrapper_fn, _ = build_typed_wrapper(name, manifest.get("parameters") or {}, invoke)
    try:
        mcp.remove_tool(name)
    except Exception:
        pass
    mcp.add_tool(
        wrapper_fn,
        name=name,
        description=manifest.get("description") or f"自定义工具 {name}",
        structured_output=False,
    )


@mcp.tool(
    name="create_tool",
    description=(
        "【自造新工具】当现有工具不足以完成用户任务时，用 Python 代码创建一个新的 MCP 工具并立即注册生效。"
        "参数：name 为英文小写下划线工具名（如 batch_rename）；description 为工具功能说明；"
        "code 为 Python 代码，必须定义入口函数 def run(...)（与 parameters 的参数名一致），可使用全局辅助 "
        "safe_path(相对路径) 做工作区内路径越界保护、WORKSPACE 获取工作区 Path；"
        "parameters 为入参 JSON Schema，形如 {\"type\":\"object\",\"properties\":{\"pattern\":{\"type\":\"string\",\"description\":\"...\"}},\"required\":[\"pattern\"]}；"
        "overwrite 为 True 时覆盖同名自定义工具（用于修复报错逻辑）；timeout 为单次执行超时秒数（2~60，默认25）。"
        "创建成功后下一轮即可直接用新工具名发起原生工具调用；工具运行报错时会返回详细错误供你修改。"
        "禁止覆盖内置工具名。注意：这是创建可执行能力的变更操作，在 Cedar 对话中需单独人工审批。"
    ),
)
def tool_create_tool(
    name: str,
    description: str,
    code: str,
    parameters: Optional[dict] = None,
    overwrite: bool = False,
    timeout: float = 25.0,
) -> Any:
    manifest = _safe(_create_tool_impl, name, description, code, parameters, overwrite, timeout)
    if isinstance(manifest, str):  # _safe 捕获异常时返回 Error 文本
        return manifest
    try:
        _mount_custom_tool(manifest)
    except Exception as e:
        return f"Error: 工具 '{name}' 代码已保存但动态挂载失败: {e}（请检查参数名是否与函数签名冲突或包含 Python 关键字）"
    return {
        "status": "ok",
        "tool": manifest["name"],
        "entry": manifest.get("entry"),
        "parameters": manifest.get("parameters"),
        "message": (
            f"新工具 '{name}' 已创建并挂载到 MCP！下一轮可直接以工具名 '{name}' 发起原生调用，"
            "参数请按 parameters schema 传入。"
        ),
    }


# 启动时自动加载历史已创建的自定义工具，保证跨进程重启后依然可用
if not CUSTOM_TOOLS_ENABLED:
    mcp.remove_tool("create_tool")
for _m in _list_custom_manifests() if CUSTOM_TOOLS_ENABLED else ():
    try:
        _mount_custom_tool(_m)
    except Exception as _e:
        print(f"[custom-tools] 挂载 {_m.get('name')} 失败: {_e}", file=sys.stderr)


def run_server() -> None:
    """以 stdio 方式运行 MCP 服务端。

    由本项目的 agent 作为 MCP 客户端启动此子进程来调用工具，
    也可被任意支持 MCP 的客户端（如 Claude Desktop）以 stdio 配置直接接入。
    """
    mcp.run(transport="stdio")


if __name__ == "__main__":
    # 独立运行：对外暴露标准 MCP 服务（被外部 MCP 客户端以 stdio 配置直连）
    run_server()
