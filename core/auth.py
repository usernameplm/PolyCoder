# core/auth.py
"""HTTP API 访问控制依赖（供 main.py 与 persistence/api.py 共享，避免循环导入）。"""
import os
import secrets

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from core.config import settings

_security = HTTPBearer(auto_error=False)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


async def require_auth(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_security),
):
    """
    非本机暴露时强制校验 Bearer Token；
    显式设置 REQUIRE_AUTH=true 时本机也强制校验；
    本地开发默认本机回环放行（或设 REQUIRE_AUTH=false 关闭）。
    """
    env_flag = os.getenv("REQUIRE_AUTH")
    client_host = request.client.host if request.client else ""
    is_loopback = client_host in _LOOPBACK_HOSTS

    if env_flag is not None:
        must_auth = env_flag.strip().lower() != "false"
        explicitly_enabled = env_flag.strip().lower() == "true"
    else:
        must_auth = settings.require_auth or not is_loopback
        explicitly_enabled = settings.require_auth

    if not must_auth:
        return None

    env_token = os.getenv("API_TOKEN")
    expected = env_token if env_token is not None else settings.api_token
    if not expected:
        if explicitly_enabled:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="服务端未配置 API_TOKEN",
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未授权：非本机访问必须配置并携带 Bearer Token",
        )

    if not credentials or not secrets.compare_digest(credentials.credentials, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未授权",
        )
    return credentials
