"""市场数据源：找出某个站点上在卖、卖得动的商品。

目前唯一的数据源是海鹰数据。它没有可用的接口（官方 API 另收费），只能用已登录的浏览器调用页面背后的查询，
实现在 app/selection/haiying.py。使用强度必须像人一样：每天有页数上限，不做批量抓取，登录令牌不离开浏览器。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol



@dataclass(frozen=True)
class MarketFilter:
    """筛选条件。默认榜单全是一元占位商品，必须带条件才有意义。"""

    site: str = "TW"
    title_contains: str = ""
    title_excludes: str = ""
    category_ids: tuple[int, ...] = ()
    price_min: float | None = None
    price_max: float | None = None
    monthly_sales_min: int | None = None
    monthly_sales_max: int | None = None
    listed_within_days: int | None = None  # 只看最近多少天内上架的
    overseas_shops_only: bool = False  # 只看海外（跨境）店铺：说明跨境卖家做得动
    order_by: str = "monthly_sales"  # monthly_sales / total_sold
    pages: int = 2


@dataclass(frozen=True)
class MarketProduct:
    """市场上的一个在售商品。字段对应海鹰商品搜索的返回。"""

    platform: str
    site: str
    product_id: str
    title: str
    price: float
    price_min: float | None = None
    price_max: float | None = None
    total_sold: int | None = None
    monthly_sales: int | None = None
    monthly_revenue: float | None = None
    sales_growth_7d: float | None = None
    sales_growth_30d: float | None = None
    liked_count: int | None = None
    rating_count: int | None = None
    listed_on: str | None = None
    category_path: str = ""
    sku_count: int | None = None
    shop_id: str = ""
    shop_name: str = ""
    shop_location: str = ""
    image: str = ""
    url: str = ""  # 商品在平台上的链接
    raw: dict = field(default_factory=dict, compare=False)


class MarketDataSource(Protocol):
    name: str

    def search(self, query: MarketFilter) -> list[MarketProduct]: ...


class HaiyingSource:
    """海鹰数据（Shopee 台湾站）。取数细节见 app/selection/haiying.py。"""

    name = "haiying"

    def search(self, query: MarketFilter) -> list[MarketProduct]:
        from app.selection import haiying

        return haiying.search(query)
