"""知识库索引构建任务的跨进程状态（落盘为 .kb/<hash>/job.json）。

之所以用文件而非内存，是因为：
- 构建可能发生在后端主进程（/api/kb/rebuild 的后台线程），也可能（兜底）发生在
  MCP 子进程（rebuild_knowledge 工具），二者进程隔离，只能靠共享文件通信；
- 前端进度轮询也统一读这个文件，无需另开 websocket。

同时这里集中维护「按工作区分目录」的索引/任务路径，避免路径逻辑分散在多个文件里。
"""

import hashlib
import json
import threading
from pathlib import Path
from typing import Dict

from backend.config import KB_INDEX_DIR, project_session_dir

# 任务状态机
IDLE = "idle"
RUNNING = "running"
DONE = "done"
ERROR = "error"

# 单进程内的写入锁（同一进程内可能并发写同一任务文件，如构建线程）
_lock = threading.Lock()


def workspace_key(workspace) -> str:
    """工作区路径 -> 短哈希，作为索引/任务目录名，切换工作区互不干扰。"""
    ws = Path(workspace).resolve()
    return hashlib.sha1(str(ws).encode("utf-8")).hexdigest()[:16]


def index_dir(workspace) -> Path:
    """索引与任务文件所在目录：~/.cedar/sessions/<项目编码>/kb/（按项目隔离，不污染代码根目录）。"""
    return project_session_dir(workspace) / "kb"


def index_file(workspace) -> Path:
    return index_dir(workspace) / "index.pkl"


def job_file(workspace) -> Path:
    return index_dir(workspace) / "job.json"


def read_job(workspace) -> Dict:
    """读取任务状态；不存在视为 idle。"""
    f = job_file(workspace)
    if not f.exists():
        return {"status": IDLE}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return {"status": IDLE}


def write_job(workspace, state: Dict) -> None:
    """原子写入任务状态（先写临时文件再 replace，避免读到半截 JSON）。"""
    f = job_file(workspace)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(f)


def is_building(workspace) -> bool:
    return read_job(workspace).get("status") == RUNNING
