"""Muse 通过本机队列操作浏览器。只用测试库和合成网页结果。"""
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from app import config
from app.fulfillment.miaoshou_web import MiaoshouWebClient
from app.fulfillment import pipeline as fulfillment
from app.models import Order, PurchaseOrder
from app.harness import service
from app.operations import delist
from app.selection import haiying, pipeline
from app.tasks.state import Action


@pytest.fixture
def muse(tmp_path, monkeypatch):
    from app.muse import bridge

    settings = config.Settings(browser_backend="muse", muse_timeout_seconds=3,
                               haiying_username="secret-user", haiying_password="secret-pass")
    monkeypatch.setattr(bridge, "get_settings", lambda: settings)
    monkeypatch.setattr(bridge, "DB", tmp_path / "bridge.db")
    monkeypatch.setattr(haiying, "USAGE_FILE", tmp_path / "usage.json")
    return bridge


def enable_writes(muse, monkeypatch):
    live = replace(muse.get_settings(), muse_allow_writes=True, muse_timeout_seconds=10)
    monkeypatch.setattr(muse, "get_settings", lambda: live)


def answer(muse, job, state="ok", **data):
    muse.finish(job["id"], job["lease"], {"state": state, "data": data})


def test_backend_default_and_typo():
    assert config.Settings().browser_backend == "ego"
    with pytest.raises(ValueError):
        config.Settings(browser_backend="musee")
    with pytest.raises(ValueError):
        config.Settings(browser_backend="muse", muse_allow_writes=True, muse_timeout_seconds=5)


def test_selection_prepares_once_and_accepts_only_its_own_browser_result(session, muse):
    task = pipeline.create_selection(session, keywords=["枕套"])
    for _ in range(2):
        assert service.prepare_task(session, task.id)["stage"] == "waiting_browser"
    job = muse.claim()
    assert job["action"] == "haiying.search" and job["payload"]["bodies"][0]["title"] == "枕套"
    assert "secret-" not in json.dumps(job) and muse.claim() is None
    with pytest.raises(ValueError):
        muse.finish(job["id"], "other", {"state": "ok"})
    with pytest.raises(ValueError):
        answer(muse, job, pages=[{"rows": [{"token": "private"}]}])
    row = {"pid": "123", "shopId": "9", "title": "純棉枕套", "price": 349, "sold": 60}
    answer(muse, job, pages=[{"rows": [row]}])
    with pytest.raises(ValueError):
        answer(muse, job, pages=[])
    for _ in range(2):
        result = service.prepare_task(session, task.id)
        assert result["fresh"][0]["id"] == "123"
    assert haiying._usage()["pages"] == 1 and muse.claim() is None
    result = service.submit_task(session, task.id, {"picks": [], "summary": "暂不推荐"})
    assert result["status"] == "in_review"


def test_keepalive_and_expired_reply(muse, monkeypatch):
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(MiaoshouWebClient().keep_alive)
        job = muse.claim(wait=1)
        assert job["action"] == "miaoshou.keep_alive" and not job["mutating"]
        answer(muse, job, "waiting_login")
        assert pending.result().state == "waiting_login"
        settings = replace(muse.get_settings(), muse_timeout_seconds=0.3)
        monkeypatch.setattr(muse, "get_settings", lambda: settings)
        pending = pool.submit(MiaoshouWebClient().keep_alive)
        job = muse.claim(wait=1)
        assert pending.result().state == "retry"
        with pytest.raises(ValueError):
            answer(muse, job)


def test_muse_read_only_wont_consume_approval_or_create_orders(muse, session):
    task = delist.request_delist(session, shop_item_id="12345678", title="商品", reason="test")
    delist.apply_decision(session, task, Action.OWNER_APPROVE, "owner", "")
    session.commit()
    assert delist.run_approved(session)["attempted"] == 0
    assert task.payload["execution"]["state"] == "queued"
    assert MiaoshouWebClient().run({"action": "push_forwarder", "dryRun": False}).state == "blocked"
    assert muse.claim() is None


def test_delist_requires_matching_inspection_before_mutation(muse, monkeypatch):
    enable_writes(muse, monkeypatch)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(delist.run_browser, "12345678", "shop", "商品")
        check = muse.claim(wait=1)
        assert check["action"] == "shopee.inspect" and not check["mutating"]
        answer(muse, check, shop="wrong", itemId="12345678", title="商品", listed=True)
        assert pending.result().state == "blocked" and muse.claim() is None
        pending = pool.submit(delist.run_browser, "12345678", "shop", "商品")
        check = muse.claim(wait=1)
        answer(muse, check, shop="shop", itemId="12345678", title="商品", listed=True)
        write = muse.claim(wait=1)
        assert write["action"] == "shopee.delist" and write["mutating"]
        with pytest.raises(ValueError):
            answer(muse, write, "confirmed", shop="shop", itemId="12345678", title="商品", listed=False)
        assert muse.verify(write["id"], write["lease"])["action"] == write["action"]
        with pytest.raises(ValueError):
            muse.verify(write["id"], write["lease"])
        answer(muse, write, "confirmed", shop="shop", itemId="12345678", title="商品", listed=False)
        assert pending.result().state == "confirmed"


@pytest.mark.parametrize("total,expected", [(201, "blocked"), (100, "blocked"), (50, "ordered")])
def test_purchase_preflight_blocks_cost_or_profit_and_requires_receipt(muse, monkeypatch, total, expected):
    enable_writes(muse, monkeypatch)
    items = [{"opOrderItemId": "line", "sourceItemId": "123", "sourceSkuId": "456", "quantity": 1}]
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(MiaoshouWebClient().preview_or_create_1688,
                              order_sn="sn", package_id="pkg", op_order_id="op", shop_id=12, items=items,
                              address_keyword="仓", forwarder_name="货代", max_cost_cny=200,
                              escrow_cny=110, min_profit_cny=15, forwarder_fee_cny=2)
        job = muse.claim(wait=1)
        assert job["action"] == "miaoshou.preview" and not job["mutating"]
        answer(muse, job, "preview_ok", orderSn="sn", packageId="pkg", items=items, addressMatched=True,
               forwarderBound=True, stockChecked=True, alreadyOrdered=False, sumPaymentCny=total, shippingCny=3)
        if expected == "ordered":
            write = muse.claim(wait=1)
            assert write["mutating"] and write["payload"]["sumPaymentCny"] == total
            muse.verify(write["id"], write["lease"])
            with pytest.raises(ValueError):
                answer(muse, write, "ordered", orderSn="sn", packageId="pkg", purchaseOrderSns=[])
            answer(muse, write, "ordered", orderSn="sn", packageId="pkg", purchaseOrderSns=["P1"])
        assert pending.result().state == expected
        assert muse.claim() is None


def test_read_only_does_not_advance_fulfillment(session, muse):
    order = Order(package_id="1", order_sn="sn", shop_id=1, platform="shopee", site="TW",
                  fulfillment_state="domestic_shipped")
    session.add(order)
    session.commit()
    result = fulfillment.run_fulfillment_cycle(session, sync=False, client=object())
    assert result["read_only"] and order.fulfillment_state == "domestic_shipped"
    from app.fulfillment.purchasing import execute_purchase
    from app.models import Task

    assert execute_purchase(session, Task(payload={"order_id": order.id}), None) is False


def test_daily_limit_refuses_browser_claim_without_query(session, muse, monkeypatch):
    monkeypatch.setattr(haiying, "get_settings", lambda: config.Settings(haiying_daily_pages=0))
    task = pipeline.create_selection(session, keywords=["枕套"])
    assert service.prepare_task(session, task.id)["stage"] == "waiting_browser"
    assert muse.claim() is None
    with pytest.raises(service.HarnessError, match="上限"):
        service.prepare_task(session, task.id)
    assert haiying._usage()["pages"] == 0


@pytest.mark.usefixtures("simulated_fulfillment")
def test_forwarder_uncertain_result_suspends_instead_of_retrying(session, muse, monkeypatch):
    enable_writes(muse, monkeypatch)
    order = Order(package_id="1", order_sn="sn", shop_id=1, platform="shopee", site="TW",
                  logistics_no="test", fulfillment_state="waybill_ready")
    session.add(order)
    session.commit()

    def agent():
        job = muse.claim(wait=1)
        assert job["action"] == "miaoshou.forwarder"
        answer(muse, job, orderSn="sn", packageId="1", forwarderName=job["payload"]["forwarderName"], pushed=False)
        job = muse.claim(wait=1)
        assert job["action"] == "miaoshou.push"
        answer(muse, job, "needs_check")

    with ThreadPoolExecutor() as pool:
        browser = pool.submit(agent)
        fulfillment.run_fulfillment_cycle(session, sync=False, client=object())
        browser.result()
    assert order.fulfillment_state == "needs_check"


def test_wrong_purchase_record_cannot_trigger_shipping(session, muse, monkeypatch):
    enable_writes(muse, monkeypatch)
    order = Order(package_id="1", order_sn="sn", shop_id=1, platform="shopee", site="TW",
                  fulfillment_state="awaiting_payment")
    session.add(order)
    session.flush()
    session.add(PurchaseOrder(order_id=order.id, purchase_sn="P1", source_item_id="sku", quantity=1))
    session.commit()

    def agent():
        job = muse.claim(wait=1)
        answer(muse, job, orderSn="sn", records=[{"purchaseOrderSn": "P2", "purchaseOrderStatus": "paid"}])

    with ThreadPoolExecutor() as pool:
        browser = pool.submit(agent)
        fulfillment.run_fulfillment_cycle(session, sync=False, client=object())
        browser.result()
    assert order.fulfillment_state == "awaiting_payment"


def test_muse_probe_cli(muse, monkeypatch, capsys):
    import io
    from app.muse.__main__ import main

    assert main(["probe"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "waiting_browser"
    assert main(["claim"]) == 0
    job = json.loads(capsys.readouterr().out)
    reply = {"id": job["id"], "lease": job["lease"], "state": "ok",
             "data": {"accountCount": 2, "valid1688Count": 1}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(reply)))
    assert main(["finish"]) == 0
    capsys.readouterr()
    assert main(["probe"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["valid1688Count"] == 1


def test_one_consumer_and_session_validation(muse):
    muse.probe()
    with ThreadPoolExecutor() as pool:
        jobs = list(filter(None, pool.map(lambda _: muse.claim(), range(5))))
    assert len(jobs) == 1
    with pytest.raises(ValueError):
        answer(muse, jobs[0], accountCount=1, valid1688Count=2)
    answer(muse, jobs[0], accountCount=1, valid1688Count=1)


def test_muse_rejects_different_service(muse, monkeypatch, capsys):
    from app.muse import __main__ as cli

    def fake_get(client, path):
        return cli.httpx.Response(200, json={"queue_id": "other"} if path == "muse" else [],
                                  request=cli.httpx.Request("GET", "http://localhost"))

    monkeypatch.setattr(cli.httpx.Client, "get", fake_get)
    assert cli.main(["tasks"]) == 1
    assert "队列" in capsys.readouterr().err


@pytest.mark.usefixtures("simulated_fulfillment")
def test_interrupted_push_is_not_automatically_resent(session, muse, monkeypatch):
    enable_writes(muse, monkeypatch)
    order = Order(package_id="1", order_sn="sn", shop_id=1, platform="shopee", site="TW",
                  logistics_no="test", fulfillment_state="waybill_ready")
    session.add(order)
    session.commit()
    def crash(**kwargs):
        raise RuntimeError("agent stopped")
    web = MiaoshouWebClient()
    monkeypatch.setattr(web, "push_forwarder", crash)
    with pytest.raises(RuntimeError):
        fulfillment.process_order(session, order, client=object(), web=web)
    session.rollback()
    assert fulfillment.process_order(session, order, client=object(), web=web)["action"] == "skipped"
    with pytest.raises(ValueError):
        fulfillment.retry_order(session, order.id)
    from datetime import timedelta
    later = fulfillment._now_utc() + timedelta(minutes=6)
    assert fulfillment.process_order(session, order, client=object(), web=web, now=later)["state"] == "needs_check"
    assert fulfillment.retry_order(session, order.id).fulfillment_state == "waybill_ready"


def test_claimed_write_times_out_without_reassignment(muse, monkeypatch):
    from app.muse.actions import _ask
    enable_writes(muse, monkeypatch)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(_ask, "miaoshou.push", {})
        job = muse.claim(wait=1)
        assert job["mutating"]
        muse.verify(job["id"], job["lease"])
        later = job["deadline"] + 1
        monkeypatch.setattr(muse.time, "time", lambda: later)
        assert muse.claim() is None
        assert pending.result()["state"] == "needs_check"
        assert muse.claim() is None
        with pytest.raises(ValueError):
            answer(muse, job, "needs_check")


def test_finished_search_page_survives_long_selection(muse, monkeypatch):
    with pytest.raises(muse.Pending):
        muse.search_page("task1", {})
    answer(muse, muse.claim(), pages=[{"rows": []}])
    later = muse.time.time() + 950
    monkeypatch.setattr(muse.time, "time", lambda: later)
    assert muse.search_page("task1", {})["state"] == "ok"


def test_interrupted_delist_requires_review(session, muse, monkeypatch):
    enable_writes(muse, monkeypatch)
    task = delist.request_delist(session, shop_item_id="12345678", title="商品", reason="test")
    delist.apply_decision(session, task, Action.OWNER_APPROVE, "owner", "")
    session.commit()
    now = delist.utcnow()
    assert delist._claim(session, task, now)
    session.refresh(task)
    result = delist.run_approved(session, now=now + delist.ATTEMPT_LEASE,
                                 browser=lambda *_: pytest.fail("重复下架"))
    assert result["blocked"] == 1


def test_approval_is_committed_before_immediate_run(session, muse, monkeypatch):
    from fastapi import Request
    from app.api import routes, schemas

    task = routes.new_delist(schemas.DelistIn(shop_item_id="12345678", title="商品", reason="test"), session)
    monkeypatch.setattr(routes.auth, "token_ok", lambda value: value == "test")
    request = Request({"type": "http", "headers": [(b"x-access-token", b"test")]})
    routes.do_action(task.id, schemas.ActionIn(action="owner_approve"), request, session)
    # 下一次请求可能早于 FastAPI 的 yield 依赖清理。
    session.rollback()
    session.refresh(task)
    assert task.payload["approval_recorded"] is True


def test_shopee_probe_read_only(muse, capsys):
    from app.muse.__main__ import main

    args = ["probe", "--item-id", "12345678"]
    assert main(args) == 0
    capsys.readouterr()
    job = muse.claim()
    assert job["action"] == "shopee.inspect" and not job["mutating"]
    with pytest.raises(ValueError):
        muse.verify(job["id"], job["lease"])
    answer(muse, job, shop="wrong", itemId="12345678", title="测试", listed=True)
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "blocked"
    assert muse.claim() is None


@pytest.mark.parametrize("receipts,state", [(["one"], "already_ordered"), (["one", "two"], "needs_check")])
def test_existing_purchase_never_creates_a_second_order(muse, monkeypatch, receipts, state):
    enable_writes(muse, monkeypatch)
    items = [{"opOrderItemId": "line", "sourceItemId": "123", "sourceSkuId": "456", "quantity": 1}]
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(MiaoshouWebClient().preview_or_create_1688,
                              order_sn="sn", package_id="pkg", op_order_id="op", shop_id=12, items=items,
                              address_keyword="仓", forwarder_name="货代", max_cost_cny=200)
        job = muse.claim(wait=1)
        answer(muse, job, "already_ordered", orderSn="sn", packageId="pkg", purchaseOrderSns=receipts)
        assert pending.result().state == state and muse.claim() is None
