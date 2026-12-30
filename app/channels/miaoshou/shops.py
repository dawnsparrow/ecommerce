"""把妙手里已授权的店铺同步到本地 shops 表。"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.channels.miaoshou.client import MiaoshouClient
from app.models import Shop

# 当前经营的站点；TikTok 马来西亚店开通后会自动出现
TRACKED = [("shopee", "TW"), ("shopeeGlobal", "SHOPEEGLOBAL"), ("tiktok", "MY")]


def sync_shops(session: Session, client: MiaoshouClient | None = None) -> list[Shop]:
    client = client or MiaoshouClient()
    result = []
    for platform, site in TRACKED:
        for item in client.get_shop_list(platform, site):
            shop = session.scalar(select(Shop).where(Shop.miaoshou_shop_id == item["shopId"]))
            if shop is None:
                shop = Shop(miaoshou_shop_id=item["shopId"])
                session.add(shop)
            shop.platform = item.get("platform") or platform
            shop.site = item.get("site") or site
            shop.name = item.get("platformShopName") or ""
            shop.parent_miaoshou_shop_id = item.get("parentShopId")
            shop.status = item.get("status") or ""
            shop.raw = item
            result.append(shop)
    session.flush()
    return result
