"""访问控制。

本机直接访问（127.0.0.1，且没有经过任何转发）不需要口令。
其他来源（局域网、内网穿透、反向代理）必须带口令；没有配置口令时一律拒绝。
内网穿透工具把请求转到本机时，来源地址也是 127.0.0.1，所以只要带有转发头就按外部来源处理。
"""
from __future__ import annotations

import hmac

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.config import get_settings

COOKIE = "ecm_access"
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}
FORWARD_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded", "cf-connecting-ip", "cf-ray", "tailscale-user-login", "ngrok-skip-browser-warning")
OPEN_PATHS = ("/m/login",)

LOGIN_PAGE = """<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录</title><body style="font-family:system-ui,sans-serif;max-width:360px;margin:18vh auto;padding:0 20px">
<h2 style="font-weight:600">跨境电商自动化</h2><p style="color:#666">{message}</p>
<form method="post" action="/m/login"><input type="password" name="token" placeholder="访问口令" autofocus
style="width:100%;box-sizing:border-box;padding:12px;font-size:16px;border:1px solid #bbb;border-radius:8px">
<button style="width:100%;margin-top:12px;padding:12px;font-size:16px;border:0;border-radius:8px;background:#1f5fbf;color:#fff">进入</button></form></body></html>"""


def is_local(request: Request) -> bool:
    host = request.client.host if request.client else ""
    return host in LOCAL_HOSTS and not any(h in request.headers for h in FORWARD_HEADERS)


def token_ok(candidate: str | None) -> bool:
    token = get_settings().app_access_token
    return bool(token) and bool(candidate) and hmac.compare_digest(candidate.encode(), token.encode())


class AccessMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if is_local(request) or path in OPEN_PATHS:
            return await call_next(request)
        if not get_settings().app_access_token:
            return JSONResponse({"detail": "没有配置访问口令（APP_ACCESS_TOKEN），拒绝外部访问"}, status_code=403)
        if token_ok(request.cookies.get(COOKIE)) or token_ok(request.headers.get("x-access-token")):
            return await call_next(request)
        if path.startswith("/m"):
            return RedirectResponse("/m/login", status_code=303)
        return JSONResponse({"detail": "需要访问口令"}, status_code=401)


def login_page(message: str = "请输入访问口令。") -> HTMLResponse:
    return HTMLResponse(LOGIN_PAGE.format(message=message))


def login_response(token: str) -> HTMLResponse | RedirectResponse:
    if not token_ok(token):
        return HTMLResponse(LOGIN_PAGE.format(message="口令不对，请重试。"), status_code=401)
    response = RedirectResponse("/m", status_code=303)
    response.set_cookie(COOKIE, token, max_age=365 * 86400, httponly=True, samesite="lax")
    return response
