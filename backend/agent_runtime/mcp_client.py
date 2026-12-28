"""复用本地 MCP 子进程，按请求绑定账号和工作区。"""
import asyncio
import os
import sys
from typing import List, Optional

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from backend.config import PROJECT_ROOT, account_id, get_active_workspace
from backend.kb_job import start_rebuild
from backend.tools.custom_factory import list_custom_manifests
from backend.tools.plugin_spec import PLUGIN_DISPATCH, RESERVED_TOOL_NAMES

# 单次 MCP 工具调用的超时（秒）。防止子进程卡死（如同步重建大目录）时无限挂起图节点。
MCP_TOOL_TIMEOUT = float(os.getenv("MCP_TOOL_TIMEOUT", "120"))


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
                    self.openai_tools = [_to_openai(t) for t in tools if t.name != PLUGIN_DISPATCH]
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

    async def call_tool(self, name: str, arguments: dict, *, version=None, guard=None) -> str:
        if name == "rebuild_knowledge":
            _, started = await asyncio.to_thread(start_rebuild, get_active_workspace())
            return "已启动后台索引重建" if started else "已有重建任务正在进行"
        if not self.session:
            raise RuntimeError("MCP 客户端尚未连接")
        meta = {"cedar_workspace": str(get_active_workspace()), "cedar_account": account_id()}
        if guard is not None:
            meta["cedar_write_guard"] = guard
        if version:
            meta["cedar_manifest"] = version
        if name not in RESERVED_TOOL_NAMES:
            arguments = {"plugin": name, "arguments": arguments}
            name = PLUGIN_DISPATCH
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

    def tools_for_workspace(self):
        """内置工具来自常驻 MCP，插件按当前请求的账号和项目读取。"""
        return self.openai_tools + [
            {"type": "function", "function": {"name": m["name"], "description": m["description"],
                                               "parameters": m["parameters"]}}
            for m in list_custom_manifests()
        ]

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
        self.session = None
        self.openai_tools = []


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
