"""订单货源解析、繁简规格精确匹配与风控利润核验。"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import pricing
from app.channels.miaoshou.client import MiaoshouClient, MiaoshouError
from app.finance import profit
from app.fulfillment import purchasing
from app.fulfillment.purchasing import SourceRef
from app.models import Order, Product
from app.orders.sync import MIAOSHOU_TZ

MOVE_COLLECT_LIST = "/open/v1/product/collect_box/shopee/move_collect/search_move_collect_list"
ALI1688_SKUS = "/open/v1/ewm/supplier/fetch/get_ali1688_item_by_source_url"
_NON_KEEP = re.compile(r"[^0-9a-z\u3400-\u9fff]")
_SIZE_SEP = re.compile(r"(\d)\s*[*×✕xX]\s*(\d)")

# 常见台湾繁体与大陆简体词汇/用字对照（覆盖电商颜色、材质、配件、计量词）
_PHRASE_MAP = (
    ("壓克力", "亚克力"),
    ("亞克力", "亚克力"),
    ("公釐", "毫米"),
    ("公分", "厘米"),
)
_CHAR_MAP = str.maketrans(
    "淺深紅藍綠黃銀銅鐵鋼鋁鈦錫金絲線繩鏈鍊扣釦錶亞壓膠塑實數碼號釐規格顏色"
    "款式簡約復古經典單獨雙層寬細長圓方條顆粒隻個裝套盒袋網紗邊釘鑽墜環飾"
    "夾髮針駝灰黑米杏橘粉紫棕藍寶藏墨軍亮透磨砂純鍍電鏽貝殼珠寶瑪瑙玉翠木"
    "棉絨毛綢革布藝設計感風韓日歐美聯繫客服備註隨機發貨買送贈禮帶掛脖斜挎跨"
    "揹枕被笠墊櫃儲物籃架蓋門抽屜分隔疊折攜防塵水潑髒耐磨彈力強鬆緊調節開關"
    "閉磁吸隱飛葉朵蝴蝶結愛心雲貓兔熊魚龍鳳輪紋點碎素雜滿空全組內外前後裡裏"
    "頭尾體身頂側橫豎舊標準專用適零替換選項絡默認無兩萬億貳參陸張片塊捲冊頁"
    "檔燈盞臺",
    "浅深红蓝绿黄银铜铁钢铝钛锡金丝线绳链链扣扣表亚压胶塑实数码号厘规格颜色"
    "款式简约复古经典单独双层宽细长圆方条颗粒只个装套盒袋网纱边钉钻坠环饰"
    "夹发针驼灰黑米杏橘粉紫棕蓝宝藏墨军亮透磨砂纯镀电锈贝壳珠宝玛瑙玉翠木"
    "棉绒毛绸革布艺设计感风韩日欧美联系客服备注随机发货买送赠礼带挂脖斜挎跨"
    "背枕被笠垫柜储物篮架盖门抽屉分隔叠折携防尘水泼脏耐磨弹力强松紧调节开关"
    "闭磁吸隐飞叶朵蝴蝶结爱心云猫兔熊鱼龙凤轮纹点碎素杂满空全组内外前后里里"
    "头尾体身顶侧横竖旧标准专用适零替换选项络默认无两万亿贰参陆张片块卷册页"
    "档灯盏台",
)


@dataclass(frozen=True)
class OrderLine:
    op_order_item_id: str
    platform_item_id: str
    platform_sku_id: str
    seller_sku: str
    title: str
    sku_sub_name: str
    quantity: int
    is_gift: bool = False
    image_url: str = ""
    original_image_url: str = ""


@dataclass(frozen=True)
class ResolvedSource:
    source_item_id: str
    source_url: str
    via: str
    source_ref: SourceRef | None = None


@dataclass(frozen=True)
class MatchResult:
    ok: bool
    sku: dict | None = None
    reason: str = ""
    matched_by: str = ""


@dataclass(frozen=True)
class MatchedItem:
    line: OrderLine
    source: ResolvedSource
    sku: dict
    unit_price_cny: float | None = None
    shipping_cny: float | None = None
    stock: int | None = None


def load_fulfillment_config(site_key: str = "shopee_tw") -> dict:
    """从 config/business.toml 读取指定站点的履约风控配置。"""
    return dict(pricing.load_site(site_key).get("fulfillment") or {})


def normalize_spec(text: str) -> str:
    """把规格文本做繁简归一化、尺寸乘号统一、去空白标点，用于严格唯一匹配。"""
    value = unicodedata.normalize("NFKC", text or "").strip()
    for src, dst in _PHRASE_MAP:
        value = value.replace(src, dst)
    value = value.translate(_CHAR_MAP).lower()
    value = _SIZE_SEP.sub(r"\1x\2", value)
    return _NON_KEEP.sub("", value)


def extract_order_items(order: Order) -> list[OrderLine]:
    """从订单原始载荷提取商品行（兼容 items / orderItems / itemList）。"""
    raw = order.raw or {}
    items = raw.get("items") or raw.get("orderItems") or raw.get("itemList") or []
    lines: list[OrderLine] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            qty = int(item.get("quantity") or 1)
        except (TypeError, ValueError):
            qty = 0
        lines.append(
            OrderLine(
                op_order_item_id=str(item.get("opOrderItemId") or item.get("opOrderPackageItemId") or ""),
                platform_item_id=str(item.get("platformItemId") or ""),
                platform_sku_id=str(item.get("platformSkuId") or ""),
                seller_sku=str(item.get("platformOuterSkuId") or ""),
                title=str(item.get("title") or ""),
                sku_sub_name=str(item.get("skuSubName") or ""),
                quantity=qty,
                is_gift=bool(item.get("isGift")),
                image_url=str(item.get("picUrl") or "").strip(),
                original_image_url=str(item.get("originalPicUrl") or "").strip(),
            )
        )
    return lines


def canonical_1688_url(source_item_id: str) -> str:
    return f"https://detail.1688.com/offer/{source_item_id}.html"


def resolve_source(
    session: Session,
    client: MiaoshouClient | None,
    shop_id: int,
    line: OrderLine,
) -> ResolvedSource | None:
    """解析订单商品对应的 1688 货源：商家编码 → 妙手发布记录 → 本地 Product 表。"""
    ref = purchasing.parse_seller_sku(line.seller_sku)
    if ref is not None:
        return ResolvedSource(ref.source_item_id, ref.source_url, "seller_sku", ref)

    item_id = str(line.platform_item_id or "").strip()
    if item_id and client is not None:
        try:
            data = client.call(MOVE_COLLECT_LIST, {"pageNo": 1, "pageSize": 20, "filter": {"itemId": item_id}})
        except MiaoshouError as exc:
            if "没有符合条件" not in exc.reason:
                raise
            data = {}
        rows = data.get("moveCollectDetailList") or data.get("detailList") or data.get("list") or []
        ok_rows = [r for r in rows if isinstance(r, dict) and r.get("status") == "success" and r.get("sourceItemId")]
        shop_rows = [r for r in ok_rows if shop_id and str(r.get("shopId") or "") == str(shop_id)]
        picked = max(shop_rows or ok_rows, key=lambda r: str(r.get("gmtCreate") or r.get("gmtModified") or ""), default=None)
        if picked:
            sid = str(picked["sourceItemId"])
            return ResolvedSource(sid, canonical_1688_url(sid), "move_collect", None)

    if item_id:
        for product in session.scalars(select(Product).where(Product.platform == "shopee")):
            if str((product.listing or {}).get("shop_item_id") or "") == item_id and product.source_item_id:
                return ResolvedSource(
                    product.source_item_id,
                    product.source_url or canonical_1688_url(product.source_item_id),
                    "local_product",
                    None,
                )
    return None


def fetch_1688_skus(client: MiaoshouClient, source_url: str) -> list[dict]:
    """通过妙手开放接口拉取 1688 商品 SKU 列表。"""
    data = client.call(ALI1688_SKUS, {"sourceUrl": source_url})
    return list(data.get("goodsSkuList") or [])


def _sku_label(sku: dict) -> str:
    return str(sku.get("sourceSkuSubName") or sku.get("skuSubName") or "").strip()


def match_1688_sku(
    line: OrderLine,
    skus: list[dict],
    *,
    source_ref: SourceRef | None = None,
    cn_sku_name: str = "",
) -> MatchResult:
    """按繁简归一化对 1688 SKU 做严格唯一精确匹配；多义或未命中一律拒绝。"""
    if not skus:
        return MatchResult(ok=False, reason="1688 商品无可用 SKU 列表")

    candidates: list[str] = []
    for text in (cn_sku_name, line.sku_sub_name):
        if text and text.strip():
            candidates.append(text.strip())
    if source_ref is not None:
        if source_ref.color and source_ref.size:
            candidates.extend([f"{source_ref.color}{source_ref.size}", f"{source_ref.size}{source_ref.color}"])
        if source_ref.color:
            candidates.append(source_ref.color)
        if source_ref.size:
            candidates.append(source_ref.size)
    if source_ref is None and not line.sku_sub_name.strip() and line.seller_sku and line.seller_sku.strip():
        candidates.append(line.seller_sku.strip())

    # 去重同时保序
    seen_targets: set[str] = set()
    ordered_targets: list[str] = []
    for cand in candidates:
        norm = normalize_spec(cand)
        if norm and norm not in seen_targets:
            seen_targets.add(norm)
            ordered_targets.append(cand)

    for target in ordered_targets:
        norm_target = normalize_spec(target)
        hits = [sku for sku in skus if normalize_spec(_sku_label(sku)) == norm_target]
        if len(hits) == 1:
            return MatchResult(ok=True, sku=hits[0], matched_by=target)
        if len(hits) > 1:
            return MatchResult(ok=False, reason=f"1688 规格存在多个重名匹配（{target}），拒绝猜测")

    if not ordered_targets and len(skus) == 1:
        return MatchResult(ok=True, sku=skus[0], matched_by="single_sku")

    spec_label = cn_sku_name or line.sku_sub_name or line.seller_sku or "无"
    return MatchResult(ok=False, reason=f"未能精确匹配 1688 规格（订单规格：{spec_label}）")


def check_order_actionable(order: Order, cfg: dict, now: datetime) -> tuple[bool, str]:
    """判断订单是否已进入允许自动采购的状态。"""
    if not cfg.get("auto_purchase_enabled", False):
        return False, "自动采购总开关已关闭"
    if order.platform != "shopee" or order.site != "TW":
        return False, f"暂不支持自动履约的平台站点：{order.platform}/{order.site}"
    status = (order.platform_status or "").upper()
    if order.cancelled_at is not None or status in {"CANCELLED", "IN_CANCEL", "TO_RETURN"}:
        return False, "订单已取消或退货"
    if order.shipped_at is not None or status in {"SHIPPED", "COMPLETED"}:
        return False, "订单已发货或已完成"
    allowed = {str(s).upper() for s in (cfg.get("actionable_platform_statuses") or ["READY_TO_SHIP"])}
    if status not in allowed:
        return False, f"当前平台状态为 {order.platform_status or '未知'}，暂不可自动下单"
    min_age = float(cfg.get("min_order_age_minutes") or 0)
    if min_age > 0 and order.ordered_at is not None:
        now_cn = now.astimezone(MIAOSHOU_TZ).replace(tzinfo=None) if now.tzinfo is not None else now
        age_seconds = (now_cn - order.ordered_at.replace(tzinfo=None)).total_seconds()
        if age_seconds < min_age * 60:
            return False, f"订单未满冷静期 {min_age:g} 分钟"
    return True, ""


def _to_float(value) -> float | None:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def check_risk_and_profit(
    order: Order,
    matched_items: list[MatchedItem],
    cfg: dict,
    site_cfg: dict,
    *,
    manual_override: bool = False,
) -> list[str]:
    """执行风控与利润核验；返回问题列表，空列表表示通过。"""
    problems: list[str] = []
    raw = order.raw or {}
    info = raw.get("orderInfo") or {}
    buyer_msg = str(info.get("buyerMessage") or "").strip()
    if cfg.get("block_on_buyer_message", True) and buyer_msg and not manual_override:
        problems.append(f"存在买家留言：{buyer_msg}")

    if not matched_items:
        problems.append("订单没有可采购的商品明细")
        return problems

    if raw.get("giftItems") or any(item.line.is_gift for item in matched_items):
        problems.append("订单包含赠品，需人工核对")

    max_qty = int(cfg.get("max_quantity_per_item") or 5)
    for item in matched_items:
        if item.line.quantity <= 0:
            problems.append(f"商品 {item.line.title or item.line.platform_item_id} 数量异常：{item.line.quantity}")
        elif item.line.quantity > max_qty:
            problems.append(f"商品数量 {item.line.quantity} 超过单品上限 {max_qty}")
        if item.stock is not None and item.stock < item.line.quantity:
            problems.append(f"1688 库存不足（库存 {item.stock} < 需求 {item.line.quantity}）")

    prices = [
        item.unit_price_cny if item.unit_price_cny is not None else _to_float(item.sku.get("consignPrice") or item.sku.get("purchasePrice") or item.sku.get("price"))
        for item in matched_items
    ]
    if all(p is not None for p in prices):
        goods_cny = sum(float(price) * item.line.quantity for price, item in zip(prices, matched_items))
        has_actual_ship = any(item.shipping_cny is not None for item in matched_items)
        known_ship_cny = sum(float(item.shipping_cny or 0.0) for item in matched_items) if has_actual_ship else 0.0
        total_purchase_cny = goods_cny + known_ship_cny

        max_cost = float(cfg.get("max_cost_cny") or 200.0)
        if total_purchase_cny > max_cost:
            problems.append(f"采购总金额 ¥{total_purchase_cny:.2f} 超过上限 ¥{max_cost:.2f}")

        domestic_ship = known_ship_cny if has_actual_ship else float(site_cfg.get("domestic_shipping_cny") or 0.0)
        forwarder_fee = float(site_cfg.get("forwarder_fee_cny") or 0.0)
        exchange_rate = float(site_cfg.get("exchange_rate") or 0.0)
        if order.escrow_amount is not None and exchange_rate > 0:
            res = profit.order_profit(order.escrow_amount, exchange_rate, goods_cny, domestic_ship, forwarder_fee)
            min_profit = float(cfg.get("min_profit_cny") or 0.0)
            if res.profit_cny < min_profit:
                problems.append(f"预估利润 ¥{res.profit_cny:.2f} 低于下限 ¥{min_profit:.2f}")

    return problems
