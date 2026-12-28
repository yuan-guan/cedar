"""文件内容校验。只保存摘要，不把原文件内容带入计划。"""
import hashlib
from contextvars import ContextVar
from pathlib import Path

from backend.config import ensure_within_workspace, get_active_workspace


# 仅受管 MCP 请求可提供该条件，工具参数不能覆盖。检查发生在 workspace_mutation 锁内。
write_guard = ContextVar("write_guard", default=None)


def checked_write_target(path: str) -> Path:
    target = target_path(path)
    expected = write_guard.get()
    if expected is not None and (
        str(target) != expected["path"] or fingerprint(target) != expected["before"]
    ):
        raise ValueError("重试前文件已变化，未执行写入")
    return target


def target_path(path: str) -> Path:
    return ensure_within_workspace(get_active_workspace() / path)


def fingerprint(path: Path) -> str:
    if not path.exists():
        return "missing"
    if path.is_dir():
        return "directory"
    if not path.is_file():
        raise ValueError("不支持非常规文件")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def expected_write(path: Path, content: str, append: bool) -> str:
    digest = hashlib.sha256()
    if append and path.is_file():
        with path.open("rb") as stream:
            last = b""
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                last = chunk[-1:]
            if last and last != b"\n" and not content.startswith("\n"):
                digest.update(b"\n")
    digest.update(content.encode("utf-8"))
    return digest.hexdigest()
