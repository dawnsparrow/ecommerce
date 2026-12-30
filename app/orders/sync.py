"""订单同步：定时从妙手拉取最近的订单包裹，新订单和临近最迟发货时间的订单发提醒。

妙手的订单接口一次最多查 15 天、每页最多 200 条；没有数据时返回的是失败（“没有符合条件的数据”）。
首次接入店铺时请核对订单字段映射。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.channels.miaoshou.client import MiaoshouClient, MiaoshouError
from app.models import Order
from app.notify import wecom

log = logging.getLogger(__name__)

PACKAGE_LIST = "/open/v1/order/package/fetch/search_package_list"
NO_DATA = "没有符合条件的数据"
WINDOW_DAYS = 14
PAGE_SIZE = 100
DEADLINE_WARNING_HOURS = 24
FORMAT = "%Y-%m-%d %H:%M:%S"
MIAOSHOU_TZ = timezone(timedelta(hours=8))


def _miaoshou_now(now: datetime | None = None) -> datetime:
    """妙手开放平台的查询窗口与返回时间均使用北京时间（UTC+8，无时区 naive 表示）。"""
    if now is None:
        return datetime.now(MIAOSHOU_TZ).replace(tzinfo=None)
    if now.tzinfo is not None:
        return now.astimezone(MIAOSHOU_TZ).replace(tzinfo=None)
    return now


def parse_time(value) -> datetime | None:
    if value in (None, "", 0, "0"):
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            number = float(value)
            return datetime.fromtimestamp(number / 1000 if number > 1e11 else number, tz=MIAOSHOU_TZ).replace(tzinfo=None)
        return datetime.strptime(str(value)[:19], FORMAT)
    except (ValueError, OSError):
        return None


def _number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fetch_packages(client: MiaoshouClient, now: datetime | None = None) -> list[dict]:
    """最近两周内有变动的订单包裹。"""
    end = _miaoshou_now(now) - timedelta(seconds=10)  # 结束时间不能晚于妙手的当前时间
    body = {
        "pageSize": PAGE_SIZE,
        "gmtModifiedFrom": (end - timedelta(days=WINDOW_DAYS)).strftime(FORMAT),
        "gmtModifiedTo": end.strftime(FORMAT),
    }
    packages, page = [], 1
    while True:
        try:
            data = client.call(PACKAGE_LIST, {**body, "page": page})
        except MiaoshouError as exc:
            if NO_DATA in exc.reason:
                break
            raise
        rows = data.get("orderPackageList") or []
        packages += rows
        if len(rows) < PAGE_SIZE or page >= 20:
            break
        page += 1
    return packages


def _apply(order: Order, package: dict) -> None:
    info = package.get("orderInfo") or {}
    items = package.get("orderItems") or package.get("itemList") or package.get("items") or []
    order.platform = str(package.get("platform") or info.get("platform") or "")
    order.site = str(package.get("site") or info.get("site") or "")
    order.shop_id = int(package.get("shopId") or info.get("shopId") or 0)
    order.order_sn = str(info.get("platformOrderSn") or "")
    order.platform_status = str(info.get("platformOrderStatus") or "")
    order.package_status = str(package.get("appPackageStatusText") or package.get("appPackageStatus") or "")
    order.app_package_status = str(package.get("appPackageStatus") or "") or None
    order.logistics_no = str(package.get("logisticsNo") or "") or None
    order.currency = str(info.get("currency") or "")
    order.pay_amount = _number(info.get("payAmount"))
    order.escrow_amount = _number(info.get("escrowAmount"))
    order.commission_fee = _number(info.get("commissionFee"))
    order.ordered_at = parse_time(info.get("gmtOrderStart"))
    order.ship_by = parse_time(info.get("gmtLastDelivery"))
    order.shipped_at = parse_time(info.get("gmtDelivery"))
    order.cancelled_at = parse_time(info.get("gmtRefund"))
    order.summary = "；".join(
        f"{i.get('title') or ''} {i.get('skuSubName') or ''} ×{i.get('quantity') or 1}".strip() for i in items if isinstance(i, dict)
    )[:1000]
    order.raw = package


def _is_open(order: Order) -> bool:
    return order.shipped_at is None and order.cancelled_at is None


def sync_orders(session: Session, client: MiaoshouClient | None = None, now: datetime | None = None) -> dict:
    """拉取并保存订单。返回 {"new": 新订单数, "warned": 发了发货预警的订单数, "total": 本次拉到的包裹数}。"""
    now = _miaoshou_now(now)
    packages = fetch_packages(client or MiaoshouClient(), now)
    new = warned = 0
    for package in packages:
        package_id = str(package.get("opOrderPackageId") or "")
        if not package_id:
            continue
        order = session.scalar(select(Order).where(Order.package_id == package_id))
        created = order is None
        if created:
            order = Order(package_id=package_id)
            session.add(order)
        _apply(order, package)
        if created:
            new += 1
            deadline = f"\n最迟发货：{order.ship_by:%m-%d %H:%M}" if order.ship_by else ""
            amount = f"{order.pay_amount:g} {order.currency}" if order.pay_amount is not None else "金额未知"
            wecom.send_text(f"[新订单] {order.order_sn}（{amount}）\n{order.summary or '商品信息缺失'}{deadline}", order.platform or None)
    session.flush()
    for order in session.scalars(select(Order).where(Order.deadline_warned.is_(False), Order.ship_by.is_not(None))):
        if _is_open(order) and order.ship_by - now <= timedelta(hours=DEADLINE_WARNING_HOURS):
            left = order.ship_by - now
            state = "已超过最迟发货时间" if left.total_seconds() < 0 else f"距最迟发货还有 {left.total_seconds() / 3600:.0f} 小时"
            wecom.send_text(f"[发货预警] {order.order_sn} {state}（{order.ship_by:%m-%d %H:%M}）\n{order.summary}", order.platform or None)
            order.deadline_warned = True
            warned += 1
    session.flush()
    return {"new": new, "warned": warned, "total": len(packages)}
