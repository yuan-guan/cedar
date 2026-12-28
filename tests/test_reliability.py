"""离线回归测试。只使用临时工作区，模型和向量服务都不访问网络。"""
import asyncio
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import httpx

# 导入模块时也会初始化 SQLite。测试进程不能接触用户的数据库和本地工具。
_import_home = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(_import_home.cleanup)
with patch.dict(os.environ, CEDAR_HOME=_import_home.name, CEDAR_CUSTOM_TOOLS="false",
                TRACE_AUTH_DB=str(Path(_import_home.name) / "auth.sqlite")):
    from backend import __version__, agent, auth_store, config, kb_state
    from backend.main import app
    from backend.tools import custom_factory, delete, kb
    from backend.tools.edit import replace_in_file
    from backend.tools.move import move_file
    from backend.tools.write import write_file


class WorkspaceFixture:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.a, self.b, self.home = root / "项目 A", root / "B", root / "state"
        for path in (self.a, self.b, self.home):
            path.mkdir()
        self.enterContext(patch.dict(os.environ, CEDAR_HOME=str(self.home), CEDAR_CUSTOM_TOOLS="false"))
        self.enterContext(patch.multiple(
            config, CEDAR_HOME=self.home, CEDAR_SESSIONS_DIR=self.home / "sessions",
            WORKSPACE_STATE_FILE=self.home / "workspace_state", AGENT_WORKSPACE=self.a,
        ))
        self.enterContext(patch.object(delete, "TRASH_DIR", self.home / "trash"))
        self.enterContext(patch.object(auth_store, "DB_PATH", self.home / "auth.sqlite"))
        auth_store.init_db()
        self.enterContext(patch.multiple(agent, CHECKPOINT_DB=self.home / "checkpoints.sqlite",
                                         GRAPH=None, CUSTOM_TOOLS_ENABLED=False, LLM_API_KEY="test"))
        config.set_active_workspace(self.a)


class Files(WorkspaceFixture, unittest.TestCase):
    def test_missing_root_is_not_recreated(self):
        self.a.rmdir()
        with self.assertRaises(ValueError):
            write_file("missing.txt", "test")
        self.assertFalse(self.a.exists())

    def test_saved_workspace_cannot_be_redirected_by_symlink(self):
        self.a.rmdir()
        self.a.symlink_to(self.b, target_is_directory=True)
        self.assertFalse(config.workspace_available(config.get_active_workspace()))
        with self.assertRaises(ValueError):
            write_file("wrong-project", "test")
        self.assertFalse((self.b / "wrong-project").exists())

    def test_failed_move_preserves_both_files(self):
        src, dst = self.a / "a", self.a / "b"
        src.write_text("new")
        dst.write_text("old")
        with patch.object(Path, "replace", side_effect=OSError("模拟移动失败")):
            with self.assertRaises(OSError):
                move_file("a", "b", overwrite=True)
        self.assertEqual((src.read_text(), dst.read_text()), ("new", "old"))
        move_file("a", "b", overwrite=True)
        self.assertEqual(dst.read_text(), "new")

    def test_write_failure_keeps_original(self):
        target = self.a / "file"
        target.write_text("old")
        with patch("backend.storage.os.replace", side_effect=OSError("模拟写入失败")):
            for operation in (lambda: write_file("file", "new"),
                              lambda: replace_in_file("file", "old", "new")):
                with self.assertRaises(OSError):
                    operation()
                self.assertEqual(target.read_text(), "old")
                self.assertEqual(list(self.a.iterdir()), [target])

    def test_edit_preserves_mode_and_original_line_endings(self):
        target = self.a / "file"
        target.write_bytes(b"hello\r\nworld")
        target.chmod(0o750)
        replace_in_file("file", "hello", "hi")
        write_file("file", "end", append=True)
        self.assertEqual(target.read_bytes(), b"hi\r\nworld\nend")
        self.assertEqual(target.stat().st_mode & 0o777, 0o750)

    def test_failed_backup_preserves_file(self):
        target = self.a / "notes.txt"
        target.write_text("keep")
        with patch.object(delete.shutil, "copy2", side_effect=OSError("备份失败")):
            with self.assertRaises(OSError):
                delete.delete_file(target.name)
        self.assertEqual(target.read_text(), "keep")

    def test_paths_and_accounts_have_distinct_storage(self):
        keys = [config.project_session_dir(self.a / "docs" / "dev"),
                config.project_session_dir(self.a / "docs-dev")]
        with config.workspace_scope(user_id=2):
            keys.append(config.project_session_dir(self.a / "docs-dev"))
        self.assertEqual(len(set(keys)), 3)

    def test_index_destination_pinned_across_workspace_switch(self):
        (self.a / "notes.md").write_text("from A")

        def embed(batch):
            config.set_active_workspace(self.b)
            return [[1.0, 0.0] for _ in batch]

        with patch.object(kb, "_embed_once", embed):
            self.assertEqual(kb.build_index(), 1)
        self.assertFalse(kb_state.index_file(self.b).exists())
        self.assertEqual(kb._load(self.a)["records"][0]["chunk"], "from A")
        with patch.object(kb, "_embed_once", side_effect=OSError("模型不可用")):
            with self.assertRaises(OSError):
                kb.build_index(workspace=self.a)
        self.assertEqual(kb._load(self.a)["records"][0]["chunk"], "from A")

    def test_invalid_chunk_size_rejected(self):
        with self.assertRaises(ValueError):
            kb._chunk_text("abc", size=2, overlap=2)

    def test_custom_runner_does_not_inherit_parent_secrets(self):
        with patch.multiple(custom_factory, CUSTOM_TOOLS_DIR=self.home / "tools", CUSTOM_TOOLS_ENABLED=True):
            custom_factory.create_tool("check_env", "test", 'def run():\n import os\n return os.getenv("LLM_API_KEY", "absent")')
            with patch.dict(os.environ, LLM_API_KEY="test-marker"):
                self.assertEqual(custom_factory.execute_custom_tool("check_env", {}), "absent")


def call(tool, call_id, **kwargs):
    return {"type": "function", "id": call_id,
            "function": {"name": tool, "arguments": json.dumps(kwargs)}}


class Tasks(WorkspaceFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = [call("read_file", "read", path="a"), call("write_file", "one", path="a", content="1"),
                      call("write_file", "two", path="b", content="2")]

        async def model(state):
            first = not state["iterations"]
            msg = {"role": "assistant", "content": "" if first else "已结束",
                   "tool_calls": self.calls if first else []}
            return {"iterations": state["iterations"] + 1, "messages": [msg]}

        self.enterContext(patch.object(agent, "call_model", model))
        self.enterContext(patch.object(agent, "ensure_connected", AsyncMock()))
        self.tools = AsyncMock(return_value="ok")
        self.enterContext(patch.object(agent.MCP_CLIENT, "call_tool", self.tools))

    async def asyncTearDown(self):
        if agent.GRAPH:
            await agent.GRAPH.checkpointer.conn.close()

    async def test_deny_wins_after_permission_change(self):
        first = await agent.run_agent_graph(message="修改文件", perm="ask")
        self.assertTrue(first["need_approval"])
        await agent.run_agent_graph(deny=True, perm="auto")
        self.assertEqual([a.args[0] for a in self.tools.await_args_list], ["read_file"])

    async def test_partial_approval_replays_no_tool(self):
        first = await agent.run_agent_graph(message="修改文件")
        await agent.run_agent_graph(decisions={"two": True}, perm="auto",
                                    approval_id=first["action"]["approval_id"])
        self.assertEqual([a.args[1]["path"] for a in self.tools.await_args_list], ["a", "b"])
        with self.assertRaises(agent.TaskConflict):
            await agent.run_agent_graph(approve=True)

    async def test_rejects_stale_or_cross_project_decisions(self):
        await agent.run_agent_graph(message="修改文件")
        with self.assertRaises(agent.TaskConflict):
            await agent.run_agent_graph(approve=True, approval_id="old")
        config.set_active_workspace(self.b)
        with self.assertRaises(agent.TaskConflict):
            await agent.run_agent_graph(approve=True)
        self.tools.assert_not_awaited()

    async def test_auto_runs_only_builtins(self):
        result = await agent.run_agent_graph(message="修改文件", perm="auto")
        self.assertFalse(result.get("need_approval"))
        self.assertEqual(self.tools.await_count, 3)
        with patch.object(agent, "CUSTOM_TOOLS_ENABLED", True):
            self.calls = [call("create_tool", "custom", name="demo", code="def run(): return 1")]
            result = await agent.run_agent_graph(message="创建工具", perm="auto")
            self.assertTrue(result["need_approval"])
            self.assertEqual(self.tools.await_count, 3)

    async def test_partial_failure_is_not_reported_as_complete(self):
        self.tools.side_effect = ["ok", "ok", "Error: cannot write"]
        result = await agent.run_agent_graph(message="修改两个文件", perm="auto")
        self.assertTrue(result["incomplete"])
        self.assertIn("write_file b", result["reply"])
        self.assertNotIn("write_file a", result["reply"])
        self.assertEqual(self.tools.await_count, 3)

    def test_only_matching_retry_clears_failure(self):
        messages = [{"role": "user", "content": "修改文件"}]
        for text, result in [("old", "Error: write failed"), ("other", "ok"), ("old", "ok")]:
            tc = call("replace_in_file", "reused", path="a", old_text=text, new_text="new")
            messages.extend([{"role": "assistant", "tool_calls": [tc]},
                             {"role": "tool", "tool_call_id": "reused", "content": result}])
        self.assertEqual(agent._turn_audit(messages[:-2])["failed_changes"], ["replace_in_file a"])
        self.assertEqual(agent._turn_audit(messages)["failed_changes"], [])

    async def test_stream_decision_after_reopening_checkpoint(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            reg = await client.post("/api/auth/register", json={"username": "stream", "password": "test-only"})
            client.headers["Authorization"] = "Bearer " + reg.json()["token"]

            async def submit(**body):
                response = await client.post("/api/chat/stream", json={"session_id": "stream", **body})
                events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
                self.assertEqual(events[-1]["type"], "done", events[-1])
                return events[-1]

            first = await submit(message="修改文件")
            await agent.close_agent()
            done = await submit(approval_id=first["action"]["approval_id"], deny=True, perm="auto")
            self.assertIn("跳过 2 项", done["reply"])
            self.assertEqual([args.args[0] for args in self.tools.await_args_list], ["read_file"])

    async def test_changed_custom_tool_requires_new_approval(self):
        self.calls = [call("demo", "custom")]
        with patch.object(agent, "CUSTOM_TOOLS_ENABLED", True), \
                patch.multiple(custom_factory, CUSTOM_TOOLS_DIR=self.home / "tools", CUSTOM_TOOLS_ENABLED=True):
            custom_factory.create_tool("demo", "test", "def run(): return 1")
            result = await agent.run_agent_graph(message="test", perm="auto")
            self.assertTrue(result["need_approval"])
            custom_factory.create_tool("demo", "test", "def run(): return 2", overwrite=True)
            with self.assertRaises(agent.TaskConflict):
                await agent.run_agent_graph(approve=True)
            await agent.run_agent_graph(deny=True)
            self.tools.assert_not_awaited()

    async def test_same_session_cannot_run_twice(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def block(*args):
            started.set()
            await release.wait()
            return "ok"

        self.tools.side_effect = block
        first = asyncio.create_task(agent.run_agent_graph(message="test", perm="auto"))
        try:
            await asyncio.wait_for(started.wait(), 5)
            with self.assertRaises(agent.TaskConflict):
                await agent.run_agent_graph(message="second")
        finally:
            release.set()
            await first


class Integration(WorkspaceFixture, unittest.IsolatedAsyncioTestCase):
    async def test_background_rebuild_bound_to_account_and_workspace(self):
        (self.a / "notes.md").write_text("demo")
        entered, release = threading.Event(), threading.Event()

        def embed(batch):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("等待测试同步超时")
            return [[1.0, 0.0] for _ in batch]

        with patch.object(kb, "_embed_once", embed), config.workspace_scope(self.a, 2):
            client = agent.MCPToolClient()
            try:
                self.assertIn("已启动", await client.call_tool("rebuild_knowledge", {}))
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                self.assertIn("已有", await client.call_tool("rebuild_knowledge", {}))
                config.set_active_workspace(self.b)
            finally:
                release.set()
            for _ in range(100):
                if not kb_state.is_building(self.a):
                    break
                await asyncio.sleep(.02)
            self.assertEqual(kb_state.read_job(self.a)["status"], kb_state.DONE)
            self.assertIn("notes.md", kb.search_knowledge("demo"))
            self.assertFalse(kb_state.index_file(self.b).exists())
        self.assertFalse(kb_state.index_file(self.a).exists())

    async def test_local_http_defaults(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            self.assertEqual((await client.get("/")).status_code, 200)
            self.assertEqual((await client.get("/openapi.json")).json()["info"]["version"], __version__)
            self.assertEqual((await client.get("/", headers={"Host": "untrusted.example"})).status_code, 400)
            response = await client.post("/api/auth/register", headers={"Origin": "https://untrusted.example"})
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("access-control-allow-origin", response.headers)

    async def test_mcp_uses_request_workspace(self):
        client = agent.MCPToolClient()
        self.addAsyncCleanup(client.close)
        await client.connect()
        self.assertNotIn("create_tool", [t["function"]["name"] for t in client.openai_tools])

        async def write(ws, value):
            with config.workspace_scope(ws):
                return await client.call_tool("write_file", {"path": "sample", "content": value})

        await asyncio.gather(write(self.a, "a"), write(self.b, "b"))
        self.assertEqual((self.a / "sample").read_text(), "a")
        self.assertEqual((self.b / "sample").read_text(), "b")

    async def test_concurrent_appends_from_two_accounts(self):
        async def append(i):
            with config.workspace_scope(self.a, 1 + i % 2):
                await asyncio.to_thread(write_file, "log", str(i), append=True)

        await asyncio.gather(*(append(i) for i in range(32)))
        self.assertCountEqual((self.a / "log").read_text().splitlines(), map(str, range(32)))

    async def test_user_workspaces_delete_and_sync(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            self.assertEqual((await client.get("/api/files")).status_code, 401)
            users = []
            dirs = []
            for name, ws in (("alice", self.a), ("bob", self.b)):
                reg = await client.post("/api/auth/register", json={"username": name, "password": "test-only"})
                auth = {"Authorization": "Bearer " + reg.json()["token"]}
                users.append(auth)
                response = await client.post("/api/workspace/set", json={"path": str(ws)}, headers=auth)
                self.assertTrue(response.json()["ok"])
                groups = {str(self.a): [{"id": name}]}
                result = await client.post("/api/sessions/sync", json={"groups": groups}, headers=auth)
                dirs.append(result.json()["synced_dirs"][0])
            self.assertNotEqual(*dirs)
            for auth, ws in zip(users, [self.a, self.b]):
                response = await client.get("/api/workspace", headers=auth)
                self.assertEqual(response.json()["workspace"], str(ws))
            target = self.a / "test.md"
            target.write_text("original")
            stale = {**users[0], "X-Cedar-Workspace": quote(str(self.b))}
            self.assertEqual((await client.post("/api/delete", headers=stale, json={"path": target.name})).status_code, 409)
            response = await client.post("/api/delete", headers=users[0], json={"path": target.name})
            self.assertEqual(Path(response.json()["backup_path"]).read_text(), "original")
            self.assertFalse(target.exists())
            self.assertEqual((await client.post("/api/delete", headers=users[0], json={"path": "."})).status_code, 400)
