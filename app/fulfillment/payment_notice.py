"""把买家下单明细和妙手实际采购明细整理成付款核对提醒。"""
from __future__ import annotations

from app.fulfillment.matcher import extract_order_items
from app.models import Order


def build(
    order: Order, data: dict, purchase_sns: list[str], sum_payment: float | None, pay_url: str,
) -> tuple[str, list[tuple[int, tuple[tuple[str, str], ...]]]]:
    purchase_label = "、".join(purchase_sns) or "见妙手采购记录"
    uncertain_purchase = bool(data.get("purchaseItemsUncertain"))
    amount = f"¥{sum_payment:.2f}" if sum_payment is not None and not uncertain_purchase else "待确认"
    rows = [f"1688 待付款采购单：{purchase_label}", f"含运费总计：{amount}"]
    if pay_url:
        rows.append(f"付款链接：{pay_url}")
    if uncertain_purchase:
        rows.append("妙手返回部分商品建单结果不明确，付款前请在 1688 核对已建单的商品。")

    actual_items = [] if uncertain_purchase else (data.get("items") or [])
    actual_by_line = {
        str(item["opOrderItemId"]): item
        for item in actual_items
        if isinstance(item, dict) and item.get("opOrderItemId")
    }
    pictures = []
    buyer_items = extract_order_items(order)
    buyer_source = {"shopee": "Shopee", "tiktok": "TikTok"}.get(order.platform, "Buyer order")
    for number, line in enumerate(buyer_items, start=1):
        actual = actual_by_line.get(line.op_order_item_id, {})
        buyer_spec = line.sku_sub_name.strip() or "未提供"
        purchase_spec = _purchase_spec(actual.get("skuSubName"), actual.get("quantity"))
        rows.extend([
            "",
            f"{number}. {line.title or line.platform_item_id or '商品'}",
            f"买家规格：{buyer_spec} ×{line.quantity}",
            f"1688 实际采购规格：{purchase_spec}",
        ])
        candidates = (
            (str(actual.get("imageUrl") or "").strip(), "1688"),
            (line.image_url, buyer_source),
            (line.original_image_url, buyer_source),
        )
        sources = tuple((url, source) for url, source in candidates if url)
        if sources:
            pictures.append((number, sources))

    if not buyer_items:
        rows.append(f"买家订单商品：{order.summary or '明细缺失'}")
    if pictures:
        rows.extend(["", "附图标有订单号、商品序号和图片来源。规格请核对文字及 1688 付款页。"])

    # 历史采购记录给的是采购商品列表，没有可供逐行关联的买家订单商品 ID。
    for record in data.get("records") or []:
        if not isinstance(record, dict):
            continue
        items = [item for item in (record.get("purchaseItems") or []) if isinstance(item, dict)]
        if not items:
            continue
        rows.extend(["", f"1688 采购记录 {record.get('purchaseOrderSn') or ''}（按采购单列出）"])
        for item in items:
            title = item.get("sourceTitle") or "商品"
            spec = _purchase_spec(item.get("sourceSkuSubName"), item.get("sourceQuantity"))
            rows.append(f"{title} · {spec}")

    return "\n".join(rows), pictures


def _purchase_spec(value, quantity) -> str:
    spec = str(value or "").strip() or "待核对"
    return f"{spec} ×{quantity}" if quantity not in (None, "") else spec
