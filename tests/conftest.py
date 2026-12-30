import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app import models  # noqa: F401
from app.notify import wecom


@pytest.fixture(autouse=True)
def notifications(monkeypatch):
    """测试里不真的发企业微信，只记录下来。"""
    sent = []
    monkeypatch.setattr(wecom, "send_text", lambda text, platform=None: sent.append((platform, text)) or True)
    return sent


@pytest.fixture
def session_factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def session(session_factory):
    with session_factory() as s:
        yield s


class FakeLLM:
    """按顺序返回预设回复；dict 会被序列化成 JSON。记录每次收到的对话。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def chat(self, messages, *, json_mode=False):
        self.calls.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply, ensure_ascii=False) if isinstance(reply, dict) else reply


@pytest.fixture
def fake_llm():
    return FakeLLM


@pytest.fixture
def simulated_fulfillment(monkeypatch):
    """只有模拟履约测试启用自动化。配置测试直接检查示例文件。"""
    from app import pricing
    load = pricing.load_site

    def enabled(*args, **kwargs):
        config = load(*args, **kwargs)
        config["fulfillment"].update(auto_purchase_enabled=True, auto_apply_waybill=True, auto_push_forwarder=True)
        return config

    monkeypatch.setattr(pricing, "load_site", enabled)
