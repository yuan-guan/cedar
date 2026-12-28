"""只向一次性 Linux 容器发送批准的文件副本。宿主工作区不挂载到容器。"""
import base64
import json
import os
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from backend import config
from .plugin_spec import permissions_for

IMAGE = "python:3.12-slim"
RUNNER = Path(__file__).resolve().parents[1] / "mcpsvc" / "custom_runner.py"
MAX_INPUT = 2 * 1024 * 1024
MAX_OUTPUT = 256 * 1024


def snapshots(permissions):
    paths = permissions_for(permissions)["read"]
    workspace = config.get_active_workspace()
    if not config.workspace_available(workspace):
        raise ValueError("工作区不可用")
    result = {}
    remaining = MAX_INPUT
    # 逐层使用目录描述符，避免检查和打开之间路径被换成符号链接。
    for path in paths:
        parts = path.split("/")
        flags = os.O_RDONLY | os.O_NOFOLLOW
        directory = os.open(workspace, flags | os.O_DIRECTORY)
        try:
            for part in parts[:-1]:
                child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
                os.close(directory)
                directory = child
            fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("插件输入必须是无硬链接的普通文件")
                content = stream.read(remaining + 1)
        finally:
            os.close(directory)
        remaining -= len(content)
        if remaining < 0:
            raise ValueError("插件输入文件总量上限为 2 MiB")
        result[path] = base64.b64encode(content).decode("ascii")
    return result


def _control(command):
    try:
        proc = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Docker 控制命令超时") from exc
    if proc.returncode:
        raise RuntimeError(f"Docker 隔离环境不可用，{proc.stderr.strip()[-500:]}")
    return proc.stdout.strip()


def _start(command, packet, timeout):
    # 不让插件通过 stdout 或 stderr 耗尽 MCP 进程内存。
    with tempfile.TemporaryFile() as source, selectors.DefaultSelector() as events:
        source.write(packet)
        source.seek(0)
        proc = subprocess.Popen(command, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = bytearray()
        deadline = time.monotonic() + timeout
        try:
            events.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not events.select(remaining):
                    raise TimeoutError(f"插件执行超时（{timeout:g} 秒）")
                chunk = os.read(proc.stdout.fileno(), 16384)
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > MAX_OUTPUT:
                    raise ValueError("插件输出超过 256 KiB")
            try:
                status = proc.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError("插件执行超时") from exc
            if status:
                raise RuntimeError(f"插件异常退出（exit={status}）{output[-500:].decode(errors='replace')}")
            return json.loads(output)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()


def run_isolated(manifest, arguments):
    docker = shutil.which("docker")
    if sys.platform not in ("darwin", "linux") or not docker:
        raise RuntimeError("需要 macOS 或 Linux 与 Docker，已阻止执行")
    endpoint = _control([docker, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
    if not endpoint.startswith("unix:///") or os.getenv("DOCKER_HOST", endpoint) != endpoint:
        raise RuntimeError("仅支持本地 Docker Unix 套接字，已阻止执行")
    cli = [docker, "--host", endpoint]
    packet = json.dumps({"manifest": manifest, "arguments": arguments,
                         "files": snapshots(manifest["permissions"])}, allow_nan=False).encode()
    name = "cedar-plugin-" + uuid.uuid4().hex
    command = [
        *cli, "create", "--name", name, "--pull=never", "--interactive",
        "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--user=65534:65534", "--memory=128m", "--memory-swap=128m", "--cpus=0.5",
        "--pids-limit=16", "--ulimit", "nofile=64:64", "--log-driver=none",
        "--tmpfs", "/workspace:rw,noexec,nosuid,nodev,size=8m,uid=65534,gid=65534,mode=0700",
        "--workdir=/workspace", "--entrypoint=/usr/local/bin/python3",
        *[f"--env={key}=" for var in ("http_proxy", "https_proxy", "ftp_proxy", "all_proxy", "no_proxy")
          for key in (var, var.upper())],
        IMAGE, "-I", "-S", "-B", "-c", RUNNER.read_text(encoding="utf-8"),
    ]
    container = _control(command)
    try:
        result = _start([*cli, "start", "-ai", container], packet, manifest["timeout"])
    finally:
        try:
            _control([*cli, "rm", "-f", container])
        except (OSError, RuntimeError) as exc:
            raise RuntimeError(f"无法确认已清理容器 {name}，{exc}") from exc
    if not isinstance(result, dict) or result.get("ok") is not True:
        reason = result.get("error") if isinstance(result, dict) else "返回格式无效"
        raise RuntimeError(str(reason)[:1000])
    value = result.get("result")
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    logs = str(result.get("stdout", ""))[-1500:]
    return (text + (f"\n[print 输出]\n{logs}" if logs else "")) or "(工具执行成功，无返回值)"
