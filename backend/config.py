import hashlib
import json
import os
import re
import time
from pathlib import Path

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

# 当前生效的工作区（可被运行时动态切换，例如用户在前端自行指定目录）
ACTIVE_WORKSPACE = AGENT_WORKSPACE

# 工作区状态文件：用于跨进程共享当前工作区。
# 因为 MCP 服务端可能运行在独立子进程（stdio 模式），无法直接读取本进程的全局变量，
# 故把当前工作区持久化到该文件，子进程里的工具每次调用时读取它。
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


def encode_project_dirname(path) -> str:
    """与 DSH 的 sessions 目录命名保持一致：/Users/alex/demo -> --Users-alex-demo--。"""
    s = str(Path(path).expanduser().resolve())
    segs = [seg for seg in s.split("/") if seg]
    clean = []
    for seg in segs:
        c = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+", "-", seg).strip("-")
        clean.append(c or "x")
    body = "-".join(clean)
    name = f"--{body}--" if body else "--root--"
    if len(name.encode("utf-8")) > 200:
        h = hashlib.sha1(s.encode("utf-8")).hexdigest()[:8]
        name = name[:170] + "-" + h + "--"
    return name


def project_session_dir(path) -> Path:
    """返回某项目在 ~/.cedar/sessions/ 下的专属目录，不存在则创建并写入 meta.json。"""
    resolved = str(Path(path).expanduser().resolve())
    d = CEDAR_SESSIONS_DIR / encode_project_dirname(resolved)
    d.mkdir(parents=True, exist_ok=True)
    mp = d / "meta.json"
    if not mp.exists():
        now = time.time()
        try:
            mp.write_text(json.dumps({
                "path": resolved,
                "key": d.name,
                "created_at": now,
                "last_opened_at": now,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    return d


def touch_project_session(path) -> Path:
    d = project_session_dir(path)
    mp = d / "meta.json"
    data = {}
    try:
        if mp.exists():
            data = json.loads(mp.read_text(encoding="utf-8"))
    except Exception:
        pass
    data.update({"path": str(Path(path).expanduser().resolve()), "key": d.name, "last_opened_at": time.time()})
    data.setdefault("created_at", data["last_opened_at"])
    try:
        mp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return d


def get_active_workspace() -> Path:
    """返回当前生效的工作区目录（优先读状态文件，支持跨进程共享）。"""
    if WORKSPACE_STATE_FILE.exists():
        try:
            p = Path(WORKSPACE_STATE_FILE.read_text(encoding="utf-8").strip())
            if p.exists() and p.is_dir():
                return p.resolve()
        except Exception:
            pass
    return ACTIVE_WORKSPACE


def set_active_workspace(path) -> Path:
    """切换当前生效的工作区目录（需为已存在的目录），并持久化到状态文件。"""
    global ACTIVE_WORKSPACE
    resolved = Path(path).resolve()
    if not resolved.exists():
        raise ValueError(f"工作区不存在: {resolved}")
    if not resolved.is_dir():
        raise ValueError(f"不是目录: {resolved}")
    ACTIVE_WORKSPACE = resolved
    WORKSPACE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    WORKSPACE_STATE_FILE.write_text(str(resolved), encoding="utf-8")
    touch_project_session(resolved)
    return ACTIVE_WORKSPACE


def ensure_within_workspace(path: Path) -> Path:
    """校验并返回在工作目录内的安全路径。"""
    target = path.resolve()
    workspace = get_active_workspace().resolve()

    # 如果工作区不存在，返回目标路径（允许创建）
    if not workspace.exists():
        return target

    try:
        common = Path(os.path.commonpath([target, workspace]))
    except ValueError:
        raise ValueError("Access denied: path outside workspace")
    if common != workspace:
        raise ValueError("Access denied: path outside workspace")
    return target
