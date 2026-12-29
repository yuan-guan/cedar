"""核对公开的请求方法、媒体类型和工具签名，允许向后兼容的扩展。"""
import unittest

from tests.support import app
from backend import __version__
from backend.mcpsvc.server import mcp


class PublicContract(unittest.IsolatedAsyncioTestCase):
    def test_http_contract(self):
        spec = app.openapi()
        self.assertEqual(spec["info"]["version"], __version__)
        endpoints = {
            "get": "auth/me workspace sessions/projects files kb/progress git/status",
            "post": ("auth/register auth/login auth/logout workspace/set workspace/pick sessions/sync "
                     "read write delete list kb/rebuild git/diff git/init chat chat/stream"),
        }
        for method, routes in endpoints.items():
            for route in routes.split():
                with self.subTest(route=route):
                    operation = spec["paths"]["/api/" + route][method]
                    media = operation["responses"]["200"]["content"]
                    if route == "chat/stream":
                        self.assertIn("text/event-stream", media)
                        self.assertNotIn("application/json", media)
                    else:
                        self.assertIn("application/json", media)
        chat = spec["components"]["schemas"]["ChatRequest"]
        self.assertFalse(chat.get("required"))
        self.assertTrue({"message", "session_id", "perm", "workspace", "approval_id", "approve",
                         "deny", "decisions", "retry_id"} <= chat["properties"].keys())

    async def test_builtin_mcp_arguments(self):
        tools = {tool.name: tool.input_schema for tool in await mcp.list_tools()}
        # 描述已有调用者依赖的必填参数和可选参数默认值。
        expected = {
            "read_file": ("path", dict(offset=1, limit=0)),
            "write_file": ("path content", dict(append=False)),
            "create_directory": ("path", {}),
            "list_directory": ("", dict(path="")),
            "search_knowledge": ("query", dict(top_k=5)),
            "rebuild_knowledge": ("", {}),
            "grep_search": ("pattern", dict(path="", include="", ignore_case=False,
                                            context_lines=1, max_results=60)),
            "file_info": ("path", {}),
            "git_status": ("", dict(path="")),
            "git_diff": ("", dict(path="", staged=False, file="")),
            "replace_in_file": ("path old_text new_text", dict(replace_all=False)),
            "move_file": ("src dst", dict(overwrite=False)),
            "delete_file": ("path", {}),
        }
        for name, (required, defaults) in expected.items():
            with self.subTest(name=name):
                schema = tools[name]
                self.assertEqual(set(schema.get("required", [])), set(required.split()))
                for arg, default in defaults.items():
                    field = schema["properties"][arg]
                    self.assertIs(type(field["default"]), type(default))
                    self.assertEqual(field["default"], default)
