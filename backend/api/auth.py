"""注册 / 登录 / 当前用户 / 退出登录接口。"""

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from backend.auth_store import (
    create_user,
    issue_token,
    revoke_token,
    validate_credentials,
    verify_user,
)

router = APIRouter()


class AuthPayload(BaseModel):
    username: str = ""
    password: str = ""


@router.post("/api/auth/register")
def api_register(req: AuthPayload):
    username, err = validate_credentials(req.username, req.password)
    if err:
        raise HTTPException(status_code=400, detail=err)
    user = create_user(username, req.password)
    if not user:
        raise HTTPException(status_code=409, detail="该用户名已被注册，请直接登录或换一个名字")
    token = issue_token(user["id"])
    return {"ok": True, "token": token, "user": user}


@router.post("/api/auth/login")
def api_login(req: AuthPayload):
    username = (req.username or "").strip()
    if not username or not req.password:
        raise HTTPException(status_code=400, detail="请输入用户名和密码")
    user = verify_user(username, req.password)
    if not user:
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    token = issue_token(user["id"])
    return {"ok": True, "token": token, "user": user}


@router.get("/api/auth/me")
def api_me(request: Request):
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="请先登录")
    return {"ok": True, "user": user}


@router.post("/api/auth/logout")
def api_logout(request: Request):
    authz = request.headers.get("authorization", "")
    token = authz[7:].strip() if authz.lower().startswith("bearer ") else ""
    revoke_token(token)
    return {"ok": True}
