"""上架流水线用到的妙手接口封装。"""
from __future__ import annotations

import time

from app.channels.miaoshou.client import MiaoshouClient, MiaoshouError

COMMON = "/open/v1/product/common_collect_box/common_collect_box/"
SHOPEE = "/open/v1/product/collect_box/shopee/collect_box/"
SHOPEE_PUBLISH = "/open/v1/product/collect_box/shopee/move_collect/save_move_collect_task"
GLOBAL_ATTRS = "/open/v1/product/item/shopee_global/item/get_attribute_list"

_client: MiaoshouClient | None = None


def client() -> MiaoshouClient:
    global _client
    if _client is None:
        _client = MiaoshouClient()
    return _client


def find_common(source_item_id: str) -> dict | None:
    data = client().call(
        COMMON + "get_common_collect_box_list",
        {"pageNo": 1, "pageSize": 20, "filter": {"sourceItemIdKeyword": source_item_id}},
    )
    for item in data.get("detailList") or []:
        if any(str(s.get("sourceItemId")) == source_item_id for s in item.get("sourceList") or []):
            return item
    return None


def collect(source_url: str, source_item_id: str, wait_seconds: int = 90) -> int:
    """把货源链接采集进公共采集箱，返回公共采集箱 ID。已采集过则直接复用。"""
    existing = find_common(source_item_id)
    if existing:
        return int(existing["commonCollectBoxDetailId"])
    result = client().call(COMMON + "fetch_item", {"collectLinks": [source_url]})
    mapping = result.get("sourceItemIdAndDetailIdMap") or {}
    if source_item_id not in {str(k) for k in mapping}:
        # 链接无效时妙手也会返回成功并采到无关商品，这里必须拦住
        raise RuntimeError(f"妙手采集返回的货源 ID {list(mapping)} 与链接里的 {source_item_id} 不一致，链接可能无效")
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        time.sleep(5)
        found = find_common(source_item_id)
        if found:
            return int(found["commonCollectBoxDetailId"])
    raise RuntimeError(f"采集已提交，但 {wait_seconds} 秒内没有在公共采集箱里查到货源 {source_item_id}")


def common_detail(common_detail_id: int) -> dict:
    data = client().call(COMMON + "get_common_collect_box_detail", {"commonCollectBoxDetailId": common_detail_id})
    return data["editCommonCollectBoxDetail"]


def find_shopee_draft(source_item_id: str, common_detail_id: int) -> int | None:
    data = client().call(
        SHOPEE + "search_collect_box_detail_list",
        {"pageNo": 1, "pageSize": 20, "filter": {"sourceItemIdKeyword": source_item_id}},
    )
    for item in data.get("detailList") or []:
        if str(item.get("commonCollectBoxDetailId")) == str(common_detail_id):
            return int(item["collectBoxDetailId"])
    return None


def claim_to_shopee(source_item_id: str, common_detail_id: int) -> int:
    """认领到 Shopee 采集箱，返回草稿 ID。已认领过则复用。"""
    existing = find_shopee_draft(source_item_id, common_detail_id)
    if existing:
        return existing
    result = client().call(
        COMMON + "claimed",
        {"detailSerialNumberPlatformList": [{"detailId": common_detail_id, "platform": "shopee", "serialNumber": 1}]},
    )
    return int(result["platformCollectBoxDetailIdMap"]["shopee"][str(common_detail_id)])


def site_data(detail_id: int, site: str) -> dict:
    return client().call(SHOPEE + "get_site_detail_simple_data", {"detailId": detail_id, "site": site})


def save_site_data(detail_id: int, site: str, oss_md5: str, data: dict) -> str:
    result = client().call(
        SHOPEE + "save_site_detail_data",
        {"detailId": detail_id, "site": site, "ossMd5": oss_md5, "siteDetailSimpleData": data},
    )
    if result.get("syncErrors"):
        raise RuntimeError(f"妙手保存草稿时报同步错误：{result['syncErrors']}")
    return result.get("ossMd5", "")


def category_tree(site: str) -> dict:
    return client().call(SHOPEE + "get_category_tree_by_site", {"site": site})["cateTree"]


def category_attributes(cid: int, global_shop_id: int) -> list[dict]:
    return client().call(GLOBAL_ATTRS, {"cid": cid, "shopId": global_shop_id}).get("attributes") or []


def publish(detail_id: int, shop_id: int) -> dict:
    return client().call(SHOPEE_PUBLISH, {"shopIds": [shop_id], "detailIds": [detail_id]})


GLOBAL_SITE = "SHOPEEGLOBAL"
GLOBAL_SEARCH = "/open/v1/product/item/shopee_global/item/search_item_list"
GLOBAL_TO_SHOP = "/open/v1/product/collect_box/shopee/move_collect/save_move_collect_global_task"


def find_global_item(global_shop_id: int, title: str) -> dict | None:
    """按标题在全球店里找在售的全球商品，返回最新的一个。"""
    data = client().call(GLOBAL_SEARCH, {"pageNo": 1, "pageSize": 20, "filter": {"shopId": global_shop_id, "title": title}})
    items = [i for i in data.get("itemList") or [] if i.get("title") == title and i.get("status") != "deleted"]
    return max(items, key=lambda i: i.get("gmtCreate") or "") if items else None


def publish_global_to_shop(platform_item_id: str, shop_id: int, use_miaoshou_setting: bool = False) -> list:
    """把全球商品发布到具体店铺。要传平台的全球商品 ID（platformItemId），传妙手内部的 itemId 会报“没找到提交的商品”。

    店铺售价就是在这一步生成的，use_miaoshou_setting 决定由谁来算：
    - True（isUseShopeeGlobalSetting=1）：用妙手网页里保存的“全球产品发布设置”（定价模板 / 统一价 / 公式定价）。
      接口不能指定模板，只能引用网页上已保存的那份配置。
    - False（=0）：由 Shopee 卖家中心的“商品价格换算设置”从全球价换算。
    改全球价后要重新调用本函数，店铺售价才会更新。
    """
    result = client().call(
        GLOBAL_TO_SHOP,
        {"shopeeGlobalItemIds": [int(platform_item_id)], "shopIds": [shop_id], "isUseShopeeGlobalSetting": 1 if use_miaoshou_setting else 0},
    )
    return result.get("moveCollectTaskDetailIds") or []


MOVE_COLLECT_LIST = "/open/v1/product/collect_box/shopee/move_collect/search_move_collect_list"


def publish_records(source_item_id: str) -> list[dict]:
    """按货源 ID 读妙手的发布记录（只读）。每条有 moveCollectTaskDetailId、shopId、site、status
    （success / fail / processing / cancel）、reason、gmtCreate、platformItemId。

    全球商品发到店铺的任务也在这里，包括妙手自己生成的那条（不是我们发起的）。
    没有记录时妙手报“没有符合条件”，这里当作空列表。
    """
    try:
        data = client().call(MOVE_COLLECT_LIST, {"pageNo": 1, "pageSize": 20, "filter": {"sourceItemId": str(source_item_id)}})
    except MiaoshouError as exc:
        if "没有符合条件" in exc.reason:
            return []
        raise
    return [r for r in data.get("moveCollectDetailList") or [] if isinstance(r, dict)]


def is_published(source_item_id: str, detail_id: int) -> bool:
    """草稿是否已变成“已发布”。（发布记录接口没有权限，只能这样间接确认。）"""
    data = client().call(
        SHOPEE + "search_collect_box_detail_list",
        {"pageNo": 1, "pageSize": 20, "filter": {"status": "published", "sourceItemIdKeyword": source_item_id}},
    )
    return any(str(i.get("collectBoxDetailId")) == str(detail_id) for i in data.get("detailList") or [])
