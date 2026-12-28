"""任务计划、磁盘核验与受限重试。"""
import unittest
from unittest.mock import AsyncMock, patch

from tests.support import WorkspaceFixture, agent, call, graph
from backend.agent_runtime.planning import public_plan


class PlanTests(WorkspaceFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = [
            call("write_file", "one", path="a", content="新增", append=True),
            call("write_file", "two", path="b", content="第二项"),
            call("write_file", "three", path="c", content="拒绝项"),
        ]

        async def model(state):
            calls = self.calls if not state["iterations"] else []
            return {"messages": [{"role": "assistant", "content": "已完成", "tool_calls": calls}],
                    "iterations": state["iterations"] + 1}

        self.enterContext(patch.object(graph, "call_model", model))
        self.enterContext(patch.object(agent, "ensure_connected", AsyncMock()))
        self.addAsyncCleanup(agent.close_agent)

    async def snapshot(self):
        runtime = await graph.get_graph()
        return await runtime.aget_state({"configurable": {"thread_id": "default"}})

    async def test_plan_persisted_before_approval(self):
        await agent.run_agent_graph(message="修改三个文件")
        await agent.close_agent()
        plan = public_plan((await self.snapshot()).values)
        self.assertEqual(plan["goal"], "修改三个文件")
        self.assertEqual([i["target"] for i in plan["items"]], ["a", "b", "c"])
        self.assertEqual([i["tool_call_id"] for i in plan["items"]], ["one", "two", "three"])
        self.assertIn("仅追加一次", plan["items"][0]["condition"])
        self.assertTrue(all(i["status"] == "awaiting_approval" for i in plan["items"]))
        self.assertEqual(list(self.a.iterdir()), [])

    async def test_approval_outcomes_persist_and_new_turn_resets(self):
        with patch.object(agent.MCP_CLIENT, "call_tool", AsyncMock(side_effect=["Error: failed", "ok"])):
            await agent.run_agent_graph(message="修改三个文件")
            await agent.run_agent_graph(decisions={"one": True, "two": True})
        await agent.close_agent()
        items = (await self.snapshot()).values["plan"]
        self.assertEqual([i["decision"] for i in items], ["approved", "approved", "denied"])
        self.assertEqual([i["attempts"] for i in items], [1, 1, 0])
        self.assertEqual(items[-1]["status"], "denied")
        self.calls = []
        await agent.run_agent_graph(message="你好")
        self.assertEqual((await self.snapshot()).values["plan"], [])

    async def test_real_mcp_file_evidence(self):
        self.calls = [
            call("write_file", "w", path="a", content="甲\r\n乙"),
            call("replace_in_file", "r", path="a", old_text="乙", new_text="丙"),
            call("move_file", "m", src="a", dst="nested/b"),
            call("delete_file", "d", path="nested/b"),
            call("create_directory", "dir", path="empty"),
        ]
        await agent.MCP_CLIENT.connect()
        result = await agent.run_agent_graph(message="修改文件", perm="auto")
        items = (await self.snapshot()).values["plan"]
        self.assertFalse(result["incomplete"], items)
        self.assertTrue(all(i["status"] == "succeeded" for i in items))
        self.assertIn("备份", items[3]["evidence"])
        self.assertFalse((self.a / "a").exists())
        self.assertFalse((self.a / "nested/b").exists())
        self.assertEqual(next((self.home / "trash").rglob("b")).read_bytes(), "甲\r\n丙".encode())

    async def test_false_success_needs_verification(self):
        self.calls = self.calls[:1]
        with patch.object(agent.MCP_CLIENT, "call_tool", AsyncMock(return_value="ok")):
            result = await agent.run_agent_graph(message="追加文件", perm="auto")
        item = (await self.snapshot()).values["plan"][0]
        self.assertTrue(result["incomplete"])
        self.assertEqual(item["status"], "pending_verification")
        self.assertFalse(item["retryable"])

    async def test_missing_backup_and_wrong_move_are_not_success(self):
        self.calls = [call("move_file", "move", src="a", dst="b"), call("delete_file", "del", path="c")]
        (self.a / "a").write_text("原文")
        (self.a / "c").write_text("还需备份")

        async def incomplete(tool, args):
            if tool == "move_file":
                (self.a / "a").unlink()
                (self.a / "b").write_text("不匹配")
            else:
                (self.a / "c").unlink()
            return '{"status":"ok"}'

        with patch.object(agent.MCP_CLIENT, "call_tool", incomplete):
            result = await agent.run_agent_graph(message="移动和删除", perm="auto")
        self.assertTrue(result["incomplete"])
        items = (await self.snapshot()).values["plan"]
        self.assertEqual([i["status"] for i in items], ["pending_verification"] * 2)

    async def test_restart_only_retries_failed_approved_file(self):
        (self.a / "a").write_text("原文")
        real = agent.MCP_CLIENT.call_tool
        seen = []

        async def fail_once(name, args, **kwargs):
            seen.append(args["path"])
            if seen == ["a", "b"]:
                return "Error: 临时写入失败"
            return await real(name, args, **kwargs)

        await agent.MCP_CLIENT.connect()
        with patch.object(agent.MCP_CLIENT, "call_tool", fail_once):
            start = await agent.run_agent_graph(message="修改三个文件")
            failed = await agent.run_agent_graph(approval_id=start["action"]["approval_id"],
                                                 decisions={"one": True, "two": True, "three": False})
            self.assertTrue(failed["incomplete"])
            self.assertEqual(seen, ["a", "b"])
            self.assertEqual([i["status"] for i in (await self.snapshot()).values["plan"]],
                             ["succeeded", "failed", "denied"])
            await agent.close_agent()
            await agent.MCP_CLIENT.connect()
            with self.assertRaises(agent.TaskConflict):
                await agent.run_agent_graph(retry_id="stale")
            done = await agent.run_agent_graph(retry_id=failed["retry_id"])
            with self.assertRaises(agent.TaskConflict):
                await agent.run_agent_graph(retry_id=failed["retry_id"])
        self.assertEqual(seen, ["a", "b", "b"])
        self.assertFalse(done["incomplete"])
        self.assertIn("成功 2 项", done["reply"])
        self.assertIn("跳过 1 项", done["reply"])
        self.assertEqual([i["attempts"] for i in (await self.snapshot()).values["plan"]], [1, 2, 0])
        self.assertEqual((self.a / "a").read_text(), "原文\n新增")
        self.assertEqual((self.a / "b").read_text(), "第二项")
        self.assertFalse((self.a / "c").exists())

    async def test_retry_limit_and_stale_id(self):
        self.calls = self.calls[:1]
        tool = AsyncMock(return_value="Error: 写入失败")
        with patch.object(agent.MCP_CLIENT, "call_tool", tool):
            first = await agent.run_agent_graph(message="修改文件", perm="auto")
            second = await agent.run_agent_graph(retry_id=first["retry_id"])
            with self.assertRaises(agent.TaskConflict):
                await agent.run_agent_graph(retry_id=first["retry_id"])
            last = await agent.run_agent_graph(retry_id=second["retry_id"])
        self.assertNotIn("retry_id", last)
        self.assertEqual(tool.await_count, 3)
        self.assertTrue(last["incomplete"])

    async def test_changed_file_blocks_retry(self):
        self.calls = self.calls[:1]
        tool = AsyncMock(return_value="Error: 写入失败")
        with patch.object(agent.MCP_CLIENT, "call_tool", tool):
            first = await agent.run_agent_graph(message="追加文件", perm="auto")
            (self.a / "a").write_text("用户的新内容")
            last = await agent.run_agent_graph(retry_id=first["retry_id"])
        self.assertNotIn("retry_id", last)
        self.assertTrue(last["incomplete"])
        self.assertEqual(tool.await_count, 1)
        self.assertEqual((self.a / "a").read_text(), "用户的新内容")

    async def test_mcp_rechecks_write_guard_inside_lock(self):
        await agent.MCP_CLIENT.connect()
        target = self.a / "a"
        target.write_text("并发写入")
        result = await agent.MCP_CLIENT.call_tool("write_file", {"path": "a", "content": "覆盖"},
                                                 guard={"path": str(target), "before": "missing"})
        self.assertIn("重试前文件已变化", result)
        self.assertEqual(target.read_text(), "并发写入")

    async def test_timeout_after_append_is_reconciled(self):
        from backend.tools.write import write_file

        self.calls = self.calls[:1]
        (self.a / "a").write_text("原文")

        async def lost_response(name, args):
            write_file(**args)
            raise TimeoutError("丢失返回值")

        with patch.object(agent.MCP_CLIENT, "call_tool", lost_response):
            result = await agent.run_agent_graph(message="追加文件", perm="auto")
        self.assertNotIn("retry_id", result)
        self.assertFalse(result["incomplete"])
        self.assertEqual((self.a / "a").read_text(), "原文\n新增")

    async def test_repeated_model_append_has_no_second_approval(self):
        async def repeated(state):
            tc = call("write_file", f"id-{state['iterations']}", path="a", content="新增", append=True)
            return {"iterations": state["iterations"] + 1,
                    "messages": [{"role": "assistant", "content": "", "tool_calls": [tc]}]}

        await agent.MCP_CLIENT.connect()
        with patch.object(graph, "call_model", repeated):
            start = await agent.run_agent_graph(message="追加一行")
            done = await agent.run_agent_graph(approve=True, approval_id=start["action"]["approval_id"])
        self.assertFalse(done.get("need_approval"))
        self.assertEqual([i["status"] for i in done["plan"]["items"]], ["succeeded", "skipped"])
        self.assertEqual((self.a / "a").read_text(), "新增")

    async def test_unknown_write_cannot_be_retried_without_proof(self):
        self.calls = self.calls[:1]
        with patch.object(agent.MCP_CLIENT, "call_tool", AsyncMock(side_effect=TimeoutError())):
            done = await agent.run_agent_graph(message="追加一行", perm="auto")
        self.assertEqual(done["plan"]["items"][0]["status"], "pending_verification")
        self.assertNotIn("retry_id", done)
        self.assertTrue(done["incomplete"])

    async def test_deny_after_disabling_custom_tools_preserves_mixed_approval(self):
        from backend import config

        self.calls = [self.calls[0], call("create_tool", "custom", name="demo", code="def run(): return 1")]
        with patch.object(config, "CUSTOM_TOOLS_ENABLED", True):
            first = await agent.run_agent_graph(message="追加文件并创建工具", perm="auto")
        await agent.close_agent()
        tools = AsyncMock(return_value="ok")
        with patch.object(agent.MCP_CLIENT, "call_tool", tools):
            done = await agent.run_agent_graph(deny=True, approval_id=first["action"]["approval_id"])
        tools.assert_not_awaited()
        self.assertEqual([i["status"] for i in done["plan"]["items"]], ["denied", "denied"])

    async def test_resume_does_not_approve_next_batch(self):
        async def model(state):
            index = state["iterations"]
            calls = self.calls[index:index + 1] if index < 2 else []
            return {"iterations": index + 1,
                    "messages": [{"role": "assistant", "content": "", "tool_calls": calls}]}

        await agent.MCP_CLIENT.connect()
        with patch.object(graph, "call_model", model):
            first = await agent.run_agent_graph(message="分别修改两个文件")
            second = await agent.run_agent_graph(approve=True, approval_id=first["action"]["approval_id"])
            self.assertEqual([i["tool_call_id"] for i in second["action"]["writes"]], ["two"])
            self.assertNotEqual(first["action"]["approval_id"], second["action"]["approval_id"])
            self.assertFalse((self.a / "b").exists())
            done = await agent.run_agent_graph(deny=True, approval_id=second["action"]["approval_id"])
        self.assertEqual([i["status"] for i in done["plan"]["items"]], ["succeeded", "denied"])
        self.assertEqual((self.a / "a").read_text(), "新增")
        self.assertFalse((self.a / "b").exists())
