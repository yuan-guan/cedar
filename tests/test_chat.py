"""两种 HTTP 接口使用同一份模型输出，真实执行 MCP 写入与 SQLite 恢复。"""
import json
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

import httpx

from tests.support import WorkspaceFixture, agent, app, call, config


async def chunks(content, calls):
    for index, tc in enumerate(calls):
        fn = tc["function"]
        args = fn["arguments"]
        for part, text in enumerate((args[:10], args[10:])):
            delta = Obj(index=index, id=None if part else tc["id"],
                        function=Obj(name=None if part else fn["name"], arguments=text))
            yield Obj(choices=[Obj(delta=Obj(content=None, tool_calls=[delta]))])
    for char in content:
        yield Obj(choices=[Obj(delta=Obj(content=char, tool_calls=[]))])


async def completion(*, messages, stream=False, **kwargs):
    first = messages[-1]["role"] == "user"
    content = "" if first else "文件已更新。"
    calls = [
        call("write_file", "one", path="日志.txt", content="新增", append=True),
        call("write_file", "two", path="另一份.txt", content="第二项"),
    ] if first else []
    if stream:
        return chunks(content, calls)
    native = [Obj(model_dump=lambda tc=tc: tc) for tc in calls]
    return Obj(choices=[Obj(message=Obj(content=content, tool_calls=native))])


class ChatContract(WorkspaceFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        model = self.enterContext(patch("openai.AsyncOpenAI"))
        model.return_value.chat.completions.create = completion
        self.enterContext(patch.object(agent.MCP_CLIENT, "openai_tools", []))
        self.addAsyncCleanup(agent.close_agent)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ))
        reg = await self.client.post("/api/auth/register", json={"username": "tester", "password": "test-only"})
        self.client.headers["Authorization"] = "Bearer " + reg.json()["token"]

    async def submit(self, stream, conflict=False, **body):
        path = "/api/chat/stream" if stream else "/api/chat"
        response = await self.client.post(path, json={"session_id": path, **body})
        if not stream:
            self.assertEqual(response.status_code, 409 if conflict else 200, response.text)
            return response.json()
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/event-stream", response.headers["content-type"])
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        terminal = [e for e in events if e["type"] in ("error", "done")]
        self.assertEqual(terminal, [events[-1]])
        self.assertEqual(events[0]["type"], "status")
        result = events[-1].copy()
        self.assertEqual(result.pop("type"), "error" if conflict else "done", result)
        ends = [(e["id"], e["state"]) for e in events if e["type"] == "tool_end"]
        self.assertEqual(ends, [(s["tcId"], s["state"]) for s in result.get("steps", [])])
        return result

    async def compare(self, decision, states, *, failure=False, reopen=False):
        outcomes = []
        for stream, workspace in [(False, self.a), (True, self.b)]:
            config.set_active_workspace(workspace)
            log, second = workspace / "日志.txt", workspace / "另一份.txt"
            log.write_text("原文")
            if failure:
                second.mkdir()  # 真实写入失败，不能覆盖目录
            start = await self.submit(stream, message="修改两个文件", workspace=str(workspace))
            self.assertTrue(start["ok"] and start["need_approval"])
            self.assertEqual(start["steps"], [])
            action = start["action"]
            self.assertEqual(action["workspace"], str(workspace))
            self.assertEqual(action["type"], "approval")
            self.assertTrue(action["approval_id"])
            self.assertEqual([(w["path"], w["content"]) for w in action["writes"]],
                             [("日志.txt", "新增"), ("另一份.txt", "第二项")])
            self.assertEqual([(w["tool_call_id"], w["mode"]) for w in action["writes"]],
                             [("one", "append"), ("two", "write")])
            body = dict(workspace=str(workspace), approval_id=action["approval_id"], **decision)
            if reopen:
                await agent.close_agent()
                stale = await self.submit(stream, conflict=True, workspace=str(workspace),
                                          approval_id="expired", approve=True)
                self.assertIn("失效", stale["detail"])
            self.assertEqual(log.read_text(), "原文")
            self.assertEqual(second.exists(), failure)
            done = await self.submit(stream, **body)
            self.assertTrue(done["ok"])
            self.assertEqual(done["incomplete"], failure)
            for step in done["steps"]:
                self.assertTrue(step.pop("time"))
            self.assertEqual([(s["tcId"], s["state"]) for s in done["steps"]], states)
            if failure:
                self.assertIn("write_file 另一份.txt", done["reply"])
                self.assertTrue(second.is_dir())
            elif len(states) < 2:
                self.assertIn(f"跳过 {2 - len(states)} 项", done["reply"])
            else:
                self.assertEqual(done["reply"], "文件已更新。")
            if reopen:
                await agent.close_agent()
                replay = await self.submit(stream, conflict=True, **body)
                self.assertIn("待审批", replay["detail"])
            self.assertEqual(log.read_text(), "原文\n新增" if states else "原文")
            if ("two", "ok") in states:
                self.assertEqual(second.read_text(), "第二项")
            elif not failure:
                self.assertFalse(second.exists())
            outcomes.append((action["writes"], done))
        self.assertEqual(*outcomes)

    async def test_approve(self):
        await self.compare({"approve": True}, [("one", "ok"), ("two", "ok")])

    async def test_deny(self):
        await self.compare({"deny": True, "perm": "auto"}, [])

    async def test_partial_failure(self):
        await self.compare({"approve": True}, [("one", "ok"), ("two", "err")], failure=True)

    async def test_stale_and_replayed_decisions_after_restart(self):
        await self.compare({"decisions": {"one": True, "two": False}}, [("one", "ok")], reopen=True)

    async def test_retry_between_http_and_sse_uses_only_saved_parameters(self):
        start = await self.submit(False, message="修改两个文件")
        self.assertEqual(start["plan"]["goal"], "修改两个文件")
        self.assertTrue(all(i["status"] == "awaiting_approval" for i in start["plan"]["items"]))
        real = agent.MCP_CLIENT.call_tool

        async def fail_second(name, args):
            if args["path"] == "另一份.txt":
                return "Error: 模拟写入失败"
            return await real(name, args)

        with patch.object(agent.MCP_CLIENT, "call_tool", fail_second):
            failed = await self.submit(True, session_id="/api/chat", approve=True,
                                       approval_id=start["action"]["approval_id"])
        self.assertTrue(failed["incomplete"])
        self.assertEqual([i["retryable"] for i in failed["plan"]["items"]], [False, True])
        self.assertNotIn("_retry", json.dumps(failed))
        await agent.close_agent()
        retry = {"retry_id": failed["retry_id"], "workspace": str(self.a)}
        await self.submit(False, conflict=True, message="换个文件", **retry)
        await self.submit(True, conflict=True, **retry)  # 另一个会话
        done = await self.submit(False, **retry)
        self.assertFalse(done["incomplete"])
        self.assertEqual([s["tcId"] for s in done["steps"]], ["two"])
        self.assertEqual([i["attempts"] for i in done["plan"]["items"]], [1, 2])
        self.assertEqual((self.a / "日志.txt").read_text(), "新增")
        self.assertEqual((self.a / "另一份.txt").read_text(), "第二项")
        await self.submit(True, session_id="/api/chat", conflict=True, **retry)
