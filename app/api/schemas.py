from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    assignee_role: str
    description: str = ""
    type: str = "general"
    platform: str | None = Field(default=None, pattern="^(shopee|tiktok)$")
    payload: dict = Field(default_factory=dict)
    reviewer_role: str | None = None
    requires_owner_approval: bool = False
    max_rounds: int = Field(default=3, ge=1, le=10)
    parent_id: int | None = None


class MessageOut(ORM):
    id: int
    author: str
    kind: str
    content: str
    created_at: datetime


class ArtifactOut(ORM):
    id: int
    kind: str
    version: int
    content: str
    data: dict
    file_path: str | None
    created_by: str
    created_at: datetime


class TaskOut(ORM):
    id: int
    parent_id: int | None
    type: str
    platform: str | None
    title: str
    description: str
    payload: dict
    status: str
    error: str | None
    assigner: str
    assignee_role: str
    reviewer_role: str | None
    requires_owner_approval: bool
    rounds_used: int
    max_rounds: int
    created_at: datetime
    updated_at: datetime


class TaskDetail(TaskOut):
    thread_summary: str
    messages: list[MessageOut]
    artifacts: list[ArtifactOut]


class CommentIn(BaseModel):
    content: str = Field(min_length=1)
    author: str = "owner"


class ActionIn(BaseModel):
    action: str
    actor: str = "owner"
    comment: str = ""
    # 人工提交时随 submit 一起给出的交付物
    deliverable: str | None = None


class DelistIn(BaseModel):
    shop_item_id: str = Field(pattern=r"^[0-9]{6,20}$")
    title: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=4000)


class DelistRunIn(BaseModel):
    limit: int | None = Field(default=None, ge=1, le=50)


class ListingIn(BaseModel):
    source_url: str = Field(min_length=10)
    platform: str = "shopee"
    site: str = "TW"
    goods_type: str = "general"  # general 普货 / special 特货


class ImageOut(ORM):
    id: int
    role: str
    position: int
    color_name: str | None
    src_url: str
    action: str
    status: str
    screen: dict
    plan: dict
    qc: dict
    out_path: str | None


class ProductOut(ORM):
    id: int
    platform: str
    site: str
    source_item_id: str
    source_url: str
    source_title: str
    goods_type: str
    platform_detail_id: int | None
    listing: dict
    status: str
    created_at: datetime


class ProductDetail(ProductOut):
    images: list[ImageOut]


class OrderOut(ORM):
    id: int
    package_id: str
    order_sn: str
    platform: str
    site: str
    platform_status: str
    package_status: str
    currency: str
    pay_amount: float | None
    escrow_amount: float | None
    commission_fee: float | None
    ordered_at: datetime | None
    ship_by: datetime | None
    shipped_at: datetime | None
    cancelled_at: datetime | None
    summary: str


class SelectionIn(BaseModel):
    """建选品任务。不填的项用 config/selection.toml 的默认值。"""

    platform: str = "shopee"
    site: str = "TW"
    keywords: list[str] = []
    price_min: float | None = Field(default=None, ge=0)
    price_max: float | None = Field(default=None, gt=0)
    monthly_sales_min: int | None = Field(default=None, ge=0)
    listed_within_days: int | None = Field(default=None, ge=0)
    overseas_shops_only: bool | None = None
    pages_per_keyword: int | None = Field(default=None, ge=1, le=5)
    note: str = ""


class CandidateSourceIn(BaseModel):
    source_url: str = Field(min_length=10)


class CandidateIn(BaseModel):
    source_url: str = Field(min_length=10)
    title: str = Field(min_length=1)
    goods_cny: float = Field(gt=0)
    weight_g: float = Field(gt=0)
    platform: str = "shopee"
    site: str = "TW"
    market_price: float | None = Field(default=None, gt=0)
    note: str = ""


class CandidateOut(ORM):
    id: int
    task_id: int | None = None
    market_data: dict = {}
    platform: str
    site: str
    title: str
    source_url: str
    goods_cny: float | None
    weight_g: float | None
    market_price: float | None
    estimate: dict
    note: str
    status: str
    listing_task_id: int | None
    created_at: datetime


class MemoryIn(BaseModel):
    content: str = Field(min_length=1)
    role_key: str = "*"


class MemoryOut(ORM):
    id: int
    role_key: str
    content: str
    source: str
    active: bool
    created_at: datetime


class ShopOut(ORM):
    id: int
    miaoshou_shop_id: int
    parent_miaoshou_shop_id: int | None
    platform: str
    site: str
    name: str
    status: str
    synced_at: datetime


class PurchaseOrderOut(ORM):
    id: int
    order_id: int
    op_order_item_id: str | None
    platform_item_id: str | None
    platform_sku_id: str | None
    source_item_id: str
    source_url: str | None
    source_sku_id: str | None
    source_spec_id: str | None
    seller_login_id: str | None
    source_spec: str
    quantity: int
    cost_cny: float | None
    shipping_cny: float | None
    purchase_sn: str | None
    pay_url: str | None
    courier: str | None
    tracking_no: str | None
    status: str
    created_at: datetime
    updated_at: datetime | None


class FulfillmentOrderOut(ORM):
    id: int
    package_id: str
    order_sn: str
    platform: str
    site: str
    platform_status: str
    package_status: str
    logistics_no: str | None
    fulfillment_state: str | None
    fulfillment_meta: dict
    pay_amount: float | None
    escrow_amount: float | None
    summary: str
    ordered_at: datetime | None
    ship_by: datetime | None
    shipped_at: datetime | None
    cancelled_at: datetime | None
    purchase_orders: list[PurchaseOrderOut] = []


class FulfillmentRunIn(BaseModel):
    sync: bool = True
    dry_run: bool = False
    order_sn: str | None = None


class FulfillmentRetryIn(BaseModel):
    override_buyer_message: bool = False
