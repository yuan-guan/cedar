import asyncio
import json
import time
import subprocess
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.config import (
    CEDAR_HOME, sessions_dir, get_active_workspace,
    set_active_workspace, touch_project_session, workspace_available,
)
from backend.storage import atomic_text

router = APIRouter()


class SetWorkspaceRequest(BaseModel):
    path: str


@router.get("/api/workspace")
def api_get_workspace():
    """返回当前生效的工作区目录。"""
    ws = get_active_workspace()
    if not workspace_available(ws):
        return {"ok": True, "workspace": None, "cedar_home": str(CEDAR_HOME)}
    touch_project_session(ws)
    return {"ok": True, "workspace": str(ws), "cedar_home": str(CEDAR_HOME)}


@router.post("/api/workspace/set")
def api_set_workspace(req: SetWorkspaceRequest):
    """切换当前生效的工作区目录（必须是已存在的目录）。"""
    try:
        ws = set_active_workspace(req.path)
        return {"ok": True, "workspace": str(ws)}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


def _pick_folder_native() -> tuple:
    """
    打开系统原生文件夹选择框，返回 (path, error)。
    error 为 None 表示成功；"cancelled" 表示用户取消；
    其它字符串表示失败原因（如无法连接 GUI）。

    本机是 macOS 时优先用 osascript 的 choose folder，最原生、最稳定；
    非 macOS 或 osascript 不可用时返回 native_picker_unavailable，
    交由前端引导用户手动输入绝对路径。
    """
    if sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["osascript", "-e",
                 'POSIX path of (choose folder with prompt "选择 Agent 工作目录")'],
                capture_output=True, text=True, timeout=600,
            )
            if result.returncode == 0:
                path = result.stdout.strip().rstrip("/")
                if path:
                    return path, None
                return None, "cancelled"
            err = result.stderr.strip()
            # -128 是 AppleScript 标准取消码（不受系统中英文/本地化语言影响）
            if "-128" in err or "cancel" in err.lower() or "取消" in err:
                return None, "cancelled"
            # 非取消错误（如无 GUI 权限），交给下方兜底
        except Exception:
            pass
    return None, "native_picker_unavailable"


@router.post("/api/workspace/pick")
async def api_pick_workspace():
    """
    弹出系统文件夹选择框，将用户选定的目录设为工作区。

    说明：纯网页前端无法获取用户所选文件夹的真实绝对路径（出于安全只暴露相对路径），
    而本应用前后端同机运行，因此由后端直接打开系统原生选择框拿到真实路径。
    """
    path, err = await asyncio.to_thread(_pick_folder_native)
    if err == "cancelled":
        return {"ok": False, "cancelled": True, "message": "用户取消了选择"}
    if err:
        return {
            "ok": False,
            "error": "native_picker_unavailable",
            "message": "无法弹出系统文件夹选择框，请在下方手动输入绝对路径后点击「应用」。",
        }
    try:
        ws = set_active_workspace(path)
        return {"ok": True, "workspace": str(ws)}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


class SyncSessionsRequest(BaseModel):
    groups: dict


@router.post("/api/sessions/sync")
def api_sync_sessions(req: SyncSessionsRequest):
    """把前端各项目的会话列表落盘到 ~/.cedar/sessions/<账号>/<项目编码>/conversations.json。

    这样对话信息不只存在浏览器 localStorage 里，而是像 DSH 一样按项目存到用户家目录下。
    """
    synced = []
    for raw_path, sessions in (req.groups or {}).items():
        if not raw_path or not isinstance(raw_path, str):
            continue
        if not isinstance(sessions, list):
            continue
        ws = Path(raw_path).expanduser().resolve()
        pdir = touch_project_session(ws)
        payload = {
            "path": str(ws),
            "updated_at": time.time(),
            "count": len(sessions),
            "sessions": sessions,
        }
        f = pdir / "conversations.json"
        atomic_text(f, json.dumps(payload, ensure_ascii=False, indent=2))
        synced.append(str(pdir))
    return {"ok": True, "cedar_home": str(CEDAR_HOME), "synced_dirs": synced}


@router.get("/api/sessions/projects")
def api_list_session_projects():
    """列出 ~/.cedar/sessions 下已落盘的项目目录及对话/索引概况。"""
    items = []
    root = sessions_dir()
    root.mkdir(parents=True, exist_ok=True)
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        meta = {}
        mp = d / "meta.json"
        if mp.exists():
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
            except Exception:
                pass
        conv_count = 0
        cf = d / "conversations.json"
        if cf.exists():
            try:
                conv_count = json.loads(cf.read_text(encoding="utf-8")).get("count", 0)
            except Exception:
                pass
        items.append({
            "dir": str(d),
            "key": d.name,
            "path": meta.get("path", ""),
            "sessions": conv_count,
            "has_kb": (d / "kb" / "index.npz").exists(),
        })
    return {
        "ok": True,
        "cedar_home": str(CEDAR_HOME),
        "sessions_root": str(root),
        "projects": items,
    }
