"""自定义工具隔离子进程运行器（由 MCP server 调用，每次执行一个独立进程）。

stdin 接收 JSON 参数对象；真正结果以最后一行 stdout JSON {"ok": ...} 输出。
自定义代码执行期间自身的 print 输出会被捕获到独立缓冲，不污染协议输出。
"""

import contextlib
import io
import json
import sys
import traceback
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.config import ensure_within_workspace  # noqa: E402


def main():
    manifest_file = Path(sys.argv[1])
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    raw_args = sys.stdin.read() or "{}"
    kwargs = json.loads(raw_args)
    ws = Path(manifest.get("workspace_override") or __import__("os").environ.get("CEDAR_WORKSPACE") or Path.cwd()).resolve()

    def safe_path(rel: str | Path = ".") -> Path:
        return ensure_within_workspace(ws / str(rel))

    namespace = {
        "__name__": "cedar_custom_tool",
        "WORKSPACE": ws,
        "safe_path": safe_path,
        "PROJECT_ROOT": PROJECT_ROOT,
    }

    buf_out, buf_err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            exec(compile(manifest["code"], f"<custom_tool:{manifest['name']}>", "exec"), namespace)
        entry = manifest.get("entry") or "run"
        fn = namespace.get(entry)
        if not callable(fn):
            # 兜底找最后定义的可调用函数
            funcs = [v for k, v in namespace.items() if callable(v) and not k.startswith("_") and k not in ("safe_path",)]
            fn = funcs[-1] if funcs else None
        if not callable(fn):
            raise RuntimeError(f"未找到可调用的入口函数 '{entry}'")
        import inspect
        sig = inspect.signature(fn)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if has_varkw:
            call_kwargs = dict(kwargs)
        else:
            accepted = set(sig.parameters.keys())
            extra_keys = [k for k in kwargs.keys() if k not in accepted]
            if extra_keys:
                print(f"[runner] 忽略未在函数签名中声明的额外参数: {extra_keys}")
            call_kwargs = {k: v for k, v in kwargs.items() if k in accepted}
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            result = fn(**call_kwargs)
        out = {"ok": True, "result": result, "stdout": buf_out.getvalue()[-4000:]}
    except Exception as e:
        out = {
            "ok": False,
            "error": f"{type(e).__name__}: {e}",
            "traceback": traceback.format_exc()[-2000:],
            "stdout": (buf_out.getvalue() + buf_err.getvalue())[-4000:],
        }

    sys.__stdout__.write(json.dumps(out, ensure_ascii=False, default=str) + "\n")
    sys.__stdout__.flush()


if __name__ == "__main__":
    main()
