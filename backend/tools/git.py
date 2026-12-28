import subprocess
from pathlib import Path

from backend.config import get_active_workspace, ensure_within_workspace

_TIMEOUT = 15
_MAX_CHARS = 24000


def _git_cwd(rel_path: str = "") -> Path:
    ws = get_active_workspace().resolve()
    target = ensure_within_workspace(ws / rel_path) if rel_path else ws
    if target.exists() and target.is_file():
        target = target.parent
    if not target.exists():
        raise FileNotFoundError(f"目录不存在: {rel_path}")
    return target


def _run_git(args, cwd: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            shell=False,
        )
    except FileNotFoundError:
        return "系统未安装 git 命令行工具，无法执行 Git 查询。"
    except subprocess.TimeoutExpired:
        return "Git 命令执行超时（仓库可能过大），请缩小范围后重试。"

    out = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0 and ("not a git repository" in out.lower() or "does not have any commits" in out.lower()):
        return f"当前目录不是有效的 Git 仓库（或尚无提交）：{out.strip()[:300]}"
    if not out.strip():
        return "(无输出：当前没有变更)"
    if len(out) > _MAX_CHARS:
        out = out[:_MAX_CHARS] + f"\n\n… 输出超过 {_MAX_CHARS} 字符已截断，请用 file 参数指定具体文件查看 diff。"
    return out.strip()


def git_status(path: str = "") -> str:
    """查看 Git 分支与未提交文件状态（只读，--short 格式）。"""
    cwd = _git_cwd(path)
    return _run_git(["status", "--short", "--branch", "--untracked-files=normal"], cwd)


def git_diff(path: str = "", staged: bool = False, file: str = "") -> str:
    """查看 Git 未提交差异（staged=True 时查看已暂存差异，file 可指定单个文件）。"""
    cwd = _git_cwd(path)
    args = ["diff", "--no-color"]
    if staged:
        args.append("--staged")
    if file:
        # 校验目标文件在工作区内，并以 cwd 为基准传相对路径给 git
        target = ensure_within_workspace(get_active_workspace().resolve() / file)
        rel = target.relative_to(cwd).as_posix() if str(target).startswith(str(cwd)) else target.as_posix()
        args.extend(["--", rel])
    return _run_git(args, cwd)
