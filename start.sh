#!/bin/bash
# Cedar · 本地文件 Agent 启动脚本（带工作区验证）

cd "$(dirname "$0")"

# 使用项目自带的 .venv 虚拟环境
VENV_DIR=".venv"
if [ ! -d "$VENV_DIR" ]; then
    echo "✗ 错误: 未找到 $VENV_DIR，请先创建虚拟环境："
    echo "    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
    exit 1
fi
PYTHON="$VENV_DIR/bin/python"

echo "=========================================="
echo "  Cedar · 启动检查"
echo "=========================================="
echo ""

echo "✓ Python: $("$PYTHON" --version)"
echo "  工作目录按账号保存，登录后可在工作台切换。"

# 分发包名与导入名并不总是相同（例如 python-dotenv 导入为 dotenv）。
# 通过项目依赖清单补齐缺失模块，避免每次离线启动都触发 pip。
if ! "$PYTHON" -c 'import fastapi, uvicorn, pydantic, openai, dotenv, numpy, aiosqlite, langchain_core, httpx
from mcp.server.mcpserver import MCPServer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import StateGraph' 2>/dev/null; then
    echo "检查并安装项目依赖..."
    "$PYTHON" -m pip install -r requirements.txt || exit 1
fi

echo ""
echo "=========================================="
echo "  启动服务中..."
echo "=========================================="
echo ""

# 注意：已移除「启动时清空工作区」逻辑。
# 工作目录现在由前端「设置工作目录」选择（可能是你的真实目录），
# 启动时不应对任何目录做删除操作，避免误删用户文件。

exec "$PYTHON" backend/main.py
