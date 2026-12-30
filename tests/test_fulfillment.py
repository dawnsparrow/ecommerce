"""自动下单与履约全链路测试（全程使用假客户端和假浏览器）。"""
from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app import pricing
from app.config import Settings
from app.db import init_db
from app.models import Order, PurchaseOrder
from app.orders import sync

NOW = datetime(2015, 12, 4, 12, 0, 0)


pytestmark = pytest.mark.usefixtures("simulated_fulfillment")


def test_config_exposes_fulfillment_settings():
    import tomllib

    path = pricing.ROOT / "config" / "business.example.toml"
    site_cfg = tomllib.loads(path.read_text(encoding="utf-8"))["shopee_tw"]
    f_cfg = site_cfg["fulfillment"]
    assert f_cfg["auto_purchase_enabled"] is False
    assert f_cfg["forwarder_name"] == "示例物流"
    assert f_cfg["forwarder_address_keyword"] == "测试仓库"
    assert f_cfg["actionable_platform_statuses"] == ["READY_TO_SHIP", "PROCESSED"]
    assert f_cfg["max_quantity_per_item"] == 3
    assert f_cfg["max_cost_cny"] == 150.0
    assert f_cfg["min_profit_cny"] == 0.0
    assert f_cfg["min_order_age_minutes"] == 0
    assert f_cfg["block_on_buyer_message"] is True
    assert f_cfg["auto_apply_waybill"] is False
    assert f_cfg["auto_push_forwarder"] is False
    assert f_cfg["auto_mark_shipped"] is False
    assert Settings().order_sync_minutes == 30.0
    assert Settings().fulfillment_tick_minutes == 30.0
    assert Settings().miaoshou_keepalive_minutes == 20.0


def test_order_sync_persists_app_package_status_and_logistics_no(session, notifications):
    class FakeClient:
        def call(self, path, body):
            if body["page"] > 1:
                from app.channels.miaoshou.client import MiaoshouError

                raise MiaoshouError(path, "fail", "没有符合条件的数据")
            return {
                "orderPackageList": [
                    {
                        "platform": "shopee",
                        "site": "TW",
                        "shopId": 8800001,
                        "opOrderPackageId": "7000000005",
                        "appPackageStatus": "pending",
                        "appPackageStatusText": "平台处理中",
                        "logisticsNo": "TW123456789",
                        "orderInfo": {
                            "platformOrderSn": "DEMO0000000001",
                            "platformOrderStatus": "READY_TO_SHIP",
                            "currency": "TWD",
                            "payAmount": "500",
                            "escrowAmount": "400",
                            "gmtOrderStart": "2015-12-03 13:00:00",
                        },
                        "items": [
                            {
                                "opOrderItemId": "7000000009",
                                "platformItemId": "70000000010",
                                "platformSkuId": "700000000008",
                                "platformOuterSkuId": "淺藍棉繩",
                                "title": "測試棉繩套組",
                                "skuSubName": "淺藍棉繩",
                                "quantity": 1,
                            }
                        ],
                    }
                ]
            }

    sync.sync_orders(session, FakeClient(), NOW)
    order = session.query(Order).one()
    assert order.app_package_status == "pending"
    assert order.logistics_no == "TW123456789"
    assert order.fulfillment_state is None
    assert order.fulfillment_meta is None


def test_init_db_creates_unique_index_and_blocks_duplicate_purchase_item(tmp_path):
    db_file = tmp_path / "test_migrate.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False})
    # 先模拟旧表结构（无新增列和无索引），再调用 init_db 轻量迁移
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE orders (id INTEGER PRIMARY KEY, package_id VARCHAR(64) UNIQUE)"))
        conn.execute(
            text(
                "CREATE TABLE purchase_orders ("
                "id INTEGER PRIMARY KEY, order_id INTEGER, source_item_id VARCHAR(64), "
                "source_spec VARCHAR(255), quantity INTEGER, cost_cny FLOAT, "
                "miaoshou_purchase_id VARCHAR(64), purchase_sn VARCHAR(64), "
                "courier VARCHAR(64), tracking_no VARCHAR(64), status VARCHAR(24), "
                "exported_at DATETIME, created_at DATETIME)"
            )
        )
    init_db(engine)

    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as s:
        order = Order(package_id="P100", order_sn="SN100", platform="shopee", site="TW", shop_id=8800001)
        s.add(order)
        s.flush()
        s.add(PurchaseOrder(order_id=order.id, op_order_item_id="ITEM1", source_item_id="700000000023", quantity=1))
        s.add(PurchaseOrder(order_id=order.id, op_order_item_id="ITEM2", source_item_id="700000000023", quantity=1))
        s.add(PurchaseOrder(order_id=order.id, op_order_item_id=None, source_item_id="700000000023", quantity=1))
        s.commit()

    with factory() as s:
        order = s.query(Order).one()
        s.add(PurchaseOrder(order_id=order.id, op_order_item_id="ITEM1", source_item_id="700000000023", quantity=1))
        with pytest.raises(IntegrityError):
            s.commit()
        s.rollback()


# ---------- 步骤 3：货源解析、繁简 SKU 匹配与风控核验 ----------


def _make_order(
    *,
    order_sn="DEMO0000000001",
    platform_status="READY_TO_SHIP",
    seller_sku="淺藍棉繩",
    sku_sub_name="淺藍棉繩",
    platform_item_id="70000000010",
    quantity=1,
    escrow_amount=400.0,
    buyer_message=None,
    gift_items=None,
    ordered_at=datetime(2015, 12, 3, 13, 0, 0),
):
    return Order(
        package_id="7000000005",
        order_sn=order_sn,
        platform="shopee",
        site="TW",
        shop_id=8800001,
        platform_status=platform_status,
        package_status="待处理",
        app_package_status="pending",
        currency="TWD",
        pay_amount=500.0,
        escrow_amount=escrow_amount,
        ordered_at=ordered_at,
        raw={
            "orderInfo": {
                "opOrderId": 7000000006,
                "platformOrderSn": order_sn,
                "platformOrderStatus": platform_status,
                "buyerMessage": buyer_message,
            },
            "items": [
                {
                    "opOrderItemId": "7000000009",
                    "platformItemId": platform_item_id,
                    "platformSkuId": "700000000008",
                    "platformOuterSkuId": seller_sku,
                    "title": "測試棉繩套組",
                    "skuSubName": sku_sub_name,
                    "quantity": quantity,
                    "isGift": False,
                }
            ],
            "giftItems": gift_items or [],
        },
    )


def test_resolve_source_via_seller_sku_and_move_collect(session):
    from app.fulfillment import matcher

    class FakeClient:
        def __init__(self):
            self.calls = []

        def call(self, path, body):
            self.calls.append((path, body))
            return {
                "moveCollectDetailList": [
                    {
                        "shopId": "8800001",
                        "status": "success",
                        "sourceItemId": "700000000023",
                        "sourceItemUrl": "http://detail.1688.com/offer/700000000023.html",
                        "platformItemId": "70000000010",
                        "gmtCreate": "2015-10-20 02:00:00",
                    }
                ]
            }

    client = FakeClient()
    # 1. 新商品通过商家编码直接还原
    line_new = matcher.OrderLine("I1", "70000000014", "S1", "7000000000001_1#米白色_40*40cm", "抱枕套", "米白色,40x40cm", 1)
    src_new = matcher.resolve_source(session, client, 8800001, line_new)
    assert src_new is not None
    assert src_new.source_item_id == "7000000000001"
    assert src_new.via == "seller_sku"
    assert client.calls == []

    # 2. 老商品（如 DEMO0000000001）商家编码无货源 ID，通过发布记录反查
    line_old = matcher.extract_order_items(_make_order())[0]
    src_old = matcher.resolve_source(session, client, 8800001, line_old)
    assert src_old is not None
    assert src_old.source_item_id == "700000000023"
    assert src_old.source_url == "https://detail.1688.com/offer/700000000023.html"
    assert src_old.via == "move_collect"
    assert client.calls[0][1]["filter"]["itemId"] == "70000000010"


def test_match_1688_sku_handles_trad_simp_and_rejects_ambiguity():
    from app.fulfillment import matcher

    skus = [
        {"sourceSkuId": "7000000000015", "sourceSpecId": "s0", "sourceSkuSubName": "黑色棉绳"},
        {"sourceSkuId": "7000000000016", "sourceSpecId": "s3", "sourceSkuSubName": "浅蓝棉绳"},
    ]
    line = matcher.extract_order_items(_make_order(sku_sub_name="淺藍棉繩"))[0]
    hit = matcher.match_1688_sku(line, skus)
    assert hit.ok is True
    assert hit.sku["sourceSkuId"] == "7000000000016"

    # 多义规格必须拦截，绝不猜测
    dup_skus = [
        {"sourceSkuId": "1", "sourceSkuSubName": "浅蓝棉绳"},
        {"sourceSkuId": "2", "sourceSkuSubName": "淺藍棉繩"},
    ]
    dup = matcher.match_1688_sku(line, dup_skus)
    assert dup.ok is False and "多个" in dup.reason

    # 找不到精确匹配必须拦截
    miss = matcher.match_1688_sku(matcher.extract_order_items(_make_order(sku_sub_name="粉紅棉繩", seller_sku="粉紅棉繩"))[0], skus)
    assert miss.ok is False

    # 尺寸乘号 * 与 x 归一化一致，且能从 seller_sku 的 color/size 匹配
    from app.fulfillment.purchasing import SourceRef

    pillow_skus = [
        {"sourceSkuId": "p1", "sourceSkuSubName": "1#米白色 40x40cm(示例枕套130g)"},
        {"sourceSkuId": "p2", "sourceSkuSubName": "1#米白色 25x35cm(示例枕套100g)"},
    ]
    pillow_line = matcher.OrderLine("I2", "70000000014", "S2", "7000000000001_1#米白色_40*40cm(示例枕套130g)", "抱枕套", "米白色 40x40", 1)
    pillow_ref = SourceRef("7000000000001", "1#米白色", "40*40cm(示例枕套130g)")
    pillow_hit = matcher.match_1688_sku(pillow_line, pillow_skus, source_ref=pillow_ref)
    assert pillow_hit.ok is True and pillow_hit.sku["sourceSkuId"] == "p1"


def test_actionable_and_risk_checks():
    from app.fulfillment import matcher

    site_cfg = pricing.load_site("shopee_tw")
    f_cfg = site_cfg["fulfillment"]

    # PENDING 状态不可出货
    pending_order = _make_order(platform_status="PENDING")
    ok, reason = matcher.check_order_actionable(pending_order, f_cfg, NOW)
    assert ok is False and "PENDING" in reason

    # READY_TO_SHIP / PROCESSED 正常可执行，TO_CONFIRM_RECEIVE 不可执行
    ready_order = _make_order(platform_status="READY_TO_SHIP")
    ok, _ = matcher.check_order_actionable(ready_order, f_cfg, NOW)
    assert ok is True
    ok_proc, _ = matcher.check_order_actionable(_make_order(platform_status="PROCESSED"), f_cfg, NOW)
    assert ok_proc is True
    ok_confirm, _ = matcher.check_order_actionable(_make_order(platform_status="TO_CONFIRM_RECEIVE"), f_cfg, NOW)
    assert ok_confirm is False

    line = matcher.extract_order_items(ready_order)[0]
    src = matcher.ResolvedSource("700000000023", "https://detail.1688.com/offer/700000000023.html", "move_collect")
    good_item = matcher.MatchedItem(line=line, source=src, sku={"sourceSkuId": "7000000000016"}, unit_price_cny=9.0, shipping_cny=5.0, stock=100)
    assert matcher.check_risk_and_profit(ready_order, [good_item], f_cfg, site_cfg) == []

    # 买家留言拦截与 manual_override 放行
    msg_order = _make_order(buyer_message="請幫忙附發票")
    problems = matcher.check_risk_and_profit(msg_order, [good_item], f_cfg, site_cfg)
    assert any("买家留言" in p for p in problems)
    assert matcher.check_risk_and_profit(msg_order, [good_item], f_cfg, site_cfg, manual_override=True) == []

    # 数量超限、总价超限、亏本拦截
    big_qty_line = matcher.extract_order_items(_make_order(quantity=6))[0]
    big_qty_item = matcher.MatchedItem(line=big_qty_line, source=src, sku={"sourceSkuId": "7000000000016"}, unit_price_cny=9.0, shipping_cny=5.0, stock=100)
    assert any("数量" in p for p in matcher.check_risk_and_profit(ready_order, [big_qty_item], f_cfg, site_cfg))

    expensive_item = matcher.MatchedItem(line=line, source=src, sku={"sourceSkuId": "7000000000016"}, unit_price_cny=210.0, shipping_cny=5.0, stock=100)
    probs_exp = matcher.check_risk_and_profit(ready_order, [expensive_item], f_cfg, site_cfg)
    assert any("上限" in p for p in probs_exp) and any("利润" in p for p in probs_exp)


# ---------- 步骤 4：妙手网页执行层 ----------


def test_miaoshou_web_client_parses_sentinel_and_handles_timeouts(monkeypatch):
    import subprocess
    from pathlib import Path
    from app.fulfillment import miaoshou_web

    assert Path(miaoshou_web.SCRIPT_PATH).is_file()

    # 1. 解析成功哨兵输出
    class FakeProc:
        def __init__(self, stdout: bytes, stderr: bytes = b"", returncode: int = 0):
            self.stdout, self.stderr, self.returncode = stdout, stderr, returncode

    monkeypatch.setattr(miaoshou_web.shutil, "which", lambda name: "C:/bin/ego-browser.exe")
    monkeypatch.setattr(
        miaoshou_web.subprocess,
        "run",
        lambda *a, **kw: FakeProc(b'log line\n<<<FULFILL>>>{"state":"preview_ok","message":"ok","data":{"sumPaymentCny":12.0}}<<<END>>>\n'),
    )
    client = miaoshou_web.MiaoshouWebClient()
    res = client.preview_or_create_1688(
        order_sn="DEMO0000000001",
        package_id="7000000005",
        op_order_id="7000000006",
        shop_id=8800001,
        items=[],
        address_keyword="测试仓库",
        forwarder_name="模拟物流",
        max_cost_cny=200.0,
        dry_run=True,
    )
    assert res.state == "preview_ok" and res.data["sumPaymentCny"] == 12.0

    # 2. 真实建单超时必须返回 needs_check（绝不盲目重试）
    def raise_timeout(*a, **kw):
        raise subprocess.TimeoutExpired("ego-browser", 120)

    monkeypatch.setattr(miaoshou_web.subprocess, "run", raise_timeout)
    create_res = client.preview_or_create_1688(
        order_sn="DEMO0000000001",
        package_id="7000000005",
        op_order_id="7000000006",
        shop_id=8800001,
        items=[],
        address_keyword="测试仓库",
        forwarder_name="模拟物流",
        max_cost_cny=200.0,
        dry_run=False,
    )
    assert create_res.state == "needs_check"

    # 3. 只读同步超时返回 retry
    sync_res = client.sync_purchase_status("DEMO0000000001")
    assert sync_res.state == "retry"

    # 4. 找不到 ego-browser 返回 blocked
    monkeypatch.setattr(miaoshou_web.shutil, "which", lambda name: None)
    missing_res = client.check_session("测试仓库", "模拟物流")
    assert missing_res.state == "blocked" and "ego-browser" in missing_res.message


def test_miaoshou_web_client_recognizes_ego_bootstrap_error(monkeypatch):
    from app.fulfillment import miaoshou_web

    class FakeProc:
        def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 1):
            self.stdout, self.stderr, self.returncode = stdout, stderr, returncode

    err_bytes = (
        b"Failed to connect to ego_cli bootstrap\r\n"
        b"Agent note: ego-browser cannot connect to the ego_cli bootstrap from the default agent sandbox.\r\n"
    )
    monkeypatch.setattr(miaoshou_web.shutil, "which", lambda name: "C:/bin/ego-browser.exe")
    monkeypatch.setattr(miaoshou_web.subprocess, "run", lambda *a, **kw: FakeProc(stderr=err_bytes))

    client = miaoshou_web.MiaoshouWebClient()
    create_res = client.preview_or_create_1688(
        order_sn="DEMO0000000001",
        package_id="7000000005",
        op_order_id="7000000006",
        shop_id=8800001,
        items=[],
        address_keyword="测试仓库",
        forwarder_name="模拟物流",
        max_cost_cny=200.0,
        dry_run=False,
    )
    assert create_res.state == "blocked"
    assert "ego_cli bootstrap" in create_res.message and "未执行下单" in create_res.message

    sync_res = client.sync_purchase_status("DEMO0000000001")
    assert sync_res.state == "retry"
    assert "ego_cli bootstrap" in sync_res.message


# ---------- 步骤 5：全链路履约状态机 ----------


class FakeOpenAPIClient:
    def __init__(self, *, waybill="TW99887766", empty_waybill=False):
        self.waybill = waybill
        self.empty_waybill = empty_waybill
        self.calls = []

    def call(self, path, body=None):
        self.calls.append((path, body))
        if path.endswith("search_move_collect_list"):
            return {
                "moveCollectDetailList": [
                    {
                        "shopId": "8800001",
                        "status": "success",
                        "sourceItemId": "700000000023",
                        "sourceItemUrl": "http://detail.1688.com/offer/700000000023.html",
                        "platformItemId": "70000000010",
                        "gmtCreate": "2015-10-20 02:00:00",
                    }
                ]
            }
        if path.endswith("get_ali1688_item_by_source_url"):
            return {
                "goodsSkuList": [
                    {
                        "sourceItemId": "700000000023",
                        "sourceSkuId": "7000000000016",
                        "sourceSpecId": "demo-spec-01",
                        "sourceSkuSubName": "浅蓝棉绳",
                        "purchasePrice": None,
                    }
                ]
            }
        if path.endswith("tracking_no/batch_apply"):
            if self.empty_waybill:
                return {"trackingNoInfos": [], "errors": []}
            pkg_id = (body.get("opOrderPackageIds") or [None])[0]
            return {"trackingNoInfos": [{"opOrderPackageId": pkg_id, "logisticsNo": self.waybill}], "errors": []}
        raise AssertionError(f"Unexpected OpenAPI call: {path}")


class FakeWebClient:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def _next(self, action, **kwargs):
        self.calls.append((action, kwargs))
        if not self.responses:
            raise AssertionError(f"No preset response for {action}")
        nxt = self.responses.pop(0)
        return nxt(action, kwargs) if callable(nxt) else nxt

    def check_session(self, address_keyword, forwarder_name, *, keep_login_open=True):
        return self._next("check_session", address_keyword=address_keyword, forwarder_name=forwarder_name, keep_login_open=keep_login_open)

    def keep_alive(self, *, keep_login_open=True):
        return self._next("keep_alive", keep_login_open=keep_login_open)

    def preview_or_create_1688(self, **kwargs):
        return self._next("preview_or_create_1688", **kwargs)

    def sync_purchase_status(self, order_sn):
        return self._next("sync_purchase_status", order_sn=order_sn)

    def push_forwarder(self, **kwargs):
        return self._next("push_forwarder", **kwargs)


def test_payment_notice_reports_buyer_spec_and_actual_purchase_spec(session, notifications, monkeypatch):
    from app.fulfillment import pipeline
    from app.fulfillment.miaoshou_web import WebResult
    from app.notify import wecom

    order = _make_order(quantity=2)
    original_url = "https://cf.shopee.tw/file/buyer-product"
    order.raw["items"][0]["picUrl"] = original_url
    session.add(order)
    session.commit()
    images = []
    monkeypatch.setattr(wecom, "send_product_image", lambda *args: images.append(args), raising=False)
    sku_image = "https://cbu01.alicdn.com/img/sku.jpg"
    web = FakeWebClient([WebResult("ordered", "ok", {
        "purchaseOrderSns": ["PO_NOTICE"],
        "payUrl": "https://pay.1688.com/mock",
        "sumPaymentCny": 12.0,
        "items": [
            {"opOrderItemId": "other-line", "skuSubName": "其他商品"},
            {"opOrderItemId": "7000000009", "skuSubName": "浅蓝棉绳加厚款", "quantity": 2, "imageUrl": sku_image},
        ],
    })])

    pipeline.run_fulfillment_cycle(session, sync=False, client=FakeOpenAPIClient(), web=web, now=NOW)

    platform, notice = next((platform, text) for platform, text in notifications if "[待付款]" in text)
    assert platform == "shopee"
    assert "1. 測試棉繩套組" in notice
    assert "买家规格：淺藍棉繩 ×2" in notice
    assert "1688 实际采购规格：浅蓝棉绳加厚款 ×2" in notice
    assert "其他商品" not in notice
    assert "PO_NOTICE" in notice and "¥12.00" in notice and "https://pay.1688.com/mock" in notice
    assert images == [(((sku_image, "1688"), (original_url, "Shopee")), f"{order.order_sn} / 1", "shopee")]


def test_payment_notice_keeps_unmatched_existing_purchase_specs_separate(session, notifications):
    from app.fulfillment import pipeline
    from app.fulfillment.miaoshou_web import WebResult

    order = _make_order()
    session.add(order)
    session.commit()
    web = FakeWebClient([WebResult("already_ordered", "已存在", {"records": [{
        "purchaseOrderSn": "PO_EXISTING",
        "purchaseItems": [None, {"sourceTitle": "供货手链", "sourceSkuSubName": "深绿新版", "sourceQuantity": "3"}],
    }]})])

    pipeline.run_fulfillment_cycle(session, sync=False, client=FakeOpenAPIClient(), web=web, now=NOW)

    notice = next(text for _, text in notifications if "[待付款]" in text)
    assert "1688 实际采购规格：待核对" in notice
    assert "PO_EXISTING" in notice and "供货手链 · 深绿新版 ×3" in notice


def test_payment_notice_does_not_present_partial_submission_as_actual_purchase(session, notifications):
    from app.fulfillment import pipeline
    from app.fulfillment.miaoshou_web import WebResult

    order = _make_order()
    session.add(order)
    session.commit()
    web = FakeWebClient([WebResult("ordered", "ok", {
        "purchaseOrderSns": ["PO_PARTIAL"],
        "purchaseItemsUncertain": True,
        "items": [{"opOrderItemId": "7000000009", "skuSubName": "尝试提交的规格", "quantity": 1}],
    })])

    pipeline.run_fulfillment_cycle(session, sync=False, client=FakeOpenAPIClient(), web=web, now=NOW)

    notice = next(text for _, text in notifications if "[待付款]" in text)
    assert "1688 实际采购规格：待核对" in notice
    assert "尝试提交的规格" not in notice


def test_pipeline_happy_path_end_to_end(session, notifications):
    from app.fulfillment import pipeline
    from app.fulfillment.miaoshou_web import WebResult

    order = _make_order(platform_status="READY_TO_SHIP")
    session.add(order)
    session.commit()

    api = FakeOpenAPIClient()
    # 轮次 1：匹配 + 创建 1688 待付款单
    web1 = FakeWebClient([
        WebResult(
            "ordered",
            "ok",
            {
                "purchaseOrderSns": ["PO1688001"],
                "payUrl": "https://pay.1688.com/mock",
                "sumPaymentCny": 12.0,
                "shippingCny": 5.0,
                "items": [{"opOrderItemId": "7000000009", "unitPrice": 7.0, "sellerLoginId": "盛鑫饰品厂"}],
            },
        )
    ])
    res1 = pipeline.run_fulfillment_cycle(session, sync=False, client=api, web=web1, now=NOW)
    session.commit()
    assert res1["ordered"] == 1
    assert order.fulfillment_state == "awaiting_payment"
    po = session.query(PurchaseOrder).one()
    assert po.purchase_sn == "PO1688001" and po.cost_cny == 7.0 and po.shipping_cny == 5.0
    assert any("[待付款]" in text and "PO1688001" in text for _, text in notifications)

    # 轮次 2：已付款待发货 → 提前申请 Shopee 运单号（配合妙手自动首公里预报）
    web2 = FakeWebClient([
        WebResult("ok", "ok", {"records": [{"purchaseOrderSn": "PO1688001", "purchaseOrderStatus": "wait_send", "waybillCode": ""}]})
    ])
    res2 = pipeline.run_fulfillment_cycle(session, sync=False, client=api, web=web2, now=NOW)
    session.commit()
    assert res2["waybills_applied"] == 1
    assert order.fulfillment_state == "paid_waiting_ship"
    assert order.logistics_no == "TW99887766"

    # 轮次 3：拿到国内快递单号 → 直接推送示例物流货代（不再重复申请 Shopee 运单号）
    web3 = FakeWebClient([
        WebResult(
            "ok",
            "ok",
            {"records": [{"purchaseOrderSn": "PO1688001", "purchaseOrderStatus": "has_send", "waybillCode": "YT88001122", "logisticsName": "圆通速递"}]},
        ),
        WebResult("confirmed", "已提交示例物流", {"forwarder": {"forwarderName": "示例物流"}}),
    ])
    res3 = pipeline.run_fulfillment_cycle(session, sync=False, client=api, web=web3, now=NOW)
    session.commit()
    assert res3["waybills_applied"] == 0 and res3["synced_shipping"] == 1 and res3["forwarder_pushed"] == 1
    assert sum(1 for path, _ in api.calls if path.endswith("tracking_no/batch_apply")) == 1
    assert order.fulfillment_state == "forwarder_pushed"
    assert order.logistics_no == "TW99887766"
    assert po.tracking_no == "YT88001122" and po.courier == "圆通速递"
    assert any("[已推货代]" in text and "示例物流" in text and "YT88001122" in text for _, text in notifications)

    # 轮次 4：Shopee 同步已发货后收口 completed
    order.shipped_at = NOW
    pipeline.run_fulfillment_cycle(session, sync=False, client=api, web=FakeWebClient([]), now=NOW)
    assert order.fulfillment_state == "completed"


def test_pipeline_anti_duplicate_and_needs_check_and_lease_lock(session, notifications):
    from datetime import timedelta
    from app.fulfillment import pipeline
    from app.fulfillment.miaoshou_web import WebResult

    # 1. already_ordered：妙手已有采购单时回填不重复下单
    o1 = _make_order(order_sn="SN_DUP", platform_status="READY_TO_SHIP")
    session.add(o1)
    session.commit()
    web_dup = FakeWebClient([
        WebResult("already_ordered", "已存在", {"records": [{"purchaseOrderSn": "PO_EXIST_1", "purchaseOrderStatus": "wait_pay"}]})
    ])
    pipeline.run_fulfillment_cycle(session, sync=False, client=FakeOpenAPIClient(), web=web_dup, now=NOW)
    assert o1.fulfillment_state == "awaiting_payment"
    assert session.query(PurchaseOrder).filter_by(order_id=o1.id).one().purchase_sn == "PO_EXIST_1"

    # 2. 建单超时返回 needs_check：后续轮次不自动重下
    o2 = Order(
        package_id="P_NC",
        order_sn="SN_NC",
        platform="shopee",
        site="TW",
        shop_id=8800001,
        platform_status="READY_TO_SHIP",
        escrow_amount=400.0,
        raw={
            "orderInfo": {"opOrderId": 1002, "platformOrderSn": "SN_NC", "platformOrderStatus": "READY_TO_SHIP"},
            "items": [{"opOrderItemId": "IT2", "platformItemId": "70000000010", "skuSubName": "淺藍棉繩", "quantity": 1}],
        },
    )
    session.add(o2)
    session.commit()
    web_nc = FakeWebClient([WebResult("needs_check", "超时请核查")])
    pipeline.run_fulfillment_cycle(session, sync=False, order_sn="SN_NC", client=FakeOpenAPIClient(), web=web_nc, now=NOW)
    assert o2.fulfillment_state == "needs_check"
    # 再次运行不会重复调用下单
    pipeline.run_fulfillment_cycle(session, sync=False, order_sn="SN_NC", client=FakeOpenAPIClient(), web=FakeWebClient([]), now=NOW + timedelta(minutes=10))
    assert o2.fulfillment_state == "needs_check"

    # 3. 租约锁定中（ordering 未过期）不会并发重复下单
    o3 = Order(
        package_id="900002",
        order_sn="SN_LOCK",
        platform="shopee",
        site="TW",
        shop_id=8800001,
        platform_status="READY_TO_SHIP",
        fulfillment_state="ordering",
        fulfillment_meta={"claim": "other-worker", "run_after": (NOW + timedelta(minutes=4)).timestamp()},
        raw={"orderInfo": {"opOrderId": 1003}, "items": []},
    )
    session.add(o3)
    session.commit()
    pipeline.run_fulfillment_cycle(session, sync=False, order_sn="SN_LOCK", client=FakeOpenAPIClient(), web=FakeWebClient([]), now=NOW)
    assert o3.fulfillment_state == "ordering"


def test_pipeline_cancellation_and_waiting_login_and_waiting_forwarder(session, notifications):
    from datetime import timedelta
    from app.fulfillment import pipeline
    from app.fulfillment.miaoshou_web import WebResult

    # 1. 待付款状态下买家取消 → 提醒切勿付款
    o_unpaid = _make_order(order_sn="SN_C1", platform_status="CANCELLED")
    o_unpaid.fulfillment_state = "awaiting_payment"
    session.add(o_unpaid)
    session.flush()
    session.add(PurchaseOrder(order_id=o_unpaid.id, op_order_item_id="7000000009", purchase_sn="PO_C1", status="ordered"))

    # 2. 已付款状态下买家取消 → 提醒退款/拦截
    o_paid = Order(
        package_id="P_C2",
        order_sn="SN_C2",
        platform="shopee",
        site="TW",
        shop_id=8800001,
        platform_status="CANCELLED",
        fulfillment_state="paid_waiting_ship",
        raw={"orderInfo": {"opOrderId": 2002}, "items": []},
    )
    session.add(o_paid)

    # 3. 登录失效 → waiting_login，冷却后自动从断点恢复；未绑货代 → waiting_forwarder，绑定后自动推示例物流
    o_flow = Order(
        package_id="900003",
        order_sn="SN_FLOW",
        platform="shopee",
        site="TW",
        shop_id=8800001,
        platform_status="READY_TO_SHIP",
        escrow_amount=400.0,
        raw={
            "orderInfo": {"opOrderId": 2003, "platformOrderSn": "SN_FLOW", "platformOrderStatus": "READY_TO_SHIP"},
            "items": [{"opOrderItemId": "IT3", "platformItemId": "70000000010", "skuSubName": "淺藍棉繩", "quantity": 1}],
        },
    )
    session.add(o_flow)
    session.commit()

    api = FakeOpenAPIClient()
    # 先登录失效
    web_login = FakeWebClient([WebResult("waiting_login", "需重新登录")])
    pipeline.run_fulfillment_cycle(session, sync=False, client=api, web=web_login, now=NOW)
    assert o_unpaid.fulfillment_state == "cancelled"
    assert o_paid.fulfillment_state == "cancelled"
    assert any("切勿付款" in text for _, text in notifications)
    assert any("退款" in text or "拦截" in text for _, text in notifications)
    assert o_flow.fulfillment_state == "waiting_login"
    # 冷却期未到不重试且不重复通知
    n_before = len(notifications)
    pipeline.run_fulfillment_cycle(session, sync=False, client=api, web=FakeWebClient([]), now=NOW + timedelta(minutes=1))
    assert len(notifications) == n_before

    # 冷却期满后恢复：下单 → 发货 → 申请运单号 → 尚未绑货代挂起 waiting_forwarder
    later = NOW + timedelta(minutes=6)
    web_resume = FakeWebClient([
        WebResult("ordered", "ok", {"purchaseOrderSns": ["PO_FLOW"], "sumPaymentCny": 12.0, "shippingCny": 5.0, "items": []}),
    ])
    pipeline.run_fulfillment_cycle(session, sync=False, client=api, web=web_resume, now=later)
    assert o_flow.fulfillment_state == "awaiting_payment"

    web_fwd_wait = FakeWebClient([
        WebResult("ok", "ok", {"records": [{"purchaseOrderSn": "PO_FLOW", "purchaseOrderStatus": "has_send", "waybillCode": "YT1"}]}),
        WebResult("waiting_forwarder", "尚未绑定示例物流"),
    ])
    pipeline.run_fulfillment_cycle(session, sync=False, client=api, web=web_fwd_wait, now=later)
    assert o_flow.fulfillment_state == "waiting_forwarder"
    assert any("[需绑定货代]" in text for _, text in notifications)

    # 绑定货代且冷却期满后直接从 waybill_ready 断点继续推示例物流
    web_fwd_ok = FakeWebClient([WebResult("confirmed", "已推示例物流")])
    pipeline.run_fulfillment_cycle(session, sync=False, client=api, web=web_fwd_ok, now=later + timedelta(minutes=11))
    assert o_flow.fulfillment_state == "forwarder_pushed"


def test_pipeline_retry_and_diagnostic_dry_run_on_pending_order(session, notifications):
    from app.fulfillment import pipeline
    from app.fulfillment.miaoshou_web import WebResult

    # 1. PENDING 模拟订单只读诊断：不改状态、不下单，返回完整匹配与预览
    pending = _make_order(platform_status="PENDING")
    session.add(pending)
    session.commit()
    web_diag = FakeWebClient([
        WebResult("preview_ok", "预览通过", {"sumPaymentCny": 6.0, "shippingCny": 0.0, "addressMatched": "测试仓库"})
    ])
    diag = pipeline.run_fulfillment_cycle(
        session, sync=False, dry_run=True, order_sn="DEMO0000000001", client=FakeOpenAPIClient(), web=web_diag, now=NOW
    )
    assert pending.fulfillment_state is None
    assert session.query(PurchaseOrder).count() == 0
    assert diag["details"][0]["actionable"] is False
    assert diag["details"][0]["preview"]["state"] == "preview_ok"

    # 2. 买家留言拦截后，retry_order(override_buyer_message=True) 放行成功
    msg_order = Order(
        package_id="P_MSG",
        order_sn="SN_MSG",
        platform="shopee",
        site="TW",
        shop_id=8800001,
        platform_status="READY_TO_SHIP",
        escrow_amount=400.0,
        raw={
            "orderInfo": {"opOrderId": 3001, "platformOrderSn": "SN_MSG", "platformOrderStatus": "READY_TO_SHIP", "buyerMessage": "請盡快出貨"},
            "items": [{"opOrderItemId": "ITM", "platformItemId": "70000000010", "skuSubName": "淺藍棉繩", "quantity": 1}],
        },
    )
    session.add(msg_order)
    session.commit()
    pipeline.run_fulfillment_cycle(session, sync=False, client=FakeOpenAPIClient(), web=FakeWebClient([]), now=NOW)
    assert msg_order.fulfillment_state == "blocked"

    pipeline.retry_order(session, msg_order.id, override_buyer_message=True)
    web_ok = FakeWebClient([WebResult("ordered", "ok", {"purchaseOrderSns": ["PO_MSG"], "sumPaymentCny": 12.0, "shippingCny": 5.0, "items": []})])
    pipeline.run_fulfillment_cycle(session, sync=False, client=FakeOpenAPIClient(), web=web_ok, now=NOW)
    assert msg_order.fulfillment_state == "awaiting_payment"


# ---------- 步骤 6：定时作业、CLI 与 HTTP 接口 ----------


def test_pipeline_passes_profit_params_and_does_not_double_count_synced_shipping(session):
    from datetime import timedelta
    from app.fulfillment import pipeline
    from app.fulfillment.miaoshou_web import WebResult

    order = _make_order(platform_status="READY_TO_SHIP", escrow_amount=400.0)
    session.add(order)
    session.commit()

    api = FakeOpenAPIClient()
    web = FakeWebClient([WebResult("preview_ok", "ok", {"sumPaymentCny": 12.0})])
    pipeline.run_fulfillment_cycle(session, sync=False, dry_run=True, client=api, web=web, now=NOW)
    _, kwargs = web.calls[0]
    assert kwargs["escrow_cny"] == round(400.0 / 5.0, 2)
    assert kwargs["forwarder_fee_cny"] == 2.0
    assert kwargs["min_profit_cny"] == 0.0

    # 从 waiting_forwarder 恢复推示例物流时，不应重复计入 synced_shipping
    order.fulfillment_state = "waiting_forwarder"
    order.logistics_no = "TW99887766"
    order.fulfillment_meta = {"resume_state": "waybill_ready", "run_after": (NOW - timedelta(minutes=1)).timestamp()}
    session.commit()

    web2 = FakeWebClient([WebResult("confirmed", "已推示例物流")])
    res2 = pipeline.run_fulfillment_cycle(session, sync=False, client=api, web=web2, now=NOW)
    assert res2["forwarder_pushed"] == 1
    assert res2["synced_shipping"] == 0


def test_fulfillment_http_endpoints_and_auth(session, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import routes
    from app.config import Settings
    from app.fulfillment import pipeline
    from app.fulfillment.miaoshou_web import WebResult
    from app.web import auth

    order = _make_order(platform_status="READY_TO_SHIP")
    order.fulfillment_state = "blocked"
    order.fulfillment_meta = {"last_error": "需确认"}
    session.add(order)
    session.commit()

    fake_api = FakeOpenAPIClient()
    fake_web = FakeWebClient([WebResult("preview_ok", "预览通过", {"sumPaymentCny": 12.0})])
    monkeypatch.setattr(pipeline, "MiaoshouClient", lambda: fake_api)
    monkeypatch.setattr(pipeline, "MiaoshouWebClient", lambda: fake_web)
    monkeypatch.setattr(auth, "get_settings", lambda: Settings(app_access_token="tok-123"))

    app = FastAPI()
    app.add_middleware(auth.AccessMiddleware)
    app.include_router(routes.router)

    def _override_session():
        yield session

    app.dependency_overrides[routes.get_session] = _override_session
    local_client = TestClient(app, client=("127.0.0.1", 50000))
    remote_client = TestClient(app, client=("10.0.0.5", 50000))

    assert remote_client.get("/api/fulfillment/orders").status_code == 401
    assert local_client.post("/api/fulfillment/orders/999999/retry", json={}).status_code == 404

    retry_resp = local_client.post(f"/api/fulfillment/orders/{order.id}/retry", json={"override_buyer_message": True})
    assert retry_resp.status_code == 200
    assert retry_resp.json()["fulfillment_state"] == "detected"

    run_resp = local_client.post("/api/fulfillment/run", json={"sync": False, "dry_run": True})
    assert run_resp.status_code == 200
    assert run_resp.json()["details"][0]["preview"]["state"] == "preview_ok"

    orders_resp = local_client.get("/api/fulfillment/orders")
    assert orders_resp.status_code == 200
    assert orders_resp.json()[0]["order_sn"] == "DEMO0000000001"


def test_fulfillment_cli_status_and_run(session_factory, capsys):
    import json
    from app.fulfillment.__main__ import main
    from app.fulfillment.miaoshou_web import WebResult

    with session_factory() as s:
        s.add(_make_order(platform_status="READY_TO_SHIP"))
        s.commit()

    api = FakeOpenAPIClient()
    web = FakeWebClient([
        WebResult("ok", "会话正常", {"account": {"accountName": "stefan_chiang"}, "addressMatched": True, "forwarderBound": False}),
        WebResult("preview_ok", "预览通过", {"sumPaymentCny": 12.0}),
    ])
    rc1 = main(["status", "--check-web"], session_factory=session_factory, client=api, web=web)
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["orders"][0]["order_sn"] == "DEMO0000000001"
    assert out1["web_session"]["state"] == "ok"

    rc2 = main(["run", "--dry-run", "--no-sync"], session_factory=session_factory, client=api, web=web)
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["details"][0]["preview"]["state"] == "preview_ok"


def test_pipeline_early_waybill_retry_and_direct_ship_fallback(session, monkeypatch):
    from datetime import timedelta
    from app import pricing
    from app.channels.miaoshou.client import MiaoshouError
    from app.fulfillment import pipeline
    from app.fulfillment.miaoshou_web import WebResult

    # 1. paid_waiting_ship 申请运单号首次失败：停留 paid_waiting_ship、记录 waybill_errors=1 与冷却，冷却后重试成功
    class FlakyWaybillAPI(FakeOpenAPIClient):
        def __init__(self):
            super().__init__()
            self.fail_once = True

        def call(self, path, body=None):
            if path.endswith("tracking_no/batch_apply") and self.fail_once:
                self.fail_once = False
                self.calls.append((path, body))
                raise MiaoshouError(path, "busy", "暂时不可申请")
            return super().call(path, body)

    o_retry = _make_order(order_sn="SN_RETRY_WB", platform_status="READY_TO_SHIP")
    o_retry.fulfillment_state = "awaiting_payment"
    session.add(o_retry)
    session.flush()
    session.add(PurchaseOrder(order_id=o_retry.id, op_order_item_id="IT_R", purchase_sn="PO_R", status="ordered"))
    session.commit()

    api_flaky = FlakyWaybillAPI()
    web_wait_send = FakeWebClient([
        WebResult("ok", "ok", {"records": [{"purchaseOrderSn": "PO_R", "purchaseOrderStatus": "wait_send", "waybillCode": ""}]})
    ])
    res_fail = pipeline.run_fulfillment_cycle(session, sync=False, order_sn="SN_RETRY_WB", client=api_flaky, web=web_wait_send, now=NOW)
    session.commit()
    assert o_retry.fulfillment_state == "paid_waiting_ship"
    assert o_retry.logistics_no is None
    assert o_retry.fulfillment_meta["waybill_errors"] == 1
    assert o_retry.fulfillment_meta["run_after"] > NOW.timestamp()
    assert res_fail["details"][0]["action"] == "retry"

    # 冷却期满后重试成功拿到运单号
    web_wait_send2 = FakeWebClient([
        WebResult("ok", "ok", {"records": [{"purchaseOrderSn": "PO_R", "purchaseOrderStatus": "wait_send", "waybillCode": ""}]})
    ])
    res_ok = pipeline.run_fulfillment_cycle(
        session, sync=False, order_sn="SN_RETRY_WB", client=api_flaky, web=web_wait_send2, now=NOW + timedelta(seconds=130)
    )
    session.commit()
    assert o_retry.fulfillment_state == "paid_waiting_ship"
    assert o_retry.logistics_no == "TW99887766"
    assert res_ok["waybills_applied"] == 1

    # 2. 同一轮内付款并发货（直接带出 waybillCode）：仍在 domestic_shipped 正常申请运单号并推货代
    o_direct = Order(
        package_id="900004",
        order_sn="SN_DIRECT",
        platform="shopee",
        site="TW",
        shop_id=8800001,
        platform_status="READY_TO_SHIP",
        fulfillment_state="awaiting_payment",
        raw={"orderInfo": {"opOrderId": 4001}, "items": []},
    )
    session.add(o_direct)
    session.flush()
    session.add(PurchaseOrder(order_id=o_direct.id, op_order_item_id="IT_D", purchase_sn="PO_D", status="ordered"))
    session.commit()

    api_direct = FakeOpenAPIClient(waybill="TW_DIRECT_1")
    web_direct = FakeWebClient([
        WebResult("ok", "ok", {"records": [{"purchaseOrderSn": "PO_D", "purchaseOrderStatus": "has_send", "waybillCode": "SF990011", "logisticsName": "顺丰"}]}),
        WebResult("confirmed", "已推模拟物流", {"forwarder": {"forwarderName": "模拟物流"}}),
    ])
    res_direct = pipeline.run_fulfillment_cycle(session, sync=False, order_sn="SN_DIRECT", client=api_direct, web=web_direct, now=NOW)
    session.commit()
    assert res_direct["waybills_applied"] == 1 and res_direct["forwarder_pushed"] == 1
    assert o_direct.fulfillment_state == "forwarder_pushed"
    assert o_direct.logistics_no == "TW_DIRECT_1"

    # 3. auto_apply_waybill=False 时，paid_waiting_ship 不调用 tracking_no/apply
    orig_load_site = pricing.load_site
    monkeypatch.setattr(
        pricing,
        "load_site",
        lambda site, *a, **kw: {
            **orig_load_site(site, *a, **kw),
            "fulfillment": {**(orig_load_site(site, *a, **kw).get("fulfillment") or {}), "auto_apply_waybill": False},
        },
    )
    o_no_auto = Order(
        package_id="900005",
        order_sn="SN_NO_AUTO",
        platform="shopee",
        site="TW",
        shop_id=8800001,
        platform_status="READY_TO_SHIP",
        fulfillment_state="awaiting_payment",
        raw={"orderInfo": {"opOrderId": 4002}, "items": []},
    )
    session.add(o_no_auto)
    session.flush()
    session.add(PurchaseOrder(order_id=o_no_auto.id, op_order_item_id="IT_N", purchase_sn="PO_N", status="ordered"))
    session.commit()

    api_no_auto = FakeOpenAPIClient()
    web_no_auto = FakeWebClient([
        WebResult("ok", "ok", {"records": [{"purchaseOrderSn": "PO_N", "purchaseOrderStatus": "wait_send", "waybillCode": ""}]})
    ])
    res_no_auto = pipeline.run_fulfillment_cycle(session, sync=False, order_sn="SN_NO_AUTO", client=api_no_auto, web=web_no_auto, now=NOW)
    session.commit()
    assert o_no_auto.fulfillment_state == "paid_waiting_ship"
    assert o_no_auto.logistics_no is None
    assert res_no_auto["waybills_applied"] == 0
    assert not any(path.endswith("tracking_no/batch_apply") for path, _ in api_no_auto.calls)


def test_actionable_age_check_converts_utc_now_to_china_time():
    from datetime import UTC
    from app.fulfillment import matcher

    order = _make_order(platform_status="READY_TO_SHIP")
    order.ordered_at = datetime(2015, 12, 16, 16, 45, 0)  # 北京时间（naive）
    cfg = {
        "auto_purchase_enabled": True,
        "actionable_platform_statuses": ["READY_TO_SHIP"],
        "min_order_age_minutes": 30,
    }

    ok_early, reason = matcher.check_order_actionable(order, cfg, datetime(2015, 12, 16, 9, 0, 0, tzinfo=UTC))
    assert ok_early is False and "未满冷静期" in reason

    ok_ready, _ = matcher.check_order_actionable(order, cfg, datetime(2015, 12, 16, 9, 20, 0, tzinfo=UTC))
    assert ok_ready is True


def test_miaoshou_keepalive_dedup_notify_and_auto_resume(session, notifications):
    from datetime import UTC, timedelta
    from app.fulfillment import pipeline
    from app.fulfillment.miaoshou_web import WebResult

    order = _make_order(order_sn="SN_KA_WAIT", platform_status="READY_TO_SHIP")
    order.fulfillment_state = "waiting_login"
    order.fulfillment_meta = {"resume_state": "matched", "run_after": (NOW + timedelta(minutes=30)).timestamp()}
    session.add(order)
    session.commit()

    t0 = datetime(2015, 12, 27, 2, 0, 0, tzinfo=UTC)
    # 1. 首次保活正常：不发通知
    r1 = pipeline.keepalive_miaoshou_session(
        session,
        web=FakeWebClient([WebResult("ok", "保活成功", {"valid1688Count": 1})]),
        now=t0,
    )
    assert r1["state"] == "ok" and r1["notified"] is False and r1["resumed_orders"] == 1
    assert order.fulfillment_meta.get("run_after") is None
    assert notifications == []

    # 2. 掉线：发 1 条 [待登录妙手]
    r2 = pipeline.keepalive_miaoshou_session(
        session,
        web=FakeWebClient([WebResult("waiting_login", "登录态失效", {"loginPageOpen": True})]),
        now=t0 + timedelta(minutes=20),
    )
    assert r2["state"] == "waiting_login" and r2["notified"] is True
    assert len(notifications) == 1 and "[待登录妙手]" in notifications[0][1]

    # 3. 20 分钟后仍掉线：去重不刷屏
    r3 = pipeline.keepalive_miaoshou_session(
        session,
        web=FakeWebClient([WebResult("waiting_login", "登录态失效", {"loginPageOpen": True})]),
        now=t0 + timedelta(minutes=40),
    )
    assert r3["state"] == "waiting_login" and r3["notified"] is False
    assert len(notifications) == 1

    # 4. 超过 4 小时仍掉线：再提醒一次
    r4 = pipeline.keepalive_miaoshou_session(
        session,
        web=FakeWebClient([WebResult("waiting_login", "登录态失效", {"loginPageOpen": True})]),
        now=t0 + timedelta(minutes=20, hours=4),
    )
    assert r4["state"] == "waiting_login" and r4["notified"] is True
    assert len(notifications) == 2

    # 5. 人工完成后恢复：发送 [妙手会话已恢复] 并清除 waiting_login 订单冷却
    order.fulfillment_meta = {"resume_state": "matched", "run_after": (t0 + timedelta(hours=10)).timestamp()}
    session.commit()
    r5 = pipeline.keepalive_miaoshou_session(
        session,
        web=FakeWebClient([WebResult("ok", "保活成功", {"valid1688Count": 1})]),
        now=t0 + timedelta(minutes=30, hours=4),
    )
    assert r5["state"] == "ok" and r5["notified"] is True and r5["resumed_orders"] == 1
    assert order.fulfillment_meta.get("run_after") is None
    assert len(notifications) == 3 and "[妙手会话已恢复]" in notifications[2][1]


def test_fulfillment_keepalive_http_and_cli_and_job_registration(session, session_factory, monkeypatch, capsys):
    import json
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app import jobs, scheduler
    from app.api import routes
    from app.config import Settings
    from app.fulfillment import pipeline
    from app.fulfillment.__main__ import main
    from app.fulfillment.miaoshou_web import WebResult
    from app.web import auth

    _ = jobs
    assert "miaoshou.keepalive" in scheduler.JOBS
    assert scheduler.JOBS["miaoshou.keepalive"].interval_minutes == 20.0

    fake_web = FakeWebClient([
        WebResult("ok", "保活成功", {"valid1688Count": 1}),
        WebResult("ok", "保活成功", {"valid1688Count": 1}),
    ])
    monkeypatch.setattr(pipeline, "MiaoshouWebClient", lambda: fake_web)
    monkeypatch.setattr(auth, "get_settings", lambda: Settings(app_access_token="tok-123"))

    app = FastAPI()
    app.add_middleware(auth.AccessMiddleware)
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_session] = lambda: (yield session)

    local_client = TestClient(app, client=("127.0.0.1", 50000))
    remote_client = TestClient(app, client=("10.0.0.5", 50000))

    assert remote_client.post("/api/fulfillment/keepalive").status_code == 401
    resp = local_client.post("/api/fulfillment/keepalive")
    assert resp.status_code == 200 and resp.json()["state"] == "ok"

    rc = main(["keepalive", "--no-notify"], session_factory=session_factory, web=fake_web)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "ok"


def test_apply_shopee_waybill_uses_batch_apply_with_dropoff_and_surfaces_errors():
    from app.channels.miaoshou.client import MiaoshouError
    from app.fulfillment import pipeline

    order = _make_order(order_sn="SN_BATCH_WB", platform_status="READY_TO_SHIP")
    api = FakeOpenAPIClient(waybill="TWDEMO00000001")
    assert pipeline.apply_shopee_waybill(api, order) == "TWDEMO00000001"
    assert order.logistics_no == "TWDEMO00000001"
    path, body = api.calls[-1]
    assert path == "/open/v1/order/package/logistics/tracking_no/batch_apply"
    assert body == {"opOrderPackageIds": [int(order.package_id)], "shippingMethod": "dropoff"}

    class ErrorBatchClient:
        def call(self, path, body):
            return {"trackingNoInfos": [], "errors": [{"errCode": "E1", "errMsg": "详细错误原因"}]}

    order2 = _make_order(order_sn="SN_BATCH_ERR", platform_status="READY_TO_SHIP")
    with pytest.raises(MiaoshouError) as exc_info:
        pipeline.apply_shopee_waybill(ErrorBatchClient(), order2)
    assert exc_info.value.code == "E1"
    assert "详细错误原因" in exc_info.value.reason


def test_apply_shopee_waybill_rechecks_package_info_after_timeout(monkeypatch):
    import httpx
    from app.channels.miaoshou.client import MiaoshouError
    from app.fulfillment import pipeline

    monkeypatch.setattr(pipeline, "WAYBILL_TIMEOUT_RECHECK_WAIT", 0)

    # 1. 网关超时但下游其实已出单：回查拿到运单号并写回
    class GatewayTimeoutThenFound:
        def __init__(self):
            self.calls = []

        def call(self, path, body):
            self.calls.append((path, body))
            if path.endswith("tracking_no/batch_apply"):
                raise MiaoshouError(path, "httpGatewayTimeout", "下游服务响应超时")
            if path.endswith("get_package_info"):
                return {"orderPackageInfo": {"logisticsNo": "TWDEMO00000001"}}
            raise AssertionError(path)

    order1 = _make_order(order_sn="SN_GW_TIMEOUT", platform_status="READY_TO_SHIP")
    c1 = GatewayTimeoutThenFound()
    assert pipeline.apply_shopee_waybill(c1, order1) == "TWDEMO00000001"
    assert order1.logistics_no == "TWDEMO00000001"
    assert [p for p, _ in c1.calls] == [pipeline.APPLY_WAYBILL, pipeline.PACKAGE_INFO]

    # 2. httpx.ReadTimeout 且回查仍为空：转为 MiaoshouError(code="timeout")
    class ReadTimeoutThenEmpty:
        def call(self, path, body):
            if path.endswith("tracking_no/batch_apply"):
                raise httpx.ReadTimeout("timed out")
            return {"orderPackageInfo": {"logisticsNo": None}}

    order2 = _make_order(order_sn="SN_HTTP_TIMEOUT", platform_status="READY_TO_SHIP")
    with pytest.raises(MiaoshouError) as exc2:
        pipeline.apply_shopee_waybill(ReadTimeoutThenEmpty(), order2)
    assert exc2.value.code == "timeout"
    assert order2.logistics_no is None

    # 3. 非超时错误：不触发 get_package_info，原样抛出
    class NonTimeoutError:
        def __init__(self):
            self.calls = []

        def call(self, path, body):
            self.calls.append(path)
            raise MiaoshouError(path, "fail", "参数校验不通过")

    order3 = _make_order(order_sn="SN_NON_TIMEOUT", platform_status="READY_TO_SHIP")
    c3 = NonTimeoutError()
    with pytest.raises(MiaoshouError) as exc3:
        pipeline.apply_shopee_waybill(c3, order3)
    assert exc3.value.code == "fail"
    assert c3.calls == [pipeline.APPLY_WAYBILL]
