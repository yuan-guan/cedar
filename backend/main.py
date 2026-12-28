import asyncio
import sys
from pathlib import Path

# 确保 backend 模块能被找到
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.api import auth as auth_api, chat, delete as delete_api, files as files_api, kb as kb_api, git as git_api, list as list_api, read, write, workspace as workspace_api
from backend.agent import MCP_CLIENT
from backend.auth_store import resolve_token

app = FastAPI(title="Cedar", version="1.1.0")

# CORS 允许，前端与后端同端口，这里仅作兼容
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 业务接口登录鉴权：除登录/注册与静态页面外，所有 /api/* 均需 Bearer Token
AUTH_EXEMPT_PATHS = {"/api/auth/login", "/api/auth/register"}


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or not path.startswith("/api/") or path in AUTH_EXEMPT_PATHS:
        return await call_next(request)

    authz = request.headers.get("authorization", "")
    token = authz[7:].strip() if authz.lower().startswith("bearer ") else ""
    user = await asyncio.to_thread(resolve_token, token)
    if not user:
        return JSONResponse(
            status_code=401,
            content={"ok": False, "detail": "请先登录", "code": "AUTH_REQUIRED"},
            headers={"WWW-Authenticate": "Bearer", "Access-Control-Allow-Origin": "*"},
        )
    request.state.user = user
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


@app.on_event("shutdown")
async def _shutdown():
    # 优雅关闭 MCP 子进程连接
    await MCP_CLIENT.close()


if __name__ == "__main__":
    import uvicorn

    # MCP 服务端由 agent 在首次需要时以 stdio 子进程方式拉起，
    # 因此这里只需启动 FastAPI 即可。
    uvicorn.run(app, host="0.0.0.0", port=3200)
