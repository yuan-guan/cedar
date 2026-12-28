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
PIP="$VENV_DIR/bin/pip"

echo "=========================================="
echo "  Cedar · 启动检查"
echo "=========================================="
echo ""

# 显示工作区信息（实际工作目录由前端「设置工作目录」选择，或回退到 config 默认）
WORKSPACE=$(grep "^AGENT_WORKSPACE=" .env 2>/dev/null | cut -d= -f2)
if [ -z "$WORKSPACE" ]; then
    WORKSPACE="（未固定；将由前端选择或回退到 config 默认 workspace/）"
fi
echo "✓ 工作区: $WORKSPACE"
echo "  提示: 启动后请在前端「工作目录 · 切换目录」选择工作目录"

# 检查 Python 环境
echo "✓ Python: $($PYTHON --version)"

# 检查依赖（含 MCP 模式所需的 openai / python-dotenv / mcp）
echo ""
echo "检查依赖..."
MISSING=""
for pkg in fastapi uvicorn pydantic openai python-dotenv mcp; do
    if $PYTHON -c "import $pkg" 2>/dev/null; then
        echo "  ✓ $pkg"
    else
        echo "  ✗ $pkg (缺失)"
        MISSING="$MISSING $pkg"
    fi
done

if [ -n "$MISSING" ]; then
    echo ""
    echo "安装缺失的依赖..."
    $PIP install $MISSING -q
fi

echo ""
echo "=========================================="
echo "  启动服务中..."
echo "=========================================="
echo ""

# 注意：已移除「启动时清空工作区」逻辑。
# 工作目录现在由前端「设置工作目录」选择（可能是你的真实目录），
# 启动时不应对任何目录做删除操作，避免误删用户文件。

$PYTHON backend/main.py
