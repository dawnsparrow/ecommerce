"""组装草稿：把文案、图片、类目属性、定价、物流合成妙手的站点数据（纯函数为主，便于测试）。"""
from __future__ import annotations

import copy
import html
import math

from app import pricing
from app.models import Product, ProductImage

NO_BRAND = {"brandId": 0, "brandName": "NoBrand"}
DIMENSIONS = ("packageLength", "packageWidth", "packageHeight")
COLOR_PROP, SIZE_PROP = "顏色", "規格"
SINGLE_SKU_KEY = "单规格"  # 单规格商品没有 skuMap，定价时用这个键代表整件商品


def listing_images(product: Product, max_images: int) -> tuple[list[ProductImage], dict[str, ProductImage]]:
    usable = [image for image in product.images if image.status == "passed" and image.out_path]
    mains = sorted((image for image in usable if image.role == "main"), key=lambda image: image.position)[:max_images]
    colors = {image.color_name: image for image in usable if image.role == "color" and image.color_name}
    if mains:
        for name in product.source_data.get("colorMap") or {}:
            colors.setdefault(name, mains[0])
    return mains, colors


def _whole(value) -> int:
    """妙手要求包裹尺寸是整数厘米；货源里常有 0.5 这样的小数。"""
    try:
        return max(1, math.ceil(float(value)))
    except (TypeError, ValueError):
        return 1


def _rename_key(key: str, color_names: dict, size_names: dict) -> str:
    """SKU 键形如 ";颜色;尺寸;"，把里面的货源名称换成新名称。"""
    parts = key.split(";")
    if len(parts) >= 2 and parts[1] in color_names:
        parts[1] = color_names[parts[1]]
    if len(parts) >= 3 and parts[2] in size_names:
        parts[2] = size_names[parts[2]]
    return ";".join(parts)


def pricing_skus(draft: dict) -> dict:
    """返回要定价的规格。单规格商品妙手草稿的 skuMap 为空，货价、重量在草稿顶层，按一个规格处理。"""
    sku_map = draft.get("skuMap") or {}
    if sku_map:
        return sku_map
    return {SINGLE_SKU_KEY: {"originPrice": draft.get("originPrice"), "weight": draft.get("weight"), "itemNum": draft.get("itemNum")}}


def price_skus(sku_map: dict, costs: pricing.SiteCosts, goods_type: str) -> dict[str, pricing.Quote]:
    quotes = {}
    for key, sku in sku_map.items():
        goods_cny = float(sku.get("originPrice") or 0)
        weight_g = float(sku.get("weight") or 0) * 1000
        if goods_cny <= 0 or weight_g <= 0:
            raise pricing.PricingError(f"规格 {key} 缺少货价或重量，无法定价（货价 {goods_cny}，重量 {weight_g} 克）")
        quotes[key] = pricing.quote(costs, goods_cny, weight_g, goods_type)
    return quotes


def build_site_data(
    current: dict,
    logistic_options: dict,
    *,
    copy_data: dict,
    catalog: dict,
    main_image_urls: list[str],
    color_image_urls: dict[str, str],
    quotes: dict[str, pricing.Quote],
    logistics_channel_ids: list[int],
) -> dict:
    """current 是妙手返回的 siteDetailSimpleData（规格名仍是货源原名）。返回改好的副本。"""
    data = copy.deepcopy(current)
    color_names, size_names = copy_data["color_names"], copy_data["size_names"]

    data["title"] = copy_data["title"]
    data["notes"] = copy_data["description"]
    data["richTextDesc"] = "".join(f"<p>{html.escape(line)}</p>" for line in copy_data["description"].splitlines() if line.strip())
    data["cid"] = catalog["cid"]
    data["brand"] = dict(NO_BRAND)
    data["attributeMaps"] = catalog["attribute_maps"]
    data["imgUrls"] = list(main_image_urls)
    data["colorPropName"] = COLOR_PROP if data.get("colorMap") else data.get("colorPropName")
    data["sizePropName"] = SIZE_PROP if data.get("sizeMap") else data.get("sizePropName")

    missing = [str(i) for i in logistics_channel_ids if str(i) not in logistic_options]
    if missing:
        raise ValueError(f"配置里的物流渠道在该商品上不可选：{missing}")
    data["logisticList"] = [
        {"logisticId": int(i), "logisticName": logistic_options[str(i)]["label"], "enabled": True, "isFree": False}
        for i in logistics_channel_ids
    ]

    new_colors = {}
    for name, color in (data.get("colorMap") or {}).items():
        new_name = color_names.get(name, name)
        url = color_image_urls.get(name)
        new_colors[new_name] = {**color, "name": new_name, "imgUrl": url or color.get("imgUrl"), "imgUrls": [url] if url else color.get("imgUrls")}
    data["colorMap"] = new_colors
    data["sizeMap"] = {size_names.get(n, n): {**s, "name": size_names.get(n, n)} for n, s in (data.get("sizeMap") or {}).items()}

    new_skus = {}
    for key, sku in (data.get("skuMap") or {}).items():
        new_sku = {**sku, "price": quotes[key].price}
        for field in DIMENSIONS:
            new_sku[field] = _whole(sku.get(field))
        new_skus[_rename_key(key, color_names, size_names)] = new_sku
    if len(new_skus) != len(data.get("skuMap") or {}):
        raise ValueError("规格改名后出现重复，SKU 数量对不上")
    data["skuMap"] = new_skus
    for field in DIMENSIONS:
        data[field] = _whole(data.get(field))
    if not quotes:
        raise ValueError("没有可定价的规格，无法设置售价")
    data["price"] = min(q.price for q in quotes.values())  # 单规格商品只有这一个价格
    return data


def shipping_summary(label: str, draft: dict) -> list[str]:
    preorder = {"0": "非预售", "1": "预售"}.get(str(draft.get("isPreOrder")), "预售状态未知")
    days = draft.get("daysToShip")
    timing = "商品天数未知" if days in (None, "") else f"{days} 天出货"
    mode = draft.get("preOrderType")
    scope = {"spu": "按商品设置", "sku": "按规格设置"}.get(mode, "设置方式未知")
    lines = [f"{label}：{preorder}，{timing}，{scope}"]
    if not isinstance(draft.get("skuMap"), dict):
        return lines + ["  未返回规格数据"]
    for key, sku in draft["skuMap"].items():
        sku_days = sku.get("daysToShip")
        if sku_days in (None, ""):
            if mode != "sku":
                continue
            value = "天数未返回"
        elif str(sku_days) != str(days):
            value = f"{sku_days} 天"
        else:
            continue
        name = " / ".join(part for part in key.split(";") if part) or sku.get("itemNum") or "默认规格"
        note = "（按商品设置，规格栏留有单独记录）" if mode == "spu" else ""
        lines.append(f"  规格 {name}：{value}{note}")
    return lines


_CURRENCY_PREFIX = {"TWD": "NT$", "MYR": "RM", "CNY": "¥"}


def format_price(price, currency: str) -> str:
    if not currency:
        return str(price)
    prefix = _CURRENCY_PREFIX.get(currency, f"{currency} ")
    return f"{prefix}{price}"


def summary(product_title: str, copy_data: dict, catalog: dict, sku_map: dict, quotes: dict, images: dict, currency: str) -> str:
    """给上架审核员和老板看的草稿摘要。"""
    lines = [
        f"【货源】{product_title}",
        f"【标题】{copy_data['title']}",
        f"【类目】{catalog['category_path']}（{catalog['cid']}）",
        f"【属性】{'；'.join(catalog['attribute_notes']) or '本类目在该站点没有必填属性'}（平台该类目的其余属性在货源资料里没有依据，未填）",
        f"【图片】主图 {images['main']} 张，颜色图 {images['color']} 张，剔除非商品图 {images['dropped']} 张。{images.get('qc', '')}",
        "",
        f"【规格与定价】（{currency}）" if currency else "【规格与定价】",
    ]
    for index, (key, sku) in enumerate(sku_map.items(), start=1):
        q = quotes[key]
        name = " / ".join(p for p in _rename_key(key, copy_data["color_names"], copy_data["size_names"]).split(";") if p)
        weight_g = f"{float(sku.get('weight') or 0) * 1000:.0f}"
        lines += [
            "",
            f"**{index}. {name}**",
            f"- 售价：**{format_price(q.price, currency)}**｜利润：**{q.profit_local}（约 ¥{q.profit_cny}）**｜利润率：**{q.margin:.1%}**",
            f"- 成本拆解：货价 ¥{sku.get('originPrice')}｜重 {weight_g}g｜每单成本 {q.cost_local}（含藏价 {q.shipping_local}）｜平台费 {q.fees_local}",
        ]
    lines += ["", "【描述】", copy_data["description"]]
    return "\n".join(lines)
