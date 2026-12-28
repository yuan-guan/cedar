import fnmatch
import os
import re
from pathlib import Path
from typing import List, Optional

from backend.config import get_active_workspace, ensure_within_workspace

# 搜索时跳过的依赖/缓存/版本库目录，避免扫进海量无关文件
_SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules",
    "__pycache__", ".idea", ".vscode", ".gradle", "target",
    "dist", "build", ".next", ".kb", ".pytest_cache",
}
# 明确跳过已知二进制后缀
_BINARY_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svgz",
    ".pdf", ".zip", ".gz", ".tar", ".7z", ".jar", ".war", ".class",
    ".so", ".dylib", ".dll", ".exe", ".bin", ".pyc", ".woff", ".woff2",
    ".ttf", ".mp3", ".mp4", ".wav", ".mov",
}
_MAX_FILE_BYTES = 2 * 1024 * 1024
_MAX_SCAN_FILES = 8000


def _matches_include(name: str, include: str) -> bool:
    pats = [p.strip() for p in include.split(",") if p.strip()]
    if not pats:
        return True
    for pat in pats:
        if fnmatch.fnmatch(name, pat):
            return True
        if not any(ch in pat for ch in "*?[") and name.endswith(pat):
            return True
    return False


def grep_search(
    pattern: str,
    path: str = "",
    include: str = "",
    ignore_case: bool = False,
    context_lines: int = 1,
    max_results: int = 60,
) -> str:
    """在工作区内按正则（或字面文本）搜索文件内容，返回「路径:行号: 内容」列表。"""
    if not pattern:
        raise ValueError("pattern 不能为空")

    workspace = get_active_workspace().resolve()
    base = ensure_within_workspace(workspace / path) if path else workspace
    if not base.exists():
        raise FileNotFoundError(f"路径不存在: {path}")
    if not base.is_dir():
        # 允许直接传单个文件搜索
        files_iter: List[Path] = [base]
    else:
        files_iter = None

    flags = re.IGNORECASE if ignore_case else 0
    literal_fallback = False
    try:
        regex = re.compile(pattern, flags)
    except re.error:
        # 模型常直接传带括号/方括号的代码片段当搜索词，正则非法时自动退回字面匹配
        regex = re.compile(re.escape(pattern), flags)
        literal_fallback = True

    ctx_n = max(0, min(int(context_lines), 5))
    limit = max(1, min(int(max_results), 500))

    single_files: Optional[List[Path]] = files_iter
    if single_files is not None:
        candidates = single_files
    else:
        candidates = []
        scanned = 0
        for root, dirs, filenames in os.walk(base, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".git"))
            for fn in sorted(filenames):
                if not _matches_include(fn, include):
                    continue
                candidates.append(Path(root) / fn)
                scanned += 1
                if scanned >= _MAX_SCAN_FILES:
                    break
            if scanned >= _MAX_SCAN_FILES:
                break

    blocks: List[str] = []
    hits = 0
    scanned_files = 0
    truncated = False

    for f in candidates:
        if hits >= limit:
            truncated = True
            break
        if f.suffix.lower() in _BINARY_EXT:
            continue
        try:
            # 符号链接或异常路径若指向工作区外则跳过，保证沙箱边界
            ensure_within_workspace(f)
            st = f.stat()
            if not f.is_file() or st.st_size > _MAX_FILE_BYTES:
                continue
        except (ValueError, OSError):
            continue

        try:
            with f.open("rb") as bf:
                raw = bf.read(_MAX_FILE_BYTES)
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            try:
                text = raw.decode("utf-8", errors="ignore")
            except Exception:
                continue
        except OSError:
            continue

        scanned_files += 1
        lines = text.splitlines()
        match_idx = [i for i, ln in enumerate(lines) if regex.search(ln)]
        if not match_idx:
            continue

        rel = f.relative_to(workspace).as_posix()
        selected = set()
        for idx in match_idx:
            lo = max(0, idx - ctx_n)
            hi = min(len(lines), idx + ctx_n + 1)
            for j in range(lo, hi):
                selected.add(j)

        ordered = sorted(selected)
        cur_block = [f"{rel}:"]
        last_j = None
        for j in ordered:
            is_match = j in match_idx
            if last_j is not None and j > last_j + 1:
                cur_block.append("  …")
            sep = ":" if is_match else "-"
            content = lines[j].rstrip("\r")
            if len(content) > 300:
                content = content[:300] + "…"
            cur_block.append(f"{j + 1}{sep} {content}")
            last_j = j
        blocks.append("\n".join(cur_block))
        for _ in match_idx:
            hits += 1
            if hits >= limit:
                truncated = True
                break

    header = f"搜索词「{pattern}」" + ("（正则非法，已按字面文本匹配）" if literal_fallback else "")
    scope = path or "工作区根目录"
    if include:
        scope += f"（过滤 {include}）"
    if not blocks:
        return f"{header}在 {scope} 未找到匹配内容（已扫描约 {scanned_files} 个文本文件）。"

    body = "\n\n".join(blocks)
    tail = f"\n\n… 命中已达上限 {limit} 处，结果已截断；请缩小 path 或用 include 指定文件类型以精确查找。" if truncated else ""
    return f"{header}在 {scope} 找到 {hits} 处命中（扫描 {scanned_files} 个文件）：\n\n{body}{tail}"
