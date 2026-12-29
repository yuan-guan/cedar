"""在系统分配的本机端口上验证 Uvicorn、静态首页和 API，使用临时账号库。"""
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx


def check():
    from backend import __version__

    with tempfile.TemporaryDirectory() as tmp, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        env = dict(os.environ, CEDAR_HOME=tmp, TRACE_AUTH_DB=str(Path(tmp) / "auth.sqlite"),
                   AGENT_WORKSPACE=tmp, CEDAR_CUSTOM_TOOLS="false", PYTHON_DOTENV_DISABLED="1")
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "backend.main:app", "--fd", str(sock.fileno())],
            pass_fds=(sock.fileno(),), env=env,
        )
        try:
            with httpx.Client(base_url=url, trust_env=False) as client:
                deadline = time.monotonic() + 30
                while server.poll() is None and time.monotonic() < deadline:
                    try:
                        page = client.get("/").raise_for_status()
                        break
                    except httpx.ConnectError:
                        time.sleep(0.1)
                else:
                    raise RuntimeError("服务启动失败或超时")
                if "Cedar" not in page.text:
                    raise RuntimeError("未找到工作台首页")
                version = client.get("/openapi.json").raise_for_status().json()["info"]["version"]
                if version != __version__ or client.get("/api/auth/me").status_code != 401:
                    raise RuntimeError("应用版本或未登录响应不符")
                print(f"Cedar {version} 启动检查通过")
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
                raise


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    os.chdir(root)
    sys.path.insert(0, str(root))
    check()
