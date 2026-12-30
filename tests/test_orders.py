"""订单同步（用假的妙手客户端）。"""
from datetime import datetime, timedelta, timezone

import pytest

from app.channels.miaoshou.client import MiaoshouError
from app.models import Order
from app.orders import sync

NOW = datetime(2015, 11, 14, 12, 0, 0)


def package(package_id="P1", sn="SN1", ship_by="2015-11-17 23:59:59", shipped=None, cancelled=None, quantity=2):
    return {
        "platform": "shopee", "site": "TW", "shopId": 8800001, "opOrderPackageId": package_id, "appPackageStatusText": "待处理",
        "orderInfo": {"platformOrderSn": sn, "platformOrderStatus": "READY_TO_SHIP", "currency": "TWD", "payAmount": "500.00",
                      "escrowAmount": "400.0", "commissionFee": "50.00", "gmtOrderStart": "2015-11-14 09:30:00",
                      "gmtLastDelivery": ship_by, "gmtDelivery": shipped, "gmtRefund": cancelled},
        "orderItems": [{"title": "亞麻混紡素色抱枕套", "skuSubName": "米白色,40x40cm", "quantity": quantity}],
    }


class FakeClient:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def call(self, path, body):
        self.calls.append(body)
        if body["page"] > len(self.pages) or not self.pages[body["page"] - 1]:
            raise MiaoshouError(path, "fail", "没有符合条件的数据")
        return {"orderPackageList": self.pages[body["page"] - 1]}


def test_no_orders_is_not_an_error(session, notifications):
    assert sync.sync_orders(session, FakeClient([]), NOW) == {"new": 0, "warned": 0, "total": 0}
    assert notifications == []


def test_new_order_is_saved_and_announced_once(session, notifications):
    client = FakeClient([[package()]])
    assert sync.sync_orders(session, client, NOW)["new"] == 1
    order = session.query(Order).one()
    assert (order.order_sn, order.pay_amount, order.escrow_amount, order.shop_id) == ("SN1", 500.0, 400.0, 8800001)
    assert order.ship_by == datetime(2015, 11, 17, 23, 59, 59) and "米白色,40x40cm ×2" in order.summary
    platform, text = notifications[0]
    assert platform == "shopee" and "新订单" in text and "SN1" in text and "11-17 23:59" in text
    assert sync.sync_orders(session, client, NOW)["new"] == 0 and len(notifications) == 1  # 再同步不重复提醒
    window = client.calls[0]
    assert window["gmtModifiedTo"] < NOW.strftime(sync.FORMAT)  # 结束时间不能晚于当前时间
    assert (NOW - datetime.strptime(window["gmtModifiedFrom"], sync.FORMAT)).days <= 15  # 接口限制 15 天


def test_deadline_warning_fires_once_for_unshipped_orders_only(session, notifications):
    client = FakeClient([[
        package("P1", "SOON", ship_by="2015-11-15 06:00:00"),
        package("P2", "LATE", ship_by="2015-11-14 08:00:00"),
        package("P3", "SHIPPED", ship_by="2015-11-15 06:00:00", shipped="2015-11-14 10:00:00"),
        package("P4", "CANCELLED", ship_by="2015-11-15 06:00:00", cancelled="2015-11-14 10:00:00"),
        package("P5", "FAR", ship_by="2015-11-20 06:00:00"),
    ]])
    assert sync.sync_orders(session, client, NOW)["warned"] == 2
    warnings = [text for _, text in notifications if "发货预警" in text]
    assert any("SOON" in t and "还有 18 小时" in t for t in warnings) and any("LATE" in t and "已超过" in t for t in warnings)
    assert sync.sync_orders(session, client, NOW)["warned"] == 0


def test_status_changes_update_the_existing_order(session, notifications):
    sync.sync_orders(session, FakeClient([[package()]]), NOW)
    sync.sync_orders(session, FakeClient([[package(shipped="2015-11-15 10:00:00")]]), NOW)
    order = session.query(Order).one()
    assert order.shipped_at == datetime(2015, 11, 15, 10, 0, 0)


def test_other_api_failures_are_raised(session):
    class Broken:
        def call(self, path, body):
            raise MiaoshouError(path, "appNoPermission", "应用无权限访问该接口")

    with pytest.raises(MiaoshouError):
        sync.sync_orders(session, Broken(), NOW)


def test_paging_collects_every_page(session, notifications):
    first = [package(f"P{i}", f"SN{i}") for i in range(sync.PAGE_SIZE)]
    client = FakeClient([first, [package("LAST", "SNLAST")]])
    assert sync.sync_orders(session, client, NOW) == {"new": sync.PAGE_SIZE + 1, "warned": 0, "total": sync.PAGE_SIZE + 1}


@pytest.mark.parametrize("value,expected", [("2015-11-14 09:30:00", datetime(2015, 11, 14, 9, 30)), (None, None), ("", None), ("乱码", None)])
def test_parse_time(value, expected):
    assert sync.parse_time(value) == expected


def test_fetch_packages_uses_china_time_for_aware_now_and_unix_timestamp():
    client = FakeClient([[]])
    aware_us_east = datetime(2015, 12, 16, 7, 18, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert sync.fetch_packages(client, aware_us_east) == []
    window = client.calls[0]
    assert window["gmtModifiedTo"] == "2015-12-16 20:17:50"
    assert window["gmtModifiedFrom"] == "2015-12-02 20:17:50"

    cn_order_ts = int(datetime(2015, 12, 16, 16, 45, 0, tzinfo=sync.MIAOSHOU_TZ).timestamp())
    assert sync.parse_time(cn_order_ts) == datetime(2015, 12, 16, 16, 45, 0)
