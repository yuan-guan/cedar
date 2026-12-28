"""离线测试共享的导入环境、工作区和模型工具调用。"""
import atexit
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

# 导入模块时也会初始化 SQLite。测试进程不能接触用户的数据库和本地工具。
_import_home = tempfile.TemporaryDirectory()
atexit.register(_import_home.cleanup)

with patch.dict(os.environ, CEDAR_HOME=_import_home.name, CEDAR_CUSTOM_TOOLS="false",
                TRACE_AUTH_DB=str(Path(_import_home.name) / "auth.sqlite")):
    from backend import agent, auth_store, config
    from backend.agent_runtime import graph
    from backend.main import app
    from backend.tools import delete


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
            WORKSPACE_STATE_FILE=self.home / "workspace_state", AGENT_WORKSPACE=self.a, CUSTOM_TOOLS_ENABLED=False,
        ))
        self.enterContext(patch.object(delete, "TRASH_DIR", self.home / "trash"))
        self.enterContext(patch.object(auth_store, "DB_PATH", self.home / "auth.sqlite"))
        auth_store.init_db()
        self.enterContext(patch.multiple(graph, CHECKPOINT_DB=self.home / "checkpoints.sqlite", GRAPH=None))
        self.enterContext(patch.object(agent, "LLM_API_KEY", "test"))
        config.set_active_workspace(self.a)


def call(tool, call_id, **kwargs):
    return {"type": "function", "id": call_id,
            "function": {"name": tool, "arguments": json.dumps(kwargs)}}
