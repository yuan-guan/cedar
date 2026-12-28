"""插件注册、审批与可选的真实 Docker 隔离测试。"""
import json
import os
import subprocess
import unittest
from unittest.mock import patch

from tests.support import WorkspaceFixture, agent, call, config, graph
from backend.agent_runtime.verification import _turn_audit
from backend.tools import custom_factory as plugins, plugin_sandbox as sandbox
from backend.tools.plugin_spec import RESERVED_TOOL_NAMES
from backend.tools.read import read_file


class PluginFixture(WorkspaceFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(config, "CUSTOM_TOOLS_ENABLED", True))
        self.enterContext(patch.dict(os.environ, CEDAR_CUSTOM_TOOLS="true", CEDAR_MANAGED_MCP="0"))
        self.code = "def run(value: int, *, label: str): return label * value"


class Registry(PluginFixture, unittest.TestCase):
    def test_scoped_lifecycle(self):
        first = plugins.create_tool("example", "A", self.code)
        self.assertEqual(first["parameters"]["required"], ["value", "label"])
        self.assertEqual(first["permissions"], {"read": [], "network": False})
        for workspace, user in [(self.b, 1), (self.a, 2)]:
            with config.workspace_scope(workspace, user):
                self.assertEqual(plugins.list_custom_manifests(), [])
                plugins.create_tool("example", "B", "def run(): pass")
        self.assertEqual(plugins.load_manifest("example"), first)
        with self.assertRaises(ValueError):
            plugins.create_tool("example", "A", self.code, overwrite=True, version="1.0.0")
        plugins.manage_plugin("disable", "example")
        self.assertFalse(plugins.custom_tool_names())
        new = plugins.create_tool("example", "A", self.code, overwrite=True)
        self.assertEqual(new["version"], "1.0.1")
        self.assertIsNone(plugins.load_manifest("example"))
        plugins.manage_plugin("enable", "example")
        self.assertEqual(plugins.custom_tool_names(), {"example"})
        plugins.manage_plugin("remove", "example")
        self.assertIsNone(plugins.load_manifest("example"))
        with config.workspace_scope(self.b, 1):
            self.assertEqual(plugins.load_manifest("example")["description"], "B")

    def test_invalid_manifest_or_arguments_fail_closed(self):
        for name in RESERVED_TOOL_NAMES | {"../example", "Not_OK"}:
            with self.subTest(name=name), self.assertRaises(ValueError):
                plugins.create_tool(name, "test", self.code)
        for permissions in ({"read": ["/root"]}, {"read": ["a/../b"]}, {"read": "a"},
                            {"network": True}, {"write": ["a"]}):
            with self.assertRaises(ValueError):
                plugins.create_tool("example", "test", self.code, permissions=permissions)
        data = plugins.create_tool("example", "A", self.code)
        with patch.object(plugins, "run_isolated") as run:
            for args in ({}, {"value": False, "label": "x"}, {"value": 2, "label": "x", "other": 1}):
                self.assertTrue(plugins.execute_custom_tool("example", args).startswith("Error:"))
            run.assert_not_called()
        data["entry"] = "other"
        plugins.manifest_path("example").write_text(json.dumps(data))
        self.assertFalse(plugins.custom_tool_names())

    def test_no_directory_symlink_hardlink_or_oversize_input(self):
        (self.b / "secret").write_text("secret")
        (self.a / "link").symlink_to(self.b)
        (self.a / "hard").hardlink_to(self.b / "secret")
        (self.a / "big").write_bytes(b"x" * (sandbox.MAX_INPUT + 1))
        for rel in ["link/secret", "hard", "big", "link"]:
            with self.subTest(rel=rel), self.assertRaises((OSError, ValueError)):
                sandbox.snapshots({"read": [rel]})

    def test_no_docker_no_host_execution(self):
        plugins.create_tool("example", "test", "def run(): return 'unexpected'")
        with patch.object(sandbox.shutil, "which", return_value=None), patch.object(subprocess, "Popen") as popen:
            self.assertIn("已阻止执行", plugins.execute_custom_tool("example", {}))
            popen.assert_not_called()

    def test_reject_remote_engine_before_copying_files(self):
        data = plugins.create_tool("example", "test", self.code)
        with patch.object(sandbox.shutil, "which", return_value="docker"), \
                patch.object(sandbox, "_control", return_value="tcp://remote:2376"), \
                patch.object(sandbox, "snapshots") as snapshots:
            with self.assertRaisesRegex(RuntimeError, "本地 Docker"):
                sandbox.run_isolated(data, {})
            snapshots.assert_not_called()

    def test_plugin_is_not_proof_of_a_host_change(self):
        plugins.create_tool("example", "test", self.code)
        messages = [{"role": "user", "content": "删除文件"},
                    {"role": "assistant", "tool_calls": [call("example", "invoke")]},
                    {"role": "tool", "tool_call_id": "invoke", "content": "目标不存在"}]
        audit = _turn_audit(messages)
        self.assertEqual(audit["mutating_ok"], 0)
        self.assertFalse(audit["target_missing_seen"])

    def test_migrate_legacy_requires_explicit_enable(self):
        with patch.object(config, "PROJECT_ROOT", self.home):
            path = self.home / "backend/custom_tools/example.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"name": "example", "code": self.code, "description": "legacy"}))
            self.assertFalse(plugins.custom_tool_names())
            data = plugins.manage_plugin("import-legacy", "example")
            self.assertFalse(data["enabled"])
            self.assertTrue(path.exists())
            self.assertFalse(plugins.custom_tool_names())
            with self.assertRaises(ValueError):
                plugins.manage_plugin("import-legacy", "example")
            self.assertEqual(plugins.manage_plugin("enable", "example")["permissions"]["read"], [])


@unittest.skipUnless(os.getenv("CEDAR_TEST_DOCKER") == "1", "真实隔离验收需设置 CEDAR_TEST_DOCKER=1")
class DockerIsolation(PluginFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.a / "allowed").write_text("hello")
        (self.a / "secret").write_text("private")
        self.before = self.containers()

    def containers(self):
        return set(subprocess.check_output(["docker", "ps", "-aq", "--filter", "name=cedar-plugin-"],
                                           text=True).splitlines())

    def tearDown(self):
        self.assertEqual(self.containers() - self.before, set())
        self.assertIn("hello", str(read_file("allowed")))

    def run_plugin(self, body, timeout=8):
        code = "def run():\n" + "\n".join("    " + line for line in body.splitlines())
        plugins.create_tool("example", "test", code, permissions={"read": ["allowed"]}, timeout=timeout)
        return plugins.execute_custom_tool("example", {})

    def test_file_copy_only_and_environment(self):
        with patch.dict(os.environ, LLM_API_KEY="test-marker"):
            result = self.run_plugin(f"""
import os
original = safe_path("allowed").read_text()
safe_path("allowed").write_text("changed")
assert not (WORKSPACE / "secret").exists()
assert not os.path.exists({str(self.a / 'secret')!r})
assert "LLM_API_KEY" not in os.environ
assert os.getuid() == 65534
return original""")
        self.assertEqual(result, "hello")

    def test_external_network_denied(self):
        result = self.run_plugin("""
import socket, errno
try:
    socket.create_connection(("192.0.2.1", 80), timeout=1)
except OSError as exc:
    if exc.errno in (errno.ENETUNREACH, errno.EPERM, errno.EACCES):
        return "blocked"
return "not blocked" """)
        self.assertEqual(result, "blocked")

    def test_file_denied(self):
        self.assertIn("FileNotFoundError", self.run_plugin("return open('secret').read()"))

    def test_exit(self):
        self.assertIn("exit=19", self.run_plugin("import os; os._exit(19)"))

    def test_timeout_kills_children(self):
        self.assertIn("超时", self.run_plugin("import os, time; os.fork(); time.sleep(90)", timeout=2))

    def test_output_limit(self):
        self.assertIn("输出超过", self.run_plugin("return 'x' * 300000"))


class PluginChat(PluginFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.args = dict(name="example", description="读取获准文件", permissions={"read": ["allowed"]},
                         code="def run(prefix: str): return prefix + safe_path('allowed').read_text()")
        self.calls = [call("create_tool", "install", **self.args), call("example", "invoke", prefix="ok:")]

        async def model(state):
            index = state["iterations"]
            message = {"role": "assistant", "content": "", "tool_calls": self.calls[index:index + 1]}
            if not message["tool_calls"]:
                message["content"] = state["messages"][-1]["content"]
            return {"iterations": index + 1, "messages": [message]}

        self.enterContext(patch.object(graph, "call_model", model))
        self.addAsyncCleanup(agent.close_agent)
        (self.a / "allowed").write_text("hello")

    async def install(self):
        result = await agent.run_agent_graph(message="检查内容", perm="auto")
        create = result["action"]["writes"][0]
        self.assertEqual(create["plugin_version"], "1.0.0")
        self.assertEqual(create["parameters"]["required"], ["prefix"])
        self.assertEqual(create["permissions"], {"read": ["allowed"], "network": False})
        result = await agent.run_agent_graph(approve=True, approval_id=result["action"]["approval_id"])
        self.assertTrue(result.get("need_approval"), result)
        invoke = result["action"]["writes"][0]
        self.assertEqual(invoke["code"], self.args["code"])
        self.assertEqual(invoke["permissions"], create["permissions"])
        self.assertEqual(json.loads(invoke["content"]), {"prefix": "ok:"})
        return result["action"]

    async def test_scoped_discovery_and_permissions_rechecked(self):
        action = await self.install()
        client = agent.MCP_CLIENT

        def names():
            return {entry["function"]["name"] for entry in client.tools_for_workspace()}

        self.assertIn("example", names())
        self.assertNotIn("cedar_run_plugin", names())
        for ws, user in [(self.a, 2), (self.b, 1)]:
            with config.workspace_scope(ws, user):
                self.assertNotIn("example", names())
                self.assertIn("Error:", await client.call_tool("example", {"prefix": "ok:"},
                                                               version=action["writes"][0]["version"]))
        path = plugins.manifest_path("example")
        current = json.loads(path.read_text())
        current["permissions"]["read"] = []
        path.write_text(json.dumps(current))
        with self.assertRaises(agent.TaskConflict):
            await agent.run_agent_graph(approve=True)
        rejected = await client.call_tool("example", {"prefix": "ok:"}, version=action["writes"][0]["version"])
        self.assertIn("审批时不一致", rejected)
        await agent.run_agent_graph(deny=True)

    async def test_version_and_reenable_invalidate_approval(self):
        action = await self.install()
        path = plugins.manifest_path("example")
        original = json.loads(path.read_text())
        path.write_text(json.dumps(dict(original, version="1.0.1")))
        with self.assertRaises(agent.TaskConflict):
            await agent.run_agent_graph(approve=True)
        path.write_text(json.dumps(original))
        plugins.manage_plugin("disable", "example")
        plugins.manage_plugin("enable", "example")
        with self.assertRaises(agent.TaskConflict):
            await agent.run_agent_graph(approve=True, approval_id=action["approval_id"])
        await agent.run_agent_graph(deny=True)

    async def test_upgrade_rechecked_before_install(self):
        self.calls = self.calls[:1]
        await agent.run_agent_graph(message="检查内容")
        plugins.create_tool(**self.args)
        with self.assertRaises(agent.TaskConflict):
            await agent.run_agent_graph(approve=True)
        await agent.run_agent_graph(deny=True)

    @unittest.skipUnless(os.getenv("CEDAR_TEST_DOCKER") == "1", "真实审批执行需 Docker")
    async def test_approved_execution(self):
        action = await self.install()
        result = await agent.run_agent_graph(approve=True, approval_id=action["approval_id"])
        self.assertEqual(result["reply"], "ok:hello", result)
        self.assertEqual([i["status"] for i in result["plan"]["items"]], ["succeeded", "succeeded"])
