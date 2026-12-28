import asyncio
import sys
from pathlib import Path
from contextlib import asynccontextmanager
from urllib.parse import unquote

# 确保 backend 模块能被找到
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi import FastAPI, Request
from starlette.middleware.trustedhost import TrustedHostMiddleware
from backend import __version__
from backend.config import workspace_available, workspace_scope
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.api import auth as auth_api, chat, delete as delete_api, files as files_api, kb as kb_api, git as git_api, list as list_api, read, write, workspace as workspace_api
from backend.agent import close_agent
from backend.auth_store import resolve_token


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        yield
    finally:
        await close_agent()


app = FastAPI(title="Cedar", version=__version__, lifespan=lifespan)

# 网页和接口同源，仅接受本机主机名。
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]"])

# 业务接口登录鉴权：除登录/注册与静态页面外，所有 /api/* 均需 Bearer Token
AUTH_EXEMPT_PATHS = {"/api/auth/login", "/api/auth/register"}


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    path = request.url.path
    origin = request.headers.get("origin")
    if path.startswith("/api/") and origin and origin != f"{request.url.scheme}://{request.headers.get('host')}":
        return JSONResponse(status_code=403, content={"detail": "仅支持同源访问"})
    if request.method == "OPTIONS" or not path.startswith("/api/") or path in AUTH_EXEMPT_PATHS:
        return await call_next(request)

    authz = request.headers.get("authorization", "")
    token = authz[7:].strip() if authz.lower().startswith("bearer ") else ""
    user = await asyncio.to_thread(resolve_token, token)
    if not user:
        return JSONResponse(
            status_code=401,
            content={"ok": False, "detail": "请先登录", "code": "AUTH_REQUIRED"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    request.state.user = user
    with workspace_scope(user_id=user["id"]) as ws:
        expected = request.headers.get("X-Cedar-Workspace")
        if expected and unquote(expected) != str(ws):
            return JSONResponse(status_code=409, content={"detail": "工作目录已切换，请刷新后重试"})
        if not path.startswith(("/api/workspace", "/api/auth/", "/api/sessions/")) and not workspace_available(ws):
            return JSONResponse(status_code=409, content={"detail": "工作目录不可用，请重新选择"})
        return await call_next(request)


# API 层
app.include_router(auth_api.router)
app.include_router(read.router)
app.include_router(write.router)
app.include_router(chat.router)
app.include_router(list_api.router)
app.include_router(files_api.router)
app.include_router(delete_api.router)
app.include_router(workspace_api.router)
app.include_router(kb_api.router)
app.include_router(git_api.router)

# 前端静态文件挂载在同一端口 3200
frontend_dir = PROJECT_ROOT / "frontend"
app.mount("/", StaticFiles(directory=str(frontend_dir), html=True), name="frontend")


if __name__ == "__main__":
    import uvicorn

    # MCP 服务端由 agent 在首次需要时以 stdio 子进程方式拉起，
    # 因此这里只需启动 FastAPI 即可。
    uvicorn.run(app, host="127.0.0.1", port=3200)
