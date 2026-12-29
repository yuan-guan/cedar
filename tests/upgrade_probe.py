"""由 test_upgrade 在临时数据目录运行。只模拟对话和向量服务。"""
import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import httpx


def call(name, key, **kwargs):
    return {"type": "function", "id": key, "function": {"name": name, "arguments": json.dumps(kwargs)}}


async def model(messages):
    last = messages[-1]
    if last["role"] == "user":
        calls = [call("read_file", "config", path="server.conf"),
                 call("read_file", "doc", path="README.md")]
    elif last["tool_call_id"] == "doc":
        assert "PORT=3200" in messages[-2]["content"] and "localhost:3000" in last["content"]
        calls = [call("replace_in_file", "port", path="README.md",
                      old_text="localhost:3000", new_text="localhost:3200")]
    elif last["tool_call_id"] == "port":
        calls = [call("read_file", "check", path="README.md")]
    else:
        assert last["tool_call_id"] == "check" and "localhost:3200" in last["content"]
        return {"role": "assistant", "content": "已核对本地访问地址。"}
    return {"role": "assistant", "content": "", "tool_calls": calls}


async def exercise(client, phase):
    from backend import config
    from backend.tools import kb, custom_factory

    async def post(endpoint, **body):
        response = await client.post("/api/" + endpoint, json=body)
        response.raise_for_status()
        return response.json()

    creds = dict(username="upgrade", password="offline-test")
    if phase == "prepare":
        await post("auth/register", **creds)
    login = await post("auth/login", **creds)
    client.headers["Authorization"] = "Bearer " + login["token"]
    ws = config.AGENT_WORKSPACE
    session = dict(workspace=str(ws), session_id="demo")
    if phase == "prepare":
        await post("workspace/set", path=str(ws))
        custom_factory.create_tool("check_docs", "检查文档", "def run(): return True")
        custom_factory.manage_plugin("disable", "check_docs")
        await post("kb/rebuild")
        async with asyncio.timeout(10):
            while (job := (await client.get("/api/kb/progress")).json())["status"] == "running":
                await asyncio.sleep(0.02)
        assert job["status"] == "done" and job["chunks_indexed"] == 1, job
        result = await post("chat", message="按 server.conf 修正 README.md 本地访问地址，再核对。", **session)
        assert result["need_approval"] and result["action"]["writes"][0]["mode"] == "replace"
        await post("sessions/sync", groups={str(ws): [{"id": "demo", "action": result["action"]}]})
        return

    assert (await client.get("/api/workspace")).json()["workspace"] == str(ws)
    projects = (await client.get("/api/sessions/projects")).json()["projects"]
    assert len(projects) == 1 and projects[0]["sessions"] == 1 and projects[0]["has_kb"]
    assert "localhost:3000" in kb.search_knowledge("本地访问")
    plugin = custom_factory.read_installed("check_docs")
    assert plugin["version"] == "1.0.0" and not plugin["enabled"]
    record = Path(projects[0]["dir"]) / "conversations.json"
    action = json.loads(record.read_text())["sessions"][0]["action"]
    decision = {"approval_id": action["approval_id"], "approve": phase == "resume",
                "deny": phase == "rollback", **session}
    result = await post("chat", **decision)
    assert not result["incomplete"], result
    port = next(i for i in result["plan"]["items"] if i["tool_call_id"] == "port")
    assert port["status"] == ("succeeded" if phase == "resume" else "denied"), port
    assert (await client.post("/api/chat", json=decision)).status_code == 409
    if phase == "resume":
        removed = await post("delete", path="README.md")
        backup = Path(removed["backup_path"])
        assert backup.is_relative_to(config.CEDAR_HOME / "trash")
        with (ws / "README.md").open("xb") as restored:
            restored.write(backup.read_bytes())


async def main():
    from backend.main import app

    with patch("backend.agent_runtime.model._call_llm", model), \
         patch("backend.tools.kb._embed_once", lambda batch: [[1., 0.] for _ in batch]):
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            await exercise(client, sys.argv[1])


if __name__ == "__main__":
    phase, root_dir = sys.argv[1:]
    root = Path(root_dir)
    if (not __debug__ or phase not in ("prepare", "resume", "rollback")
            or os.environ.get("CEDAR_HOME") != str(root / "home")
            or os.environ.get("AGENT_WORKSPACE") != str(root / "项目")
            or os.environ.get("TRACE_AUTH_DB") != str(root / "home/auth.sqlite")):
        raise SystemExit("请通过 tests.test_upgrade 运行隔离演练")
    asyncio.run(main())
