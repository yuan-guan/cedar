"""右栏「变更」Git 面板接口：当前分支、变更文件与增删行数、单文件 diff、初始化仓库。

全部直接对用户当前工作目录（get_active_workspace）运行只读 git 命令（init 除外），
不改动任何文件内容，路径严格限定在当前工作区子目录内。
"""

import re
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.config import ensure_within_workspace, get_active_workspace

router = APIRouter()


def _run_git(ws: Path, args: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
    import subprocess
    try:
        p = subprocess.run(
            ["git", "-C", str(ws), "-c", "core.quotepath=false", *args],
            capture_output=True,
            timeout=timeout,
        )
        return (
            p.returncode,
            p.stdout.decode("utf-8", errors="replace"),
            p.stderr.decode("utf-8", errors="replace"),
        )
    except FileNotFoundError:
        return -1, "", "系统中未找到 git 命令，请先安装 Git"
    except subprocess.TimeoutExpired:
        return -1, "", "git 命令执行超时"


def _unquote(p: str) -> str:
    p = p.strip()
    if len(p) >= 2 and p.startswith('"') and p.endswith('"'):
        try:
            return bytes(p[1:-1], "utf-8").decode("unicode_escape").encode("latin1").decode("utf-8")
        except Exception:
            return p[1:-1]
    return p


def _numstat_path(raw: str) -> str:
    """还原 git --numstat 里的重命名显示路径（如 {old => new}/a.py 或 old => new）。"""
    if " => " not in raw:
        return _unquote(raw)
    if "{" in raw:
        return _unquote(re.sub(r"\{([^{}]*)\}", lambda m: m.group(1).split(" => ", 1)[-1], raw))
    return _unquote(raw.split(" => ", 1)[1])


def _count_text_lines(fp: Path) -> tuple[int, bool]:
    """统计未跟踪新文件的行数与是否二进制（最多读 5MB 防超大文件卡死）。"""
    try:
        if fp.is_symlink() or not fp.is_file():
            return 0, True
        with open(fp, "rb") as f:
            data = f.read(5 * 1024 * 1024)
    except OSError:
        return 0, True
    if b"\x00" in data[:8192]:
        return 0, True
    if not data:
        return 0, False
    n = data.count(b"\n")
    if not data.endswith(b"\n"):
        n += 1
    return n, False


@router.get("/api/git/status")
def api_git_status():
    ws = Path(get_active_workspace()).resolve()
    rc, out, err = _run_git(ws, ["rev-parse", "--show-toplevel"])
    if rc != 0:
        return {
            "ok": True,
            "is_git": False,
            "workspace": str(ws),
            "branch": None,
            "files": [],
            "total_added": 0,
            "total_deleted": 0,
            "message": err.strip() or "当前目录不是 Git 仓库",
        }

    repo_root = out.strip()
    _, br_out, _ = _run_git(ws, ["branch", "--show-current"])
    branch = br_out.strip()
    detached = False
    if not branch:
        _, sha_out, _ = _run_git(ws, ["rev-parse", "--short", "HEAD"])
        branch = sha_out.strip() or "HEAD"
        detached = True

    has_head = _run_git(ws, ["rev-parse", "--verify", "-q", "HEAD"])[0] == 0

    # 变更文件列表（含未跟踪具体文件 -uall，只限当前工作区子目录 "."）
    _, st_out, _ = _run_git(ws, ["status", "--porcelain=v1", "-uall", "--", "."])
    status_map = {}  # path -> (status_code, orig_path)
    for line in st_out.splitlines():
        if len(line) < 4:
            continue
        xy = line[:2]
        rest = line[3:]
        orig = None
        if " -> " in rest:
            old_p, new_p = rest.split(" -> ", 1)
            orig = _unquote(old_p)
            path = _unquote(new_p)
        else:
            path = _unquote(rest)
        if xy == "??":
            code = "??"
        elif "U" in xy:
            code = "U"
        else:
            code = (xy.strip() or "M")[0]
        status_map[path] = (code, orig)

    # 已跟踪文件相对 HEAD 的净增删行数（避免 staged+unstaged 重复相加）
    numstat = {}
    if has_head:
        _, ns_out, _ = _run_git(ws, ["diff", "--relative", "--numstat", "HEAD", "--", "."])
    else:
        _, ns_out, _ = _run_git(ws, ["diff", "--relative", "--numstat", "--cached", "--", "."])
    for line in ns_out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        key = _numstat_path(parts[2])
        if parts[0] == "-" or parts[1] == "-":
            numstat[key] = (0, 0, True)
        else:
            try:
                numstat[key] = (int(parts[0]), int(parts[1]), False)
            except ValueError:
                numstat[key] = (0, 0, False)

    files = []
    for path, (code, orig) in sorted(status_map.items()):
        if code == "??":
            added, is_bin = _count_text_lines(ws / path)
            deleted = 0
        else:
            added, deleted, is_bin = numstat.get(path, (0, 0, False))
        files.append({
            "path": path,
            "orig_path": orig,
            "status": code,
            "added": added,
            "deleted": deleted,
            "binary": is_bin,
        })

    total_added = sum(f["added"] for f in files)
    total_deleted = sum(f["deleted"] for f in files)
    return {
        "ok": True,
        "is_git": True,
        "workspace": str(ws),
        "repo_root": repo_root,
        "branch": branch,
        "detached": detached,
        "has_head": has_head,
        "files": files,
        "total_added": total_added,
        "total_deleted": total_deleted,
    }


class GitDiffRequest(BaseModel):
    path: str


@router.post("/api/git/diff")
def api_git_diff(req: GitDiffRequest):
    ws = Path(get_active_workspace()).resolve()
    rel = (req.path or "").strip()
    if not rel:
        raise HTTPException(status_code=400, detail="path 不能为空")
    target = (ws / rel).resolve()
    try:
        ensure_within_workspace(target)
        target.relative_to(ws)
    except Exception as e:
        raise HTTPException(status_code=403, detail=f"路径越界，拒绝读取：{e}")

    _, un_out, _ = _run_git(ws, ["ls-files", "--others", "--exclude-standard", "--", rel])
    is_untracked = bool(un_out.strip())
    has_head = _run_git(ws, ["rev-parse", "--verify", "-q", "HEAD"])[0] == 0

    if is_untracked:
        # 未跟踪文件用 --no-index 对比 /dev/null，返回代码 1 表示有差异属于正常情况
        import subprocess
        p = subprocess.run(
            ["git", "-C", str(ws), "-c", "core.quotepath=false", "diff", "--no-index", "--", "/dev/null", rel],
            capture_output=True, timeout=20,
        )
        rc = p.returncode
        out = p.stdout.decode("utf-8", errors="replace")
        if rc not in (0, 1):
            return {"ok": False, "path": rel, "diff": "", "error": p.stderr.decode("utf-8", errors="replace")[:300]}
    elif has_head:
        rc, out, _ = _run_git(ws, ["diff", "--relative", "HEAD", "--", rel])
    else:
        rc, out, _ = _run_git(ws, ["diff", "--relative", "--cached", "--", rel])

    lines = out.splitlines()
    truncated = len(lines) > 1500
    if truncated:
        lines = lines[:1500]
    return {
        "ok": True,
        "path": rel,
        "diff": "\n".join(lines),
        "truncated": truncated,
    }


@router.post("/api/git/init")
def api_git_init():
    ws = Path(get_active_workspace()).resolve()
    rc, out, err = _run_git(ws, ["init"])
    if rc != 0:
        raise HTTPException(status_code=400, detail=err.strip() or "git init 失败")
    _, br_out, _ = _run_git(ws, ["branch", "--show-current"])
    return {
        "ok": True,
        "workspace": str(ws),
        "branch": br_out.strip() or "main",
        "message": out.strip() or "已初始化 Git 仓库",
    }
