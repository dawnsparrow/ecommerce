"""Shopee 台湾站自动下单与履约全链路状态机。

状态流转：
  detected → matched → ordering → awaiting_payment → paid_waiting_ship
           → domestic_shipped → waybill_ready → forwarder_pushed → completed
挂起/终结态：blocked / needs_check / waiting_login / waiting_forwarder / cancelled
"""
from __future__ import annotations

import hashlib
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import pricing
from app.channels.miaoshou.client import MiaoshouClient, MiaoshouError
from app.fulfillment import matcher, payment_notice
from app.fulfillment.miaoshou_web import MiaoshouWebClient, WebResult
from app.models import JobState, Order, PurchaseOrder
from app.muse import bridge
from app.notify import wecom
from app.orders import sync as orders_sync

# 单条 tracking_no/apply 无法传 Shopee 专用 shippingMethod，会报「调用接口参数错误」；改用批量接口
APPLY_WAYBILL = "/open/v1/order/package/logistics/tracking_no/batch_apply"
PACKAGE_INFO = "/open/v1/order/package/fetch/get_package_info"
WAYBILL_TIMEOUT_RECHECK_WAIT = 3.0
TERMINAL_STATES = {"completed", "cancelled"}
SUSPENDED_STATES = {"blocked", "needs_check", "waiting_login", "waiting_forwarder"}
CANCELLED_PLATFORM_STATUSES = {"CANCELLED", "IN_CANCEL", "TO_RETURN"}
SHIPPED_PLATFORM_STATUSES = {"SHIPPED", "COMPLETED"}
LEASE_SECONDS = 300
LOGIN_COOLDOWN_SECONDS = 300
FORWARDER_COOLDOWN_SECONDS = 600
RETRY_COOLDOWN_SECONDS = 60
KEEPALIVE_JOB_NAME = "miaoshou.keepalive"
KEEPALIVE_RENOTIFY_SECONDS = 4 * 3600


def _now_utc(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now if now.tzinfo is not None else now.astimezone(UTC)


def _notify_once(order: Order, tag: str, body: str) -> bool:
    meta = dict(order.fulfillment_meta or {})
    digest = hashlib.sha1(f"{tag}:{body}".encode("utf-8")).hexdigest()[:12]
    key = f"{order.fulfillment_state or ''}:{digest}"
    if meta.get("last_notified_key") == key:
        return False
    prefix = f"{tag} {order.order_sn}\n"
    limit = wecom.MAX_TEXT_BYTES - len(prefix.encode("utf-8"))
    sent = [wecom.send_text(prefix + part, order.platform or None) for part in wecom.text_chunks(body, limit)]
    meta["last_notified_key"] = key
    order.fulfillment_meta = meta
    return bool(sent) and all(sent)


def _set_meta(order: Order, **updates) -> None:
    meta = dict(order.fulfillment_meta or {})
    for key, val in updates.items():
        if val is None:
            meta.pop(key, None)
        else:
            meta[key] = val
    order.fulfillment_meta = meta


def _suspend(
    order: Order,
    state: str,
    *,
    reason: str,
    notify_tag: str,
    now: datetime,
    cooldown_sec: int = 0,
    resume_state: str | None = None,
) -> None:
    order.fulfillment_state = state
    run_after = (now + timedelta(seconds=cooldown_sec)).timestamp() if cooldown_sec > 0 else None
    _set_meta(
        order,
        claim=None,
        run_after=run_after,
        last_error=reason,
        resume_state=resume_state,
    )
    _notify_once(order, notify_tag, reason)


def _acquire_lease(session: Session, order: Order, now: datetime, *, state: str = "ordering") -> str | None:
    """用条件更新原子抢占租约，防止内置调度与外部 bot 并发重入。"""
    expected_state = order.fulfillment_state
    if expected_state in {"ordering", "pushing_forwarder"}:
        return None
    claim = uuid4().hex
    meta = dict(order.fulfillment_meta or {})
    meta["claim"] = claim
    meta["run_after"] = (now + timedelta(seconds=LEASE_SECONDS)).timestamp()
    session.flush()
    cond = Order.fulfillment_state.is_(None) if expected_state is None else Order.fulfillment_state == expected_state
    changed = (
        session.execute(
            update(Order)
            .where(Order.id == order.id, cond)
            .values(fulfillment_state=state, fulfillment_meta=meta)
            .execution_options(synchronize_session=False)
        ).rowcount
    )
    if changed != 1:
        return None
    session.refresh(order)
    return claim


def _resume_state_for(session: Session, order: Order) -> str:
    meta = order.fulfillment_meta or {}
    saved = meta.get("resume_state")
    if saved and saved not in SUSPENDED_STATES and saved not in TERMINAL_STATES and saved != "ordering":
        return str(saved)
    pos = list(session.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id)))
    if any(po.tracking_no for po in pos):
        return "waybill_ready" if order.logistics_no else "domestic_shipped"
    if any(po.purchase_sn for po in pos):
        return "paid_waiting_ship" if all(po.status == "paid" for po in pos) else "awaiting_payment"
    return "detected"


def _handle_cancellation(session: Session, order: Order) -> dict | None:
    status = (order.platform_status or "").upper()
    if order.cancelled_at is None and status not in CANCELLED_PLATFORM_STATUSES:
        return None
    prev = order.fulfillment_state
    if prev == "cancelled":
        return {"order_sn": order.order_sn, "state": "cancelled", "action": "skipped"}

    order.fulfillment_state = "cancelled"
    _set_meta(order, claim=None, run_after=None, resume_state=None)
    for po in session.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id)):
        if po.status in {"draft", "ordered"}:
            po.status = "cancelled"

    if prev == "awaiting_payment":
        _notify_once(order, "[订单取消提醒]", "买家已取消订单，1688 采购单尚待付款，切勿付款！")
    elif prev in {"paid_waiting_ship", "domestic_shipped", "waybill_ready", "forwarder_pushed"}:
        _notify_once(order, "[订单取消提醒]", "买家已取消订单，但该单已向 1688 付款，请尽快核对退款或拦截包裹！")
    return {"order_sn": order.order_sn, "state": "cancelled", "action": "cancelled"}


def _handle_shipped(session: Session, order: Order) -> dict | None:
    status = (order.platform_status or "").upper()
    if order.shipped_at is None and status not in SHIPPED_PLATFORM_STATUSES:
        return None
    has_po = session.scalar(select(PurchaseOrder.id).where(PurchaseOrder.order_id == order.id)) is not None
    if order.fulfillment_state and order.fulfillment_state not in TERMINAL_STATES:
        order.fulfillment_state = "completed"
        _set_meta(order, claim=None, run_after=None, resume_state=None)
        return {"order_sn": order.order_sn, "state": "completed", "action": "completed"}
    if has_po and order.fulfillment_state != "completed":
        order.fulfillment_state = "completed"
        return {"order_sn": order.order_sn, "state": "completed", "action": "completed"}
    return {"order_sn": order.order_sn, "state": order.fulfillment_state or "completed", "action": "skipped"}


def _upsert_purchase_orders(session: Session, order: Order, matched_items: list[matcher.MatchedItem]) -> list[PurchaseOrder]:
    rows: list[PurchaseOrder] = []
    for item in matched_items:
        line = item.line
        po = None
        if line.op_order_item_id:
            po = session.scalar(
                select(PurchaseOrder).where(
                    PurchaseOrder.order_id == order.id,
                    PurchaseOrder.op_order_item_id == line.op_order_item_id,
                )
            )
        if po is None:
            po = PurchaseOrder(order_id=order.id, op_order_item_id=line.op_order_item_id or None)
            session.add(po)

        sku = item.sku
        po.platform_item_id = line.platform_item_id or None
        po.platform_sku_id = line.platform_sku_id or None
        po.source_item_id = item.source.source_item_id
        po.source_url = item.source.source_url
        po.source_sku_id = str(sku.get("sourceSkuId") or "") or None
        po.source_spec_id = str(sku.get("sourceSpecId") or sku.get("specId") or "") or None
        po.source_spec = str(sku.get("sourceSkuSubName") or sku.get("skuSubName") or line.sku_sub_name or "")[:255]
        po.quantity = line.quantity
        if item.unit_price_cny is not None:
            po.cost_cny = item.unit_price_cny
        if not po.status:
            po.status = "draft"
        rows.append(po)
    session.flush()
    return rows


def _build_web_items(session: Session, order: Order, matched_items: list[matcher.MatchedItem] | None = None) -> list[dict]:
    if matched_items is not None:
        return [
            {
                "opOrderItemId": m.line.op_order_item_id,
                "platformItemId": m.line.platform_item_id,
                "skuSubName": m.line.sku_sub_name,
                "sourceItemId": m.source.source_item_id,
                "sourceUrl": m.source.source_url,
                "sourceSkuId": str(m.sku.get("sourceSkuId") or ""),
                "sourceSpecId": str(m.sku.get("sourceSpecId") or m.sku.get("specId") or ""),
                "quantity": m.line.quantity,
            }
            for m in matched_items
        ]
    sku_names = {line.op_order_item_id: line.sku_sub_name for line in matcher.extract_order_items(order)}
    pos = list(session.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id).order_by(PurchaseOrder.id)))
    return [
        {
            "opOrderItemId": po.op_order_item_id or "",
            "platformItemId": po.platform_item_id or "",
            "skuSubName": sku_names.get(po.op_order_item_id or "", po.source_spec),
            "sourceItemId": po.source_item_id,
            "sourceUrl": po.source_url or matcher.canonical_1688_url(po.source_item_id),
            "sourceSkuId": po.source_sku_id or "",
            "sourceSpecId": po.source_spec_id or "",
            "quantity": po.quantity,
        }
        for po in pos
    ]


def _match_order_items(
    session: Session,
    order: Order,
    client: MiaoshouClient,
    cfg: dict,
    site_cfg: dict,
    *,
    manual_override: bool,
) -> tuple[list[matcher.MatchedItem] | None, str]:
    lines = matcher.extract_order_items(order)
    if not lines:
        return None, "订单原始数据里缺少商品明细"

    matched_items: list[matcher.MatchedItem] = []
    sku_cache: dict[str, list[dict]] = {}
    for line in lines:
        src = matcher.resolve_source(session, client, order.shop_id, line)
        if src is None:
            return None, f"未能定位商品 {line.platform_item_id or line.title} 的 1688 货源链接"
        if src.source_url not in sku_cache:
            sku_cache[src.source_url] = matcher.fetch_1688_skus(client, src.source_url)
        skus = sku_cache[src.source_url]
        hit = matcher.match_1688_sku(line, skus, source_ref=src.source_ref)
        if not hit.ok or hit.sku is None:
            return None, hit.reason
        raw_price = hit.sku.get("consignPrice") or hit.sku.get("purchasePrice") or hit.sku.get("price")
        unit_price = float(raw_price) if raw_price not in (None, "") else None
        raw_stock = hit.sku.get("stock")
        stock = int(raw_stock) if raw_stock not in (None, "") else None
        matched_items.append(
            matcher.MatchedItem(
                line=line,
                source=src,
                sku=hit.sku,
                unit_price_cny=unit_price,
                shipping_cny=None,
                stock=stock,
            )
        )

    problems = matcher.check_risk_and_profit(order, matched_items, cfg, site_cfg, manual_override=manual_override)
    if problems:
        return None, "；".join(problems)
    return matched_items, ""


def _is_waybill_timeout_error(exc: Exception) -> bool:
    if isinstance(exc, httpx.TimeoutException):
        return True
    if isinstance(exc, MiaoshouError):
        code = str(exc.code or "").lower()
        reason = str(exc.reason or "")
        return "timeout" in code or "504" in code or "超时" in reason or "timeout" in reason.lower()
    return False


def _lookup_package_waybill(client: MiaoshouClient, package_id: int) -> str:
    data = client.call(PACKAGE_INFO, {"opOrderPackageId": package_id})
    pkg = (data.get("orderPackageInfo") if isinstance(data, dict) else None) or (data if isinstance(data, dict) else {})
    return str(pkg.get("logisticsNo") or pkg.get("platformPackageNo") or "").strip()


def apply_shopee_waybill(client: MiaoshouClient, order: Order) -> str:
    """调用妙手开放平台批量接口为包裹申请 Shopee 运单号并写回 order.logistics_no。"""
    if order.logistics_no:
        return order.logistics_no
    package_id = int(order.package_id)
    body: dict = {"opOrderPackageIds": [package_id]}
    if (order.platform or "").lower() == "shopee":
        body["shippingMethod"] = "dropoff"
    try:
        data = client.call(APPLY_WAYBILL, body)
    except (MiaoshouError, httpx.TimeoutException) as exc:
        if not _is_waybill_timeout_error(exc):
            raise
        if WAYBILL_TIMEOUT_RECHECK_WAIT > 0:
            time.sleep(WAYBILL_TIMEOUT_RECHECK_WAIT)
        try:
            waybill = _lookup_package_waybill(client, package_id)
        except Exception:
            waybill = ""
        if waybill:
            order.logistics_no = waybill
            return waybill
        if isinstance(exc, httpx.TimeoutException):
            raise MiaoshouError(APPLY_WAYBILL, "timeout", f"申请运单号请求超时：{exc}") from None
        raise
    if isinstance(data, dict):
        errors = data.get("errors") or []
        if errors:
            err = errors[0] if isinstance(errors[0], dict) else {}
            raise MiaoshouError(
                APPLY_WAYBILL,
                str(err.get("errCode") or "fail"),
                str(err.get("errMsg") or "申请运单号失败"),
            )
        infos = data.get("trackingNoInfos") or []
    else:
        infos = data if isinstance(data, list) else []
    entry = infos[0] if isinstance(infos, list) and infos else (infos if isinstance(infos, dict) else {})
    waybill = str((entry or {}).get("logisticsNo") or (entry or {}).get("platformPackageNo") or "").strip()
    if not waybill:
        raise MiaoshouError(APPLY_WAYBILL, "empty", "申请运单号接口未返回有效运单号")
    order.logistics_no = waybill
    return waybill


def _record_ordered(
    session: Session,
    order: Order,
    res: WebResult,
    *,
    now: datetime,
) -> dict:
    data = res.data or {}
    sns = list(data.get("purchaseOrderSns") or [])
    records = list(data.get("records") or [])
    if not sns and records:
        sns = [str(r["purchaseOrderSn"]) for r in records if isinstance(r, dict) and r.get("purchaseOrderSn")]
    purchase_sn = sns[0] if sns else ""
    pay_url = str(data.get("payUrl") or "")
    shipping_cny = float(data["shippingCny"]) if data.get("shippingCny") is not None else None
    sum_payment = float(data["sumPaymentCny"]) if data.get("sumPaymentCny") is not None else None

    item_map = {str(it.get("opOrderItemId") or ""): it for it in (data.get("items") or []) if isinstance(it, dict)}
    pos = list(session.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id).order_by(PurchaseOrder.id)))
    for idx, po in enumerate(pos):
        item_info = item_map.get(po.op_order_item_id or "") or (list(item_map.values())[idx] if idx < len(item_map) else None)
        if purchase_sn:
            po.purchase_sn = purchase_sn
        if pay_url:
            po.pay_url = pay_url
        if item_info:
            if item_info.get("unitPrice") is not None:
                po.cost_cny = float(item_info["unitPrice"])
            if item_info.get("sellerLoginId"):
                po.seller_login_id = str(item_info["sellerLoginId"])
        if shipping_cny is not None:
            po.shipping_cny = shipping_cny if idx == 0 else 0.0
        po.status = "ordered"
        po.raw = data

    order.fulfillment_state = "awaiting_payment"
    _set_meta(order, claim=None, run_after=None, resume_state=None, last_error=None)

    body, pictures = payment_notice.build(order, data, sns, sum_payment, pay_url)
    if _notify_once(order, "[待付款]", body):
        for number, sources in pictures:
            wecom.send_product_image(sources, f"{order.order_sn} / {number}", order.platform or None)
    return {
        "order_sn": order.order_sn,
        "state": order.fulfillment_state,
        "action": "ordered",
        "purchase_sn": purchase_sn,
        "sum_payment_cny": sum_payment,
    }


def _step_purchase(
    session: Session,
    order: Order,
    cfg: dict,
    site_cfg: dict,
    web: MiaoshouWebClient,
    *,
    matched_items: list[matcher.MatchedItem] | None,
    dry_run: bool,
    now: datetime,
) -> dict:
    if not dry_run:
        if _acquire_lease(session, order, now) is None:
            return {"order_sn": order.order_sn, "state": order.fulfillment_state, "action": "skipped", "reason": "租约已被占用"}
        if bridge.enabled():
            # 先持久化 ordering。等待智能体期间释放 SQLite 写锁，进程中断时留待回查。
            session.commit()

    op_order_id = str(((order.raw or {}).get("orderInfo") or {}).get("opOrderId") or "")
    web_items = _build_web_items(session, order, matched_items)
    exchange_rate = float(site_cfg.get("exchange_rate") or 0.0)
    escrow_cny = round(order.escrow_amount / exchange_rate, 2) if (order.escrow_amount is not None and exchange_rate > 0) else None
    forwarder_fee_cny = float(site_cfg.get("forwarder_fee_cny") or 0.0)
    min_profit_cny = float(cfg.get("min_profit_cny")) if cfg.get("min_profit_cny") is not None else None
    res = web.preview_or_create_1688(
        order_sn=order.order_sn,
        package_id=order.package_id,
        op_order_id=op_order_id,
        shop_id=order.shop_id,
        items=web_items,
        address_keyword=str(cfg.get("forwarder_address_keyword") or ""),
        forwarder_name=str(cfg.get("forwarder_name") or ""),
        max_cost_cny=float(cfg.get("max_cost_cny") or 200.0),
        dry_run=dry_run,
        escrow_cny=escrow_cny,
        forwarder_fee_cny=forwarder_fee_cny,
        min_profit_cny=min_profit_cny,
    )
    if dry_run:
        return {
            "order_sn": order.order_sn,
            "state": order.fulfillment_state or "detected",
            "action": "dry_run",
            "preview": {"state": res.state, "message": res.message, "data": res.data},
        }

    if res.state in {"ordered", "already_ordered"}:
        return _record_ordered(session, order, res, now=now)
    if res.state == "waiting_login":
        _suspend(
            order,
            "waiting_login",
            reason=res.message or "妙手网页登录态失效",
            notify_tag="[待登录妙手]",
            now=now,
            cooldown_sec=LOGIN_COOLDOWN_SECONDS,
            resume_state="matched",
        )
        return {"order_sn": order.order_sn, "state": "waiting_login", "action": "waiting_login", "reason": res.message}
    if res.state == "blocked":
        _suspend(order, "blocked", reason=res.message or "妙手下单被拦截", notify_tag="[需人工核对]", now=now)
        return {"order_sn": order.order_sn, "state": "blocked", "action": "blocked", "reason": res.message}

    _suspend(
        order,
        "needs_check",
        reason=res.message or "1688 建单状态不确定，请先核查妙手与 1688 订单",
        notify_tag="[需人工核对]",
        now=now,
    )
    return {"order_sn": order.order_sn, "state": "needs_check", "action": "needs_check", "reason": res.message}


def _step_sync_shipping(
    session: Session,
    order: Order,
    web: MiaoshouWebClient,
    *,
    dry_run: bool,
    now: datetime,
) -> tuple[dict, bool]:
    res = web.sync_purchase_status(order.order_sn)
    if res.state == "waiting_login":
        if not dry_run:
            _suspend(
                order,
                "waiting_login",
                reason=res.message or "妙手网页登录态失效",
                notify_tag="[待登录妙手]",
                now=now,
                cooldown_sec=LOGIN_COOLDOWN_SECONDS,
                resume_state=order.fulfillment_state,
            )
        return {"order_sn": order.order_sn, "state": order.fulfillment_state, "action": "waiting_login"}, False
    if res.state != "ok":
        if not dry_run:
            _set_meta(order, run_after=(now + timedelta(seconds=RETRY_COOLDOWN_SECONDS)).timestamp(), last_error=res.message)
        return {"order_sn": order.order_sn, "state": order.fulfillment_state, "action": "retry", "reason": res.message}, False

    records = list(res.data.get("records") or [])
    if not records:
        return {"order_sn": order.order_sn, "state": order.fulfillment_state, "action": "waiting_purchase"}, False

    pos = list(session.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id).order_by(PurchaseOrder.id)))
    known_sns = {po.purchase_sn for po in pos if po.purchase_sn}
    if bridge.enabled() and (len(records) != 1 or {records[0]["purchaseOrderSn"]} != known_sns):
        return {"order_sn": order.order_sn, "state": order.fulfillment_state, "action": "retry",
                "reason": "采购记录不是唯一匹配的已知单号，暂不推进物流"}, False
    rec = next((r for r in records if r.get("purchaseOrderSn") in known_sns), records[0])
    po_status = str(rec.get("purchaseOrderStatus") or "").lower()
    waybill = str(rec.get("waybillCode") or "").strip()
    courier = str(rec.get("logisticsName") or "").strip()

    if po_status in {"closed", "has_close", "close", "cancelled"}:
        if not dry_run:
            _suspend(order, "blocked", reason="1688 采购单已关闭，请人工核对", notify_tag="[需人工核对]", now=now)
        return {"order_sn": order.order_sn, "state": "blocked", "action": "blocked", "reason": "1688 采购单已关闭"}, False

    if waybill:
        if not dry_run:
            for po in pos:
                if rec.get("purchaseOrderSn") and not po.purchase_sn:
                    po.purchase_sn = str(rec["purchaseOrderSn"])
                po.tracking_no = waybill
                if courier:
                    po.courier = courier
                po.status = "shipped"
            order.fulfillment_state = "domestic_shipped"
            _set_meta(order, run_after=None, resume_state=None, last_error=None)
        return {"order_sn": order.order_sn, "state": "domestic_shipped", "action": "domestic_shipped", "tracking_no": waybill}, True

    if po_status in {"wait_send", "paid"} and order.fulfillment_state == "awaiting_payment":
        if not dry_run:
            for po in pos:
                po.status = "paid"
            order.fulfillment_state = "paid_waiting_ship"
            _set_meta(order, run_after=None, resume_state=None, last_error=None)
        return {"order_sn": order.order_sn, "state": "paid_waiting_ship", "action": "paid"}, False

    action = "waiting_ship" if order.fulfillment_state == "paid_waiting_ship" else "waiting_payment"
    return {"order_sn": order.order_sn, "state": order.fulfillment_state, "action": action}, False


def _step_apply_waybill(
    order: Order,
    cfg: dict,
    client: MiaoshouClient,
    *,
    dry_run: bool,
    now: datetime,
    target_state: str = "waybill_ready",
) -> tuple[dict, bool]:
    if not order.logistics_no and not cfg.get("auto_apply_waybill", True):
        return {"order_sn": order.order_sn, "state": order.fulfillment_state, "action": "skipped"}, False
    if dry_run:
        return {"order_sn": order.order_sn, "state": order.fulfillment_state, "action": "dry_run"}, False
    try:
        waybill = apply_shopee_waybill(client, order)
    except MiaoshouError as exc:
        meta = dict(order.fulfillment_meta or {})
        errors = int(meta.get("waybill_errors") or 0) + 1
        if errors >= 3:
            _suspend(
                order,
                "blocked",
                reason=f"申请 Shopee 运单号连续失败：{exc.reason}",
                notify_tag="[需人工核对]",
                now=now,
                resume_state=order.fulfillment_state,
            )
            return {"order_sn": order.order_sn, "state": "blocked", "action": "blocked", "reason": exc.reason}, False
        _set_meta(order, waybill_errors=errors, run_after=(now + timedelta(seconds=120)).timestamp(), last_error=exc.reason)
        return {"order_sn": order.order_sn, "state": order.fulfillment_state, "action": "retry", "reason": exc.reason}, False

    order.fulfillment_state = target_state
    _set_meta(order, waybill_errors=0, run_after=None, resume_state=None, last_error=None)
    return {"order_sn": order.order_sn, "state": target_state, "action": "waybill_applied", "logistics_no": waybill}, True


def _step_push_forwarder(
    session: Session,
    order: Order,
    cfg: dict,
    web: MiaoshouWebClient,
    *,
    dry_run: bool,
    now: datetime,
) -> dict:
    if not cfg.get("auto_push_forwarder", True):
        return {"order_sn": order.order_sn, "state": order.fulfillment_state, "action": "skipped"}
    op_order_id = str(((order.raw or {}).get("orderInfo") or {}).get("opOrderId") or "")
    fwd_name = str(cfg.get("forwarder_name") or "货代")
    if bridge.enabled() and not dry_run:
        if _acquire_lease(session, order, _now_utc(), state="pushing_forwarder") is None:
            return {"order_sn": order.order_sn, "state": order.fulfillment_state, "action": "skipped"}
        session.commit()
    res = web.push_forwarder(
        order_sn=order.order_sn,
        package_id=order.package_id,
        op_order_id=op_order_id,
        forwarder_name=fwd_name,
        dry_run=dry_run,
    )
    if dry_run:
        return {"order_sn": order.order_sn, "state": order.fulfillment_state, "action": "dry_run", "forwarder": res.data}
    if bridge.enabled():
        order.fulfillment_state = "waybill_ready"
        _set_meta(order, claim=None, run_after=None)
    if res.state == "confirmed":
        order.fulfillment_state = "forwarder_pushed"
        _set_meta(order, claim=None, run_after=None, resume_state=None, last_error=None)
        pos = list(session.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id)))
        track_info = "、".join(f"{po.courier or '快递'}:{po.tracking_no}" for po in pos if po.tracking_no) or "无"
        _notify_once(
            order,
            "[已推货代]",
            f"已申请 Shopee 运单号 {order.logistics_no or '-'} 并推送{fwd_name}货代\n国内快递：{track_info}",
        )
        return {"order_sn": order.order_sn, "state": "forwarder_pushed", "action": "forwarder_pushed"}
    if res.state == "waiting_forwarder":
        _suspend(
            order,
            "waiting_forwarder",
            reason=res.message or f"妙手里尚未绑定{fwd_name}货代",
            notify_tag="[需绑定货代]",
            now=now,
            cooldown_sec=FORWARDER_COOLDOWN_SECONDS,
            resume_state="waybill_ready",
        )
        return {"order_sn": order.order_sn, "state": "waiting_forwarder", "action": "waiting_forwarder"}
    if res.state == "waiting_login":
        _suspend(
            order,
            "waiting_login",
            reason=res.message or "妙手网页登录态失效",
            notify_tag="[待登录妙手]",
            now=now,
            cooldown_sec=LOGIN_COOLDOWN_SECONDS,
            resume_state="waybill_ready",
        )
        return {"order_sn": order.order_sn, "state": "waiting_login", "action": "waiting_login"}
    if res.state == "needs_check":
        _suspend(order, "needs_check", reason=res.message, notify_tag="[需人工核对]", now=now,
                 resume_state="waybill_ready")
        return {"order_sn": order.order_sn, "state": "needs_check", "action": "needs_check", "reason": res.message}
    if res.state == "blocked":
        _suspend(order, "blocked", reason=res.message or "推送货代失败", notify_tag="[需人工核对]", now=now)
        return {"order_sn": order.order_sn, "state": "blocked", "action": "blocked", "reason": res.message}

    _set_meta(order, run_after=(now + timedelta(seconds=RETRY_COOLDOWN_SECONDS)).timestamp(), last_error=res.message)
    return {"order_sn": order.order_sn, "state": order.fulfillment_state, "action": "retry", "reason": res.message}


def process_order(
    session: Session,
    order: Order,
    *,
    client: MiaoshouClient,
    web: MiaoshouWebClient,
    dry_run: bool = False,
    diagnostic: bool = False,
    now: datetime | None = None,
) -> dict:
    """把单个订单包裹沿状态机尽可能往前推进一步。"""
    moment = _now_utc(now)
    if not dry_run:
        cancelled = _handle_cancellation(session, order)
        if cancelled is not None:
            return cancelled
        shipped = _handle_shipped(session, order)
        if shipped is not None:
            return shipped

    state = order.fulfillment_state
    meta = order.fulfillment_meta or {}

    if state in TERMINAL_STATES:
        return {"order_sn": order.order_sn, "state": state, "action": "skipped"}

    if state in {"ordering", "pushing_forwarder"}:
        if meta.get("run_after", 0) > moment.timestamp():
            return {"order_sn": order.order_sn, "state": state, "action": "skipped", "reason": "租约未过期"}
        if not dry_run:
            pushing = state == "pushing_forwarder"
            reason = "上一次推货代中断，请先在妙手核对" if pushing else "上一轮 1688 建单未正常收口，请先核查是否已成单"
            _suspend(order, "needs_check", reason=reason, notify_tag="[需人工核对]", now=moment,
                     resume_state="waybill_ready" if pushing else None)
        return {"order_sn": order.order_sn, "state": "needs_check", "action": "needs_check"}

    if state in {"blocked", "needs_check"}:
        return {"order_sn": order.order_sn, "state": state, "action": "skipped"}

    if state in {"waiting_login", "waiting_forwarder"}:
        if not diagnostic and meta.get("run_after", 0) > moment.timestamp():
            return {"order_sn": order.order_sn, "state": state, "action": "skipped", "reason": "冷却中"}
        state = _resume_state_for(session, order)
        if not dry_run:
            order.fulfillment_state = state
            _set_meta(order, resume_state=None, run_after=None)

    site_cfg = pricing.load_site("shopee_tw")
    cfg = dict(site_cfg.get("fulfillment") or {})

    if state in (None, "detected"):
        actionable, reason = matcher.check_order_actionable(order, cfg, moment)
        if not actionable:
            if not diagnostic:
                return {"order_sn": order.order_sn, "state": state, "action": "skipped", "reason": reason}
            matched_items, match_err = _match_order_items(session, order, client, cfg, site_cfg, manual_override=bool(meta.get("manual_override")))
            if matched_items is None:
                return {"order_sn": order.order_sn, "actionable": False, "actionable_reason": reason, "action": "diagnostic_blocked", "reason": match_err}
            preview_res = _step_purchase(session, order, cfg, site_cfg, web, matched_items=matched_items, dry_run=True, now=moment)
            return {
                "order_sn": order.order_sn,
                "actionable": False,
                "actionable_reason": reason,
                "action": "diagnostic",
                "matched_count": len(matched_items),
                "preview": preview_res.get("preview"),
            }

        matched_items, match_err = _match_order_items(session, order, client, cfg, site_cfg, manual_override=bool(meta.get("manual_override")))
        if matched_items is None:
            if not dry_run:
                _suspend(order, "blocked", reason=match_err, notify_tag="[需人工核对]", now=moment)
            return {"order_sn": order.order_sn, "state": "blocked", "action": "blocked", "reason": match_err}

        if dry_run:
            return _step_purchase(session, order, cfg, site_cfg, web, matched_items=matched_items, dry_run=True, now=moment)

        _upsert_purchase_orders(session, order, matched_items)
        order.fulfillment_state = "matched"
        _set_meta(order, last_error=None)
        return _step_purchase(session, order, cfg, site_cfg, web, matched_items=matched_items, dry_run=False, now=moment)

    if state == "matched":
        return _step_purchase(session, order, cfg, site_cfg, web, matched_items=None, dry_run=dry_run, now=moment)

    had_logistics = bool(order.logistics_no)

    if state in {"awaiting_payment", "paid_waiting_ship"}:
        if not diagnostic and meta.get("run_after", 0) > moment.timestamp():
            return {"order_sn": order.order_sn, "state": state, "action": "skipped", "reason": "冷却中"}
        ship_res, shipped_now = _step_sync_shipping(session, order, web, dry_run=dry_run, now=moment)
        if not shipped_now:
            if (
                not dry_run
                and order.fulfillment_state == "paid_waiting_ship"
                and not order.logistics_no
                and cfg.get("auto_apply_waybill", True)
                and ship_res.get("action") in {"paid", "waiting_payment", "waiting_ship"}
            ):
                waybill_res, _ = _step_apply_waybill(
                    order, cfg, client, dry_run=False, now=moment, target_state="paid_waiting_ship"
                )
                return waybill_res
            return ship_res
        if dry_run:
            return ship_res
        state = "domestic_shipped"

    if state == "domestic_shipped":
        if not diagnostic and meta.get("run_after", 0) > moment.timestamp():
            return {"order_sn": order.order_sn, "state": state, "action": "skipped", "reason": "冷却中"}
        waybill_res, waybill_ok = _step_apply_waybill(order, cfg, client, dry_run=dry_run, now=moment)
        if not waybill_ok or dry_run:
            return waybill_res
        state = "waybill_ready"

    if state == "waybill_ready":
        fwd_res = _step_push_forwarder(session, order, cfg, web, dry_run=dry_run, now=moment)
        if not had_logistics and fwd_res.get("action") == "forwarder_pushed":
            fwd_res["waybill_applied"] = True
        return fwd_res

    return {"order_sn": order.order_sn, "state": state, "action": "skipped"}


def run_fulfillment_cycle(
    session: Session,
    *,
    sync: bool = True,
    dry_run: bool = False,
    order_sn: str | None = None,
    client: MiaoshouClient | None = None,
    web: MiaoshouWebClient | None = None,
    now: datetime | None = None,
) -> dict:
    """运行一轮自动履约推进（供定时调度、CLI、HTTP 接口复用）。"""
    if bridge.read_only() and not dry_run:
        return {"read_only": True, "checked": 0, "details": [], "reason": "Muse 只读模式仅支持 dry_run 预览"}
    api_client = client or MiaoshouClient()
    web_client = web or MiaoshouWebClient()
    moment = _now_utc(now)

    synced = None
    if sync:
        sync_now = None if now is None else (now if now.tzinfo is None else now.astimezone(orders_sync.MIAOSHOU_TZ).replace(tzinfo=None))
        synced = orders_sync.sync_orders(session, api_client, now=sync_now)
        session.flush()

    query = select(Order).order_by(Order.id)
    if order_sn:
        query = query.where(Order.order_sn == order_sn)
    else:
        query = query.where(Order.fulfillment_state.is_(None) | Order.fulfillment_state.notin_(list(TERMINAL_STATES)))
    orders = list(session.scalars(query))

    summary = {
        "synced": synced,
        "checked": 0,
        "ordered": 0,
        "synced_shipping": 0,
        "waybills_applied": 0,
        "forwarder_pushed": 0,
        "blocked": 0,
        "waiting_login": 0,
        "waiting_forwarder": 0,
        "details": [],
    }

    for order in orders:
        prev_state = order.fulfillment_state
        prev_logistics = order.logistics_no
        res = process_order(
            session,
            order,
            client=api_client,
            web=web_client,
            dry_run=dry_run,
            diagnostic=bool(dry_run and order_sn),
            now=_now_utc(now) if bridge.enabled() else moment,
        )
        summary["checked"] += 1
        if bridge.enabled() and not dry_run:
            session.commit()
        action = res.get("action")
        shipped_this_round = (
            prev_state in {"awaiting_payment", "paid_waiting_ship"}
            and order.fulfillment_state in {"domestic_shipped", "waybill_ready", "forwarder_pushed"}
        )
        if action == "ordered":
            summary["ordered"] += 1
        elif action == "forwarder_pushed":
            summary["forwarder_pushed"] += 1
            if order.logistics_no and order.logistics_no != prev_logistics:
                summary["waybills_applied"] += 1
            if shipped_this_round:
                summary["synced_shipping"] += 1
        elif action == "waybill_applied":
            summary["waybills_applied"] += 1
            if shipped_this_round:
                summary["synced_shipping"] += 1
        elif action == "domestic_shipped":
            if shipped_this_round:
                summary["synced_shipping"] += 1
        elif action == "blocked":
            summary["blocked"] += 1
        elif action == "waiting_login":
            summary["waiting_login"] += 1
        elif action == "waiting_forwarder":
            summary["waiting_forwarder"] += 1
        summary["details"].append(res)

    session.flush()
    return summary


def retry_order(session: Session, order_id: int, *, override_buyer_message: bool = False) -> Order:
    """老板核对拦截原因后手动放行，让订单从合适断点重新进入自动履约。"""
    order = session.get(Order, order_id)
    if order is None:
        raise ValueError(f"订单 #{order_id} 不存在")
    if order.fulfillment_state in TERMINAL_STATES:
        raise ValueError(f"订单 {order.order_sn} 已处于终态 {order.fulfillment_state}，不能重试")
    if bridge.enabled() and order.fulfillment_state in {"ordering", "pushing_forwarder"}:
        raise ValueError("请等当前网页操作结束或超时转入待核对后再重试")

    meta = dict(order.fulfillment_meta or {})
    meta.pop("claim", None)
    meta.pop("run_after", None)
    meta.pop("last_error", None)
    meta.pop("last_notified_key", None)
    meta.pop("waybill_errors", None)
    if override_buyer_message:
        meta["manual_override"] = True
    order.fulfillment_meta = meta
    order.fulfillment_state = _resume_state_for(session, order)
    _set_meta(order, resume_state=None)
    session.flush()
    return order


def order_overview(session: Session, order: Order) -> dict:
    """返回单个订单及关联采购单的履约总览。"""
    pos = list(session.scalars(select(PurchaseOrder).where(PurchaseOrder.order_id == order.id).order_by(PurchaseOrder.id)))
    return {
        "id": order.id,
        "package_id": order.package_id,
        "order_sn": order.order_sn,
        "platform": order.platform,
        "site": order.site,
        "platform_status": order.platform_status,
        "package_status": order.package_status,
        "logistics_no": order.logistics_no,
        "fulfillment_state": order.fulfillment_state,
        "fulfillment_meta": order.fulfillment_meta or {},
        "pay_amount": order.pay_amount,
        "escrow_amount": order.escrow_amount,
        "summary": order.summary,
        "ordered_at": order.ordered_at,
        "ship_by": order.ship_by,
        "shipped_at": order.shipped_at,
        "cancelled_at": order.cancelled_at,
        "purchase_orders": pos,
    }


def keepalive_miaoshou_session(
    session: Session,
    *,
    web: MiaoshouWebClient | None = None,
    notify: bool = True,
    keep_login_open: bool = True,
    now: datetime | None = None,
) -> dict:
    """对妙手 ERP 网页会话做一次只读保活；掉线时保留可见登录页并去重提醒。"""
    moment = _now_utc(now)
    job_state = session.get(JobState, KEEPALIVE_JOB_NAME)
    prev_result = (job_state.last_result or {}) if job_state else {}
    prev_state = prev_result.get("state")
    prev_alert_ts = prev_result.get("last_alert_ts")

    res = (web or MiaoshouWebClient()).keep_alive(keep_login_open=keep_login_open)
    if res.state == "ok":
        waiting_orders = list(session.scalars(select(Order).where(Order.fulfillment_state == "waiting_login")))
        for order in waiting_orders:
            _set_meta(order, run_after=None)
        recovered_notified = False
        if notify and prev_state == "waiting_login":
            recovered_notified = bool(
                wecom.send_text(
                    "[妙手会话已恢复]\n妙手 ERP 网页登录态已恢复正常，后续订单采购与推货代将自动续跑。",
                    "shopee",
                )
            )
        result = {
            "state": "ok",
            "message": res.message,
            "resumed_orders": len(waiting_orders),
            "notified": recovered_notified,
            "data": res.data,
        }
    elif res.state == "waiting_login":
        should_notify = notify and (
            prev_state != "waiting_login"
            or prev_alert_ts is None
            or (moment.timestamp() - float(prev_alert_ts)) >= KEEPALIVE_RENOTIFY_SECONDS
        )
        notified = False
        alert_ts = prev_alert_ts
        if should_notify:
            instruction = ("请在 Muse 浏览器完成登录验证，恢复后后台会自动续跑。" if bridge.enabled()
                           else "已在 Ego Browser 保留「Miaoshou login」登录页，请手动完成验证码登录；完成后后台会自动续跑。")
            body = f"[待登录妙手]\n{res.message or '妙手 ERP 网页登录态已失效。'}\n{instruction}"
            notified = bool(wecom.send_text(body, "shopee"))
            if notified:
                alert_ts = moment.timestamp()
        result = {
            "state": "waiting_login",
            "message": res.message,
            "notified": notified,
            "last_alert_ts": alert_ts,
            "data": res.data,
        }
    else:
        result = {
            "state": res.state,
            "message": res.message,
            "notified": False,
            "last_alert_ts": prev_alert_ts,
            "data": res.data,
        }

    job_state = job_state or JobState(name=KEEPALIVE_JOB_NAME)
    job_state.last_run_at = moment.replace(tzinfo=None)
    job_state.last_status = "ok" if res.state == "ok" else res.state
    job_state.last_result = result
    session.add(job_state)
    session.flush()
    return result


def list_fulfillment_orders(session: Session, limit: int = 50) -> list[dict]:
    """返回订单及关联采购单的履约总览。"""
    orders = list(session.scalars(select(Order).order_by(Order.id.desc()).limit(min(limit, 200))))
    return [order_overview(session, order) for order in orders]
