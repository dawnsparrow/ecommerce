"""不联网的适配层测试：签名、请求构造、错误处理、工作流改写。"""
import json

import httpx
import pytest

from app.channels.miaoshou.client import MiaoshouClient, MiaoshouError, make_sign
from app.channels.miaoshou.shops import sync_shops
from app.llm import comfyui
from app.llm.deepseek import LLMError, parse_json
from app.models import Shop


def test_sign_matches_independent_reference():
    # 参考值由 openssl 独立算出：HMAC-SHA256(key="secret", "secret/open/v1/x1700000000key{"a":1}secret")
    expected = "0b66e88b66b8a93326c1b4662dd9a9df9f150d7fb8688aa9fa296567d175be05"
    assert make_sign("secret", "/open/v1/x", 1700000000, "key", '{"a":1}') == expected


def make_client(handler):
    client = MiaoshouClient(app_key="key", app_secret="secret", sub_account_id="")
    client._http = httpx.Client(base_url="https://example.invalid", transport=httpx.MockTransport(handler))
    return client


def test_call_signs_exactly_the_bytes_it_sends():
    seen = {}

    def handler(request: httpx.Request):
        seen["body"] = request.content.decode()
        seen["headers"] = request.headers
        return httpx.Response(200, json={"result": "success", "code": "success", "data": {"shopList": [{"shopId": 1}]}})

    shops = make_client(handler).get_shop_list("shopee", "TW")
    assert shops == [{"shopId": 1}]
    h = seen["headers"]
    assert h["x-sign"] == make_sign("secret", "/open/v1/product/shop/shop/get_shop_list", h["x-timestamp"], "key", seen["body"])
    assert json.loads(seen["body"]) == {"platform": "shopee", "site": "TW", "pageNo": 1, "pageSize": 100}
    assert "x-sub-account-id" not in h


def test_business_failure_raises_with_reason():
    def handler(request):
        return httpx.Response(200, json={"result": "fail", "code": "SIGN_ERROR", "reason": "签名错误"})

    with pytest.raises(MiaoshouError) as exc:
        make_client(handler).call("/open/v1/any")
    assert exc.value.code == "SIGN_ERROR" and "签名错误" in str(exc.value)


def test_sync_shops_upserts(session):
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body["platform"])
        shops = (
            [{"shopId": 10, "platform": "shopee", "site": "TW", "platformShopName": "店A", "parentShopId": 9, "status": "normal"}]
            if body["platform"] == "shopee"
            else []
        )
        return httpx.Response(200, json={"result": "success", "data": {"shopList": shops}})

    client = make_client(handler)
    sync_shops(session, client)
    sync_shops(session, client)  # 再同步一次不应重复插入
    rows = session.query(Shop).all()
    assert len(rows) == 1 and rows[0].name == "店A" and rows[0].parent_miaoshou_shop_id == 9
    assert set(calls) == {"shopee", "shopeeGlobal", "tiktok"}


def test_parse_json_handles_code_fence_and_rejects_garbage():
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(LLMError):
        parse_json("不是 JSON")
    with pytest.raises(LLMError):
        parse_json("[1, 2]")


def test_edit_workflow_wires_reference_images(tmp_path, monkeypatch):
    workflow = {
        "4": {"class_type": "TextEncodeQwenImage21", "inputs": {"prompt": "old", "negative_prompt": "", "resolution": 512}},
        "6": {"class_type": "KSampler", "inputs": {"seed": 1}},
        "8": {"class_type": "SaveImage", "inputs": {}},
    }
    (tmp_path / comfyui.EDIT_WORKFLOW).write_text(json.dumps(workflow), encoding="utf-8")
    images = [tmp_path / "a.png", tmp_path / "b.png"]
    for p in images:
        p.write_bytes(b"x")

    client = comfyui.ComfyUI(base_url="http://example.invalid", workflow_dir=str(tmp_path))
    submitted = {}
    monkeypatch.setattr(client, "_upload", lambda path: f"uploaded_{path.name}")
    monkeypatch.setattr(client, "_run", lambda wf, out_dir, timeout: submitted.update(wf=wf) or [])

    client.edit_image("换成白底", images, resolution=1024, seed=7)
    wf = submitted["wf"]
    encode = wf["4"]["inputs"]
    assert encode["prompt"] == "换成白底" and encode["resolution"] == 1024
    assert encode["images.image_1"] == ["901", 0] and encode["images.image_2"] == ["902", 0]
    assert wf["901"] == {"class_type": "LoadImage", "inputs": {"image": "uploaded_a.png"}}
    assert wf["6"]["inputs"]["seed"] == 7


def test_edit_requires_an_image(tmp_path):
    with pytest.raises(comfyui.ComfyError):
        comfyui.ComfyUI(base_url="http://example.invalid", workflow_dir=str(tmp_path)).edit_image("x", [])


def test_webhook_routing_per_platform(monkeypatch):
    from app.config import Settings
    from app.notify import wecom

    both = Settings(wecom_webhook_shopee="S", wecom_webhook_tiktok="T")
    monkeypatch.setattr(wecom, "get_settings", lambda: both)
    assert (wecom.webhook_for("shopee"), wecom.webhook_for("tiktok"), wecom.webhook_for(None)) == ("S", "T", "S")

    only_shopee = Settings(wecom_webhook_shopee="S")
    monkeypatch.setattr(wecom, "get_settings", lambda: only_shopee)
    assert wecom.webhook_for("tiktok") == "S"  # TikTok 群没配时用 Shopee 群兜底


def test_missing_columns_are_added_to_existing_tables():
    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.pool import StaticPool

    from sqlalchemy.orm import Session

    from app.db import Base, init_db
    from app.models import Task

    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Task(id=1, title="旧任务", assignee_role="copywriter"))
        session.commit()
    with engine.begin() as conn:  # 模拟加 platform 列之前建的旧库
        conn.execute(text("DROP INDEX ix_tasks_platform"))
        conn.execute(text("ALTER TABLE tasks DROP COLUMN platform"))
    assert "platform" not in {c["name"] for c in inspect(engine).get_columns("tasks")}

    init_db(engine)
    assert "platform" in {c["name"] for c in inspect(engine).get_columns("tasks")}
    with engine.begin() as conn:
        assert conn.execute(text("SELECT title, platform FROM tasks WHERE id = 1")).one() == ("旧任务", None)


def test_call_retries_business_rate_limit_and_succeeds(monkeypatch):
    sleeps = []
    monkeypatch.setattr("app.channels.miaoshou.client.time.sleep", sleeps.append)
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, json={"result": "fail", "code": "fail", "message": "请求太频繁，请稍后重试"})
        return httpx.Response(200, json={"result": "success", "code": "success", "data": {"ok": 1}})

    data = make_client(handler).call("/open/v1/order/package/fetch/search_package_list")
    assert data == {"ok": 1}
    assert calls == 2
    assert sleeps == [2.0]


def test_call_retries_gateway_rate_limit_and_stops_on_exhaustion_or_daily_limit(monkeypatch):
    sleeps = []
    monkeypatch.setattr("app.channels.miaoshou.client.time.sleep", sleeps.append)
    calls = 0

    def qps_handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"result": "fail", "code": "platformQpsRateLimit", "message": "平台接口每秒请求频率超限"})

    with pytest.raises(MiaoshouError) as exc:
        make_client(qps_handler).call("/open/v1/any")
    assert exc.value.code == "platformQpsRateLimit"
    assert calls == 4
    assert sleeps == [2.0, 4.0, 6.0]

    sleeps.clear()
    daily_calls = 0

    def qpd_handler(request):
        nonlocal daily_calls
        daily_calls += 1
        return httpx.Response(200, json={"result": "fail", "code": "accountApiQpdRateLimit", "message": "账户接口每天请求频率超限"})

    with pytest.raises(MiaoshouError) as daily_exc:
        make_client(qpd_handler).call("/open/v1/any")
    assert daily_exc.value.code == "accountApiQpdRateLimit"
    assert daily_calls == 1
    assert sleeps == []
