"""同一工作区的内置文件变更串行执行，覆盖从读取原文到原子替换的整个过程。"""
from functools import wraps
from threading import Lock

from backend import config

try:
    import fcntl
except ImportError:
    fcntl = None
    _local_lock = Lock()


def workspace_mutation(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        selected = config.get_active_workspace()
        with config.workspace_scope(selected) as workspace:
            if not config.workspace_available(workspace):
                raise ValueError("工作目录不可用，请重新选择")
            if fcntl is None:
                with _local_lock:
                    return fn(*args, **kwargs)
            # HTTP 和 MCP 分属不同进程。锁不能放在会被原子替换的目标文件上，
            # 也不能按账号分开，否则选中同一目录的两个账号仍会互相覆盖。
            locks = config.CEDAR_HOME / "locks"
            locks.mkdir(parents=True, exist_ok=True)
            path = locks / (config.encode_project_dirname(workspace) + ".lock")
            with path.open("a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                return fn(*args, **kwargs)

    return wrapped
