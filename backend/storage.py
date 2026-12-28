"""同目录临时文件写入成功后再替换，异常时保留原文件。"""
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile


@contextmanager
def atomic_writer(path: Path):
    try:
        current = path.stat()
    except FileNotFoundError:
        current = None
    if current and not stat.S_ISREG(current.st_mode):
        raise ValueError("只能写入普通文件")
    if current and not os.access(path, os.W_OK):
        raise PermissionError(f"文件不可写: {path.name}")
    temp = NamedTemporaryFile(dir=path.parent, prefix=".cedar-", delete=False)
    try:
        with temp:
            yield temp
            temp.flush()
            if current:
                os.fchmod(temp.fileno(), stat.S_IMODE(current.st_mode) & 0o777)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def atomic_text(path: Path, text: str):
    with atomic_writer(path) as stream:
        stream.write(text.encode("utf-8"))
