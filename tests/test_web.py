"""访问控制和手机审批页。"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import Settings
from app.web import auth


@pytest.fixture
def make_client(monkeypatch):
    def build(token="secret-token", client_host="127.0.0.1"):
        monkeypatch.setattr(auth, "get_settings", lambda: Settings(app_access_token=token))
        app = FastAPI()
        app.add_middleware(auth.AccessMiddleware)

        @app.get("/api/thing")
        def thing():
            return {"ok": True}

        @app.get("/m")
        def page():
            return {"page": True}

        @app.get("/m/login")
        def form():
            return auth.login_page()

        @app.post("/m/login")
        def login(token: str = ""):
            return auth.login_response(token)

        return TestClient(app, client=(client_host, 50000), follow_redirects=False)

    return build


def test_local_access_needs_no_token(make_client):
    assert make_client().get("/api/thing").status_code == 200


def test_remote_access_is_refused_without_token(make_client):
    client = make_client(client_host="192.168.1.20")
    assert client.get("/api/thing").status_code == 401
    assert client.get("/m").status_code == 303 and client.get("/m").headers["location"] == "/m/login"
    assert client.get("/m/login").status_code == 200  # 登录页本身要能打开


def test_tunnelled_request_from_loopback_is_treated_as_remote(make_client):
    client = make_client()  # 内网穿透把请求转到本机，来源是 127.0.0.1，但带转发头
    assert client.get("/api/thing", headers={"X-Forwarded-For": "1.2.3.4"}).status_code == 401
    assert client.get("/api/thing", headers={"CF-Connecting-IP": "1.2.3.4"}).status_code == 401


def test_login_sets_cookie_and_grants_access(make_client):
    client = make_client(client_host="192.168.1.20")
    assert client.post("/m/login", params={"token": "wrong"}).status_code == 401
    response = client.post("/m/login", params={"token": "secret-token"})
    assert response.status_code == 303 and auth.COOKIE in response.cookies
    client.cookies.set(auth.COOKIE, response.cookies[auth.COOKIE])
    assert client.get("/api/thing").status_code == 200
    assert client.get("/api/thing", headers={"X-Forwarded-For": "1.2.3.4"}).status_code == 200


def test_remote_access_is_blocked_entirely_when_no_token_is_configured(make_client):
    client = make_client(token="", client_host="192.168.1.20")
    assert client.get("/api/thing").status_code == 403
    assert client.post("/m/login", params={"token": ""}).status_code == 401  # 空口令不能登录
