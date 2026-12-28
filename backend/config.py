import hashlib
import json
import os
import re
import time
from contextvars import ContextVar
from contextlib import contextmanager
from pathlib import Path

from backend.storage import atomic_text

# 项目根目录：cedar/
PROJECT_ROOT = Path(__file__).resolve().parent.parent

try:
    from dotenv import load_dotenv
    # 显式指定 .env 路径，避免依赖「启动时的当前工作目录」
    # 否则从 cedar/ 之外启动时 load_dotenv() 找不到文件，LLM_API_KEY 会变成 None
    load_dotenv(PROJECT_ROOT / ".env")
except Exception:
    pass

# 大模型配置 —— 默认走本地 Ollama 的 OpenAI 兼容接口（无需联网、无需 API Key）
# 想切回云端，只改 .env 里的 LLM_BASE_URL / LLM_MODEL / LLM_API_KEY 即可。
LLM_API_KEY = os.getenv("LLM_API_KEY", "ollama")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "http://127.0.0.1:11434/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5-coder:14b")

# 工作区目录 —— 默认兜底路径（项目内的 workspace/ 目录）。
# 实际生效的工作目录通常由前端「设置工作目录」选择并写入 ~/.cedar/workspace_state，
# 此处仅在未选择时作为兜底默认值，不影响项目代码目录。
DEFAULT_WORKSPACE = PROJECT_ROOT / "workspace"
AGENT_WORKSPACE = Path(os.getenv("AGENT_WORKSPACE", DEFAULT_WORKSPACE))

# 在 HTTP 入口和每次 MCP 调用时绑定，不随其他会话切换而变化。
_account = ContextVar("cedar_account", default=1)
_workspace = ContextVar("cedar_workspace", default=None)
CUSTOM_TOOLS_ENABLED = os.getenv("CEDAR_CUSTOM_TOOLS", "").lower() in ("1", "true", "yes")

# Cedar 用户数据主目录：统一放在用户电脑家目录 ~/.cedar（与 DeepSeek Harness 的 ~/.dsh 同理），
# 不把对话记录、知识库索引、登录状态、工作区状态散落在本项目代码根目录里。
CEDAR_HOME = Path(os.getenv("CEDAR_HOME", str(Path.home() / ".cedar"))).expanduser().resolve()
CEDAR_SESSIONS_DIR = CEDAR_HOME / "sessions"
CEDAR_HOME.mkdir(parents=True, exist_ok=True)
CEDAR_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

WORKSPACE_STATE_FILE = CEDAR_HOME / "workspace_state"


# ===== 知识库（本地向量检索）配置 =====
# embedding 默认也走本地 Ollama 的 bge-m3（1024 维，与 text-embedding-v4 同维）。
# 需要单独指向云端 embedding 时，设置 EMBEDDING_BASE_URL / EMBEDDING_API_KEY。
KB_ENABLED = os.getenv("KB_ENABLED", "true").lower() in ("1", "true", "yes")
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "bge-m3")
EMBEDDING_BASE_URL = os.getenv("EMBEDDING_BASE_URL", LLM_BASE_URL)
EMBEDDING_API_KEY = os.getenv("EMBEDDING_API_KEY", LLM_API_KEY)
KB_INDEX_DIR = CEDAR_HOME / "kb"  # 兼容保留；实际按项目存放于 sessions/<key>/kb
KB_CHUNK_SIZE = int(os.getenv("KB_CHUNK_SIZE", "1000"))
KB_CHUNK_OVERLAP = int(os.getenv("KB_CHUNK_OVERLAP", "200"))
# 索引时跳过的目录（避免把依赖、索引自身、版本库等索引进去）
KB_SKIP_DIRS = {".venv", ".git", "node_modules", ".kb", "__pycache__"}
# 单文件大小上限（字节，近似当字符上限用），防止超大目录拖垮建索引
KB_MAX_FILE_CHARS = int(os.getenv("KB_MAX_FILE_CHARS", "200000"))
# 只索引这些文本/标记类扩展名；不做 Word/PDF 等二进制解析
KB_TEXT_EXT = {
    ".md", ".markdown", ".txt", ".rst", ".log",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs",
    ".json", ".csv", ".yaml", ".yml", ".toml", ".cfg", ".ini",
    ".html", ".css", ".scss", ".sh", ".bat", ".xml",
}


def account_id() -> int:
    return _account.get()


def sessions_dir() -> Path:
    return CEDAR_SESSIONS_DIR / f"u{account_id()}"


def _workspace_file() -> Path:
    # 首个账号沿用原工作区选择，也供独立 stdio 客户端使用。
    if account_id() == 1:
        return WORKSPACE_STATE_FILE
    return CEDAR_HOME / f"workspace_state.u{account_id()}"


def encode_project_dirname(path) -> str:
    resolved = Path(path).expanduser().resolve()
    label = re.sub(r"[^\w.-]", "-", resolved.name)[:48] or "root"
    digest = hashlib.sha256(os.fsencode(resolved)).hexdigest()[:24]
    return f"{label}-{digest}"


def project_session_dir(path) -> Path:
    d = sessions_dir() / encode_project_dirname(path)
    d.mkdir(parents=True, exist_ok=True)
    return d


def touch_project_session(path) -> Path:
    resolved = str(Path(path).resolve())
    d = project_session_dir(resolved)
    mp = d / "meta.json"
    now = time.time()
    try:
        created = json.loads(mp.read_text(encoding="utf-8")).get("created_at", now)
    except (OSError, ValueError, AttributeError):
        created = now
    atomic_text(mp, json.dumps({
        "path": resolved, "key": d.name, "created_at": created, "last_opened_at": now,
    }, ensure_ascii=False, indent=2))
    return d


def get_active_workspace() -> Path:
    bound = _workspace.get()
    if bound is not None:
        return bound
    try:
        saved = _workspace_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        saved = ""
    # 选择时已保存规范路径。再次解析会将后来替换的符号链接当成用户选择的新目录。
    return Path(saved) if saved else AGENT_WORKSPACE.expanduser().resolve()


def workspace_available(path: Path) -> bool:
    return path.is_dir() and path.resolve() == path


@contextmanager
def workspace_scope(path=None, user_id=None):
    user_token = _account.set(account_id() if user_id is None else int(user_id))
    ws_token = _workspace.set(None)
    try:
        ws = get_active_workspace() if path is None else Path(path).absolute()
        _workspace.set(ws)
        yield ws
    finally:
        _workspace.reset(ws_token)
        _account.reset(user_token)


def set_active_workspace(path) -> Path:
    if not str(path).strip():
        raise ValueError("请选择工作目录")
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_dir():
        raise ValueError(f"工作目录不存在或不是目录: {resolved}")
    touch_project_session(resolved)
    atomic_text(_workspace_file(), str(resolved))
    return resolved


def ensure_within_workspace(path: Path) -> Path:
    workspace = get_active_workspace()
    if not workspace_available(workspace):
        raise ValueError("工作目录不可用，请重新选择")
    target = path.resolve()
    if not target.is_relative_to(workspace):
        raise ValueError("Access denied: path outside workspace")
    return target
