"""销售平台抽象：上层流程只面对“入库货源、保存草稿、发布”这些统一动作，每个平台各自实现。

现状：Shopee 的实现就是 app/listing/（经妙手开放接口），还没有改造成这个接口的形状；
TikTok 等店铺开通后按这个接口实现，届时再把 Shopee 的流水线也收拢进来。
"""
from __future__ import annotations

from typing import Protocol

from app.errors import NotImplementedYet

# 平台 → 已接通的站点
SUPPORTED: dict[str, tuple[str, ...]] = {"shopee": ("TW",)}
PLANNED: dict[str, tuple[str, ...]] = {"tiktok": ("MY",)}


class SalesChannel(Protocol):
    """一个销售平台（经某个接入方式）要提供的能力。"""

    platform: str

    def ingest(self, source_url: str, source_item_id: str) -> dict:
        """把货源采集成平台草稿，返回 {"draft_id", "source", "draft"}。"""

    def save_draft(self, draft_id: int, site: str, data: dict) -> None:
        """保存草稿内容（标题、描述、图片、类目属性、规格与价格、物流）。"""

    def publish(self, draft_id: int, site: str) -> dict:
        """发布草稿。只能在老板批准后调用。"""

    def categories(self, site: str) -> dict:
        """类目树。"""

    def attributes(self, site: str, category_id: int) -> list[dict]:
        """类目属性。"""


def require_supported(platform: str, site: str) -> None:
    """平台和站点没接通时抛错，说明是计划中还是不认识。"""
    if site in SUPPORTED.get(platform, ()):
        return
    if site in PLANNED.get(platform, ()):
        raise NotImplementedYet(f"{platform} {site} 上架", "店铺开通后实现这个平台的 SalesChannel。")
    raise ValueError(f"不支持的平台或站点：{platform} {site}。已接通：{SUPPORTED}")
