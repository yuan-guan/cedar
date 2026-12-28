"""通过 python -I -S -B -c 在一次性容器内运行，宿主不导入本模块。"""
import base64
import contextlib
import io
import json
import os
import socket
import sys
from pathlib import Path


def check_isolation():
    root = Path("/sys/fs/cgroup")
    try:
        quota, period = map(int, (root / "cpu.max").read_text().split())
        return (os.getuid() == 65534 and Path.cwd() == Path("/workspace")
                and os.statvfs("/").f_flag & os.ST_RDONLY
                and all(name == "lo" for _, name in socket.if_nameindex())
                and 0 < quota * 2 <= period
                and int((root / "memory.max").read_text()) <= 128 * 1024 * 1024
                and int((root / "pids.max").read_text()) <= 16)
    except (OSError, ValueError, AttributeError):
        return False


def main():
    if not check_isolation():
        print(json.dumps({"ok": False, "error": "无法确认只读根目录、网络或 cgroup v2 资源限制，已阻止执行"}))
        return
    request = json.load(sys.stdin)
    manifest = request["manifest"]
    ws = Path.cwd()
    os.environ.clear()

    def safe_path(rel="."):
        target = (ws / rel).resolve()
        if not target.is_relative_to(ws):
            raise ValueError("路径超出临时工作区")
        return target

    for rel, raw in request["files"].items():
        target = safe_path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(raw))
    namespace = {"__name__": "cedar_plugin", "WORKSPACE": ws, "safe_path": safe_path}
    logs = io.StringIO()
    try:
        with contextlib.redirect_stdout(logs), contextlib.redirect_stderr(logs):
            exec(compile(manifest["code"], "<plugin>", "exec"), namespace)
            value = namespace[manifest["entry"]](**request["arguments"])
        response = {"ok": True, "result": value, "stdout": logs.getvalue()[-1500:]}
    except Exception as exc:
        response = {"ok": False, "error": f"{type(exc).__name__} {exc}"}
    print(json.dumps(response, ensure_ascii=False, default=str, allow_nan=False))


if __name__ == "__main__":
    main()
