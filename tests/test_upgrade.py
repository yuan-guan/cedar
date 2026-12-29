"""在独立进程间交接数据。可指定旧版源码和对应虚拟环境，默认演练本版重启。"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORIGINAL = "本地访问 http://localhost:3000\n示例服务 http://localhost:4000\n".encode()
UPDATED = ORIGINAL.replace(b"3000", b"3200")


class UpgradeTest(unittest.TestCase):
    def test_backup_upgrade_and_rollback(self):
        previous = Path(os.environ.get("CEDAR_UPGRADE_FROM", ROOT)).resolve()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project, home, backup = root / "项目", root / "home", root / "backup"
            project.mkdir()
            readme = project / "README.md"
            readme.write_bytes(ORIGINAL)
            (project / "server.conf").write_bytes(b"PORT=3200\n")

            def probe(source, phase, *, fail=False):
                python = source / ".venv/bin/python"
                env = dict(os.environ, CEDAR_HOME=str(home), TRACE_AUTH_DB=str(home / "auth.sqlite"),
                           AGENT_WORKSPACE=str(project), CEDAR_CUSTOM_TOOLS="true",
                           PYTHON_DOTENV_DISABLED="1", LLM_API_KEY="offline", EMBEDDING_MODEL="offline",
                           PYTHONPATH=str(source), PYTHONUTF8="1")
                proc = subprocess.run(
                    [str(python) if python.exists() else sys.executable,
                     str(ROOT / "tests/upgrade_probe.py"), phase, str(root)],
                    cwd=source, env=env, capture_output=True, text=True, timeout=60,
                )
                if fail:
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("sqlite3.DatabaseError", proc.stderr)
                else:
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            probe(previous, "prepare")
            self.assertEqual(readme.read_bytes(), ORIGINAL)
            shutil.copytree(home, backup)
            shutil.copy2(readme, root / "original.md")

            # 模拟迁移中断留下损坏的数据库。保留失败现场，从停机副本重试。
            (home / "auth.sqlite").write_bytes(b"incomplete database copy")
            probe(ROOT, "resume", fail=True)
            home.rename(root / "failed")
            shutil.copytree(backup, home)
            probe(ROOT, "resume")
            self.assertEqual(readme.read_bytes(), UPDATED)
            self.assertEqual((project / "server.conf").read_bytes(), b"PORT=3200\n")

            # 应用数据和工作区文件分别回滚。旧版也应能读取原审批并安全拒绝。
            home.rename(root / "upgraded")
            shutil.copytree(backup, home)
            readme.rename(root / "updated.md")
            shutil.copy2(root / "original.md", readme)
            probe(previous, "rollback")
            self.assertEqual(readme.read_bytes(), ORIGINAL)
