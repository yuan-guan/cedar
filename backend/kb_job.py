"""同一账号、同一工作区同时只启动一个索引任务。"""
from contextvars import copy_context
from pathlib import Path
import threading
import time
from typing import Dict, Tuple

from backend.config import workspace_available
from backend.kb_state import (
    DONE,
    ERROR,
    RUNNING,
    read_job,
    workspace_key,
    write_job,
)
from backend.tools import kb as kb_mod


# 工作区 key -> 正在构建（仅后端单进程内有效）
_running = set()
_lock = threading.Lock()


def _run(workspace, key: str) -> None:
    """后台线程入口：执行构建并写回最终状态。"""
    try:
        def cb(partial: Dict) -> None:
            job = read_job(workspace)
            job.update(partial)
            write_job(workspace, job)

        n = kb_mod.build_index(progress_cb=cb, workspace=workspace)
        write_job(
            workspace,
            {
                "status": DONE,
                "workspace": str(workspace),
                "chunks_indexed": n,
                "total_files": read_job(workspace).get("total_files"),
                "files_done": read_job(workspace).get("files_done"),
                "finished_at": time.time(),
                "message": f"索引完成，共 {n} 个文本片段",
            },
        )
    except Exception as e:  # 构建失败也要落盘错误信息，便于前端提示
        write_job(
            workspace,
            {
                "status": ERROR,
                "workspace": str(workspace),
                "finished_at": time.time(),
                "message": f"重建失败: {e}",
            },
        )
    finally:
        with _lock:
            _running.discard(key)


def start_rebuild(workspace) -> Tuple[Dict, bool]:
    """启动（或复用）一个后台重建任务。

    返回 (任务状态 dict, 是否新启动)。若已有一个同工作区的任务在跑，则直接返回其状态。
    """
    workspace = Path(workspace).absolute()
    if not workspace_available(workspace):
        raise ValueError("请先选择有效的工作目录")
    key = workspace_key(workspace)
    with _lock:
        if key in _running:
            return read_job(workspace), False
        initial = {
            "status": RUNNING,
            "workspace": str(workspace),
            "total_files": None,
            "files_done": 0,
            "total_chunks": None,
            "chunks_done": 0,
            "current_file": "",
            "phase": "init",
            "started_at": time.time(),
            "finished_at": None,
            "message": "",
        }
        write_job(workspace, initial)
        _running.add(key)
        t = threading.Thread(target=copy_context().run, args=(_run, workspace, key), daemon=True)
        t.start()
    return read_job(workspace), True
