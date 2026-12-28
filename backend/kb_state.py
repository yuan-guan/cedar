"""按账号及工作区隔离知识库索引、任务进度。"""
import json
from pathlib import Path
from typing import Dict

from backend.config import account_id, encode_project_dirname, project_session_dir
from backend.storage import atomic_text

IDLE = "idle"
RUNNING = "running"
DONE = "done"
ERROR = "error"


def workspace_key(workspace) -> str:
    return f"{account_id()}:{encode_project_dirname(workspace)}"


def index_dir(workspace) -> Path:
    """索引与任务文件所在目录：~/.cedar/sessions/<账号>/<项目编码>/kb/（按项目隔离，不污染代码根目录）。"""
    return project_session_dir(workspace) / "kb"


def index_file(workspace) -> Path:
    return index_dir(workspace) / "index.npz"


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
    atomic_text(f, json.dumps(state, ensure_ascii=False))


def is_building(workspace) -> bool:
    return read_job(workspace).get("status") == RUNNING
