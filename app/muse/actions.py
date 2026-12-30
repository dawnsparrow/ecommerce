"""Muse 只负责网页操作。核对实际看到的数据后，才发放一次写操作。"""
from __future__ import annotations

from decimal import Decimal
import sqlite3

from app.muse import bridge


def _blocked(message):
    return {"state": "blocked", "message": message, "data": {}}


def _ask(action, payload):
    write = action in bridge.WRITES
    try:
        reply = bridge.request(action, payload)
    except (TimeoutError, OSError, sqlite3.Error, ValueError):
        reply = {"state": "needs_check" if write else "retry", "data": {}}
    if write and reply["state"] not in {"ordered", "already_ordered", "confirmed"}:
        return {"state": "needs_check", "message": "Muse 写操作结果不确定，请回查平台，勿重复提交", "data": {}}
    reply["message"] = {
        "waiting_login": "请在 Muse 浏览器恢复登录后继续",
        "waiting_forwarder": "请在妙手核对货代绑定",
        "retry": "Muse 浏览器查询超时或暂不可用",
        "blocked": "Muse 页面无法安全核对，请人工检查",
        "needs_check": "请在平台核对实际执行状态",
    }.get(reply["state"], f"Muse {action} 已完成")
    return reply


def shopee(item_id: str, shop: str, title: str, read_only: bool) -> tuple[str, str]:
    target = {"itemId": item_id, "shop": shop, "title": title}
    check = _ask("shopee.inspect", target)
    if check["state"] != "ok":
        state = check["state"] if check["state"] in {"waiting_login", "retry"} else "blocked"
        return state, check["message"]
    if check["data"] == {**target, "listed": False}:
        return "confirmed", "Muse 确认商品已下架"
    if check["data"] != {**target, "listed": True}:
        return "blocked", "店铺、商品 ID 或完整名称与批准记录不符"
    if read_only or bridge.read_only():
        return "blocked", "只读核验一致，商品仍在售，未执行下架"
    result = _ask("shopee.delist", target)
    if result["state"] == "confirmed" and result["data"] == {**target, "listed": False}:
        return "confirmed", "Muse 已回查商品为未上架"
    return "blocked", "下架结果不确定，请先在卖家中心核对"


def _package(action, payload):
    result = _ask(action, payload)
    if result["data"] and any(result["data"].get(k) != payload[k] for k in ("orderSn", "packageId")):
        if action in bridge.WRITES:
            return {"state": "needs_check", "message": "回执订单或包裹不一致，请人工核对", "data": {}}
        return _blocked("网页订单或包裹不一致")
    if len(result["data"].get("purchaseOrderSns", [])) > 1:
        return {"state": "needs_check", "message": "同一包裹有多笔采购单，请人工核对关联关系", "data": {}}
    return result


def _purchase(payload):
    # 只传业务标识，网页不需要本地网址、凭据或利润规则。
    fields = ("orderSn", "packageId", "opOrderId", "shopId", "addressKeyword", "forwarderName")
    target = {k: payload[k] for k in fields}
    lines = [{k: item.get(k) for k in ("opOrderItemId", "sourceItemId", "sourceSkuId", "quantity")}
             for item in payload["items"]]
    if not lines or not all(all(line.values()) and line["quantity"] > 0 for line in lines):
        return _blocked("采购行、货源 SKU 或数量不完整")
    target["items"] = lines
    preview = _package("miaoshou.preview", target)
    if preview["state"] != "preview_ok":
        return preview
    data = preview["data"]
    if (data["items"] != lines or not data["addressMatched"] or not data["stockChecked"]
            or not data["forwarderBound"] or data["alreadyOrdered"]):
        return _blocked("采购预览的规格、数量、库存、地址、货代或关联单状态不符")
    total = Decimal(str(data["sumPaymentCny"]))
    if total > Decimal(str(payload["maxCostCny"])) or data["shippingCny"] > data["sumPaymentCny"]:
        return _blocked("采购含运费总价超过上限或金额异常")
    if payload["minProfitCny"] is not None:
        if payload["escrowCny"] is None:
            return _blocked("缺少预计到账金额，无法核算利润")
        profit = Decimal(str(payload["escrowCny"])) - total - Decimal(str(payload["forwarderFeeCny"]))
        if profit < Decimal(str(payload["minProfitCny"])):
            return _blocked("采购预览利润不足")
    if payload["dryRun"]:
        return preview
    result = _package("miaoshou.order", {**target, "sumPaymentCny": data["sumPaymentCny"]})
    if result["state"] == "ordered":
        result["data"] = {**data, **result["data"]}
    return result


def _forwarder(payload):
    target = {k: payload[k] for k in ("orderSn", "packageId", "opOrderId", "forwarderName")}
    check = _package("miaoshou.forwarder", target)
    if check["state"] != "ok":
        return check
    if check["data"]["forwarderName"] != payload["forwarderName"]:
        return _blocked("绑定货代不匹配")
    if check["data"]["pushed"]:
        return {**check, "state": "confirmed"}
    if payload["dryRun"]:
        return {**check, "state": "dry_run_ok"}
    result = _package("miaoshou.push", target)
    if (result["state"] != "confirmed" or not result["data"]["pushed"]
            or result["data"]["forwarderName"] != payload["forwarderName"]):
        return {"state": "needs_check", "message": "推送结果未确认，请在妙手回查", "data": {}}
    return result


def miaoshou(payload: dict) -> dict:
    action = payload.get("action")
    if action in {"preview_or_create_1688", "push_forwarder"}:
        if not isinstance(payload.get("dryRun"), bool) or (not payload["dryRun"] and bridge.read_only()):
            return _blocked("Muse 当前禁止执行写操作")
        return _purchase(payload) if action == "preview_or_create_1688" else _forwarder(payload)
    if action == "sync_purchase_status":
        reply = _ask("miaoshou.sync_purchase_status", {"orderSn": payload["orderSn"]})
        if reply["state"] == "ok" and reply["data"]["orderSn"] != payload["orderSn"]:
            return _blocked("采购记录与目标订单不一致")
        return reply
    if action == "check_session":
        return _ask("miaoshou.check_session", {k: payload[k] for k in ("addressKeyword", "forwarderName")})
    if action == "keep_alive":
        return _ask("miaoshou.keep_alive", {})
    return _blocked("不支持的 Muse 浏览器动作")
