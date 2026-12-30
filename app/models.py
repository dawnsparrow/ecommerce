"""数据模型（第 1 阶段）：店铺、任务、任务消息、产出物、角色长期准则。

商品、订单、采购等业务表在后续阶段加入。
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.storage.image_paths import ProductImagePath


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Shop(Base):
    __tablename__ = "shops"

    id: Mapped[int] = mapped_column(primary_key=True)
    miaoshou_shop_id: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    parent_miaoshou_shop_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    platform: Mapped[str] = mapped_column(String(32))
    site: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(255), default="")
    status: Mapped[str] = mapped_column(String(32), default="")
    raw: Mapped[dict] = mapped_column(JSON, default=dict)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id"), nullable=True)
    type: Mapped[str] = mapped_column(String(64), default="general", index=True)
    # 任务所属平台：shopee / tiktok；为空表示不区分平台
    platform: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)

    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    failed_from: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    assigner: Mapped[str] = mapped_column(String(64), default="owner")
    assignee_role: Mapped[str] = mapped_column(String(64))
    reviewer_role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    requires_owner_approval: Mapped[bool] = mapped_column(Boolean, default=False)

    rounds_used: Mapped[int] = mapped_column(Integer, default=0)
    max_rounds: Mapped[int] = mapped_column(Integer, default=3)

    # 线程压缩：summary 覆盖 id <= summary_upto_id 的消息
    thread_summary: Mapped[str] = mapped_column(Text, default="")
    summary_upto_id: Mapped[int] = mapped_column(Integer, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    messages: Mapped[list["TaskMessage"]] = relationship(
        back_populates="task", order_by="TaskMessage.id", cascade="all, delete-orphan"
    )
    artifacts: Mapped[list["Artifact"]] = relationship(
        back_populates="task", order_by="Artifact.id", cascade="all, delete-orphan"
    )


class WeComApprovalDelivery(Base):
    """企微审批消息的送达状态。preview_next 为空表示审批卡片已送达。"""

    __tablename__ = "wecom_approval_deliveries"

    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True)
    task_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    destination: Mapped[str] = mapped_column(String(64))
    preview_next: Mapped[int | None] = mapped_column(Integer, nullable=True)


class WeComApprovalReceipt(Base):
    """审批结论与任务变更一起入库，企微确认后标为已送达。"""

    __tablename__ = "wecom_approval_receipts"

    card_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    destination: Mapped[str] = mapped_column(String(64), index=True)
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    sent: Mapped[bool] = mapped_column(Boolean, default=False)


class TaskMessage(Base):
    """任务下的评论线程。kind: comment | submission | review | system"""

    __tablename__ = "task_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    author: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(32), default="comment")
    content: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    task: Mapped[Task] = relationship(back_populates="messages")


class Artifact(Base):
    """每一轮的产出物，按 (task, kind) 递增版本。"""

    __tablename__ = "artifacts"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    kind: Mapped[str] = mapped_column(String(64), default="deliverable")
    version: Mapped[int] = mapped_column(Integer, default=1)
    content: Mapped[str] = mapped_column(Text, default="")
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    file_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    task: Mapped[Task] = relationship(back_populates="artifacts")


class RoleMemory(Base):
    """跨任务的长期准则。role_key 为 "*" 表示所有角色都带上。"""

    __tablename__ = "role_memories"

    id: Mapped[int] = mapped_column(primary_key=True)
    role_key: Mapped[str] = mapped_column(String(64), default="*", index=True)
    content: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(64), default="owner")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Product(Base):
    """一个要上架的商品（对应一个货源链接 + 一个站点）。"""

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), default="shopee")
    site: Mapped[str] = mapped_column(String(32), default="TW")
    source: Mapped[str] = mapped_column(String(32), default="1688")
    source_item_id: Mapped[str] = mapped_column(String(64), index=True)
    source_url: Mapped[str] = mapped_column(String(512))
    source_title: Mapped[str] = mapped_column(String(512), default="")
    source_data: Mapped[dict] = mapped_column(JSON, default=dict)  # 妙手公共采集箱详情
    goods_type: Mapped[str] = mapped_column(String(16), default="general")  # general 普货 / special 特货
    common_detail_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 妙手公共采集箱 ID
    platform_detail_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 妙手平台采集箱 ID
    listing: Mapped[dict] = mapped_column(JSON, default=dict)  # 最近一次组装的草稿摘要（类目、价格等）
    status: Mapped[str] = mapped_column(String(32), default="new")  # new / drafted / publishing
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    images: Mapped[list["ProductImage"]] = relationship(
        back_populates="product", order_by="ProductImage.id", cascade="all, delete-orphan"
    )


class ProductImage(Base):
    __tablename__ = "product_images"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    role: Mapped[str] = mapped_column(String(16), default="main")  # main 主图 / color 颜色图
    position: Mapped[int] = mapped_column(Integer, default=0)
    color_name: Mapped[str | None] = mapped_column(String(128), nullable=True)  # 颜色图对应的货源颜色名
    src_url: Mapped[str] = mapped_column(String(1024))
    sha1: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    src_path: Mapped[str | None] = mapped_column(ProductImagePath(), nullable=True)
    screen: Mapped[dict] = mapped_column(JSON, default=dict)  # 筛图结果
    action: Mapped[str] = mapped_column(String(16), default="")  # keep 原样 / edit 需改图 / drop 剔除
    plan: Mapped[dict] = mapped_column(JSON, default=dict)  # 改图计划：目标文字、已尝试次数、模式
    out_path: Mapped[str | None] = mapped_column(ProductImagePath(), nullable=True)
    qc: Mapped[dict] = mapped_column(JSON, default=dict)  # 最近一次质检结果
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending / ready / passed / rejected / dropped
    oss_key: Mapped[str | None] = mapped_column(String(512), nullable=True)

    product: Mapped[Product] = relationship(back_populates="images")


class Order(Base):
    """从妙手同步来的订单包裹（一个包裹一行）。"""

    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    package_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # 妙手包裹 ID
    order_sn: Mapped[str] = mapped_column(String(64), default="", index=True)  # 平台订单号
    platform: Mapped[str] = mapped_column(String(32), default="")
    site: Mapped[str] = mapped_column(String(32), default="")
    shop_id: Mapped[int] = mapped_column(Integer, default=0)
    platform_status: Mapped[str] = mapped_column(String(64), default="")
    package_status: Mapped[str] = mapped_column(String(64), default="")
    app_package_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    logistics_no: Mapped[str | None] = mapped_column(String(128), nullable=True)
    fulfillment_state: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    fulfillment_meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    currency: Mapped[str] = mapped_column(String(8), default="")
    pay_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    escrow_amount: Mapped[float | None] = mapped_column(Float, nullable=True)  # 预估回款
    commission_fee: Mapped[float | None] = mapped_column(Float, nullable=True)
    ordered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ship_by: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 最迟发货时间
    shipped_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    summary: Mapped[str] = mapped_column(String(1000), default="")
    deadline_warned: Mapped[bool] = mapped_column(Boolean, default=False)
    raw: Mapped[dict] = mapped_column(JSON, default=dict)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class JobState(Base):
    """定时作业的上次运行情况。"""

    __tablename__ = "job_states"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_status: Mapped[str] = mapped_column(String(16), default="")
    last_result: Mapped[dict] = mapped_column(JSON, default=dict)


class SelectionCandidate(Base):
    """选品候选：一个可能要卖的商品（市场数据 + 货源 + 测算）。"""

    __tablename__ = "selection_candidates"

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), default="shopee")
    site: Mapped[str] = mapped_column(String(32), default="TW")
    title: Mapped[str] = mapped_column(String(512), default="")
    source_url: Mapped[str] = mapped_column(String(512), default="")  # 1688 货源链接
    goods_cny: Mapped[float | None] = mapped_column(Float, nullable=True)
    weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    market_price: Mapped[float | None] = mapped_column(Float, nullable=True)  # 市场上同类商品的售价（当地货币）
    market_data: Mapped[dict] = mapped_column(JSON, default=dict)  # 市场数据源返回的原始信息
    estimate: Mapped[dict] = mapped_column(JSON, default=dict)  # 利润测算
    note: Mapped[str] = mapped_column(Text, default="")
    # new 刚选出，还没有货源 / sourced 已填货源并测算 / selected 已送去上架 / rejected 不要了
    status: Mapped[str] = mapped_column(String(16), default="new")
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 选出它的选品任务
    market_product_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 市场上那个商品的 ID，用来防重复
    listing_task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PurchaseOrder(Base):
    """采购单：一个订单包裹里的一个商品行，对应一次 1688 采购。"""

    __tablename__ = "purchase_orders"
    __table_args__ = (
        Index(
            "uq_po_order_item",
            "order_id",
            "op_order_item_id",
            unique=True,
            sqlite_where=text("op_order_item_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    op_order_item_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    platform_item_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    platform_sku_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_item_id: Mapped[str] = mapped_column(String(64), default="")  # 1688 货源 ID
    source_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    source_sku_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_spec_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    seller_login_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_spec: Mapped[str] = mapped_column(String(255), default="")  # 货源规格（颜色、尺寸）
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    cost_cny: Mapped[float | None] = mapped_column(Float, nullable=True)
    shipping_cny: Mapped[float | None] = mapped_column(Float, nullable=True)
    miaoshou_purchase_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    purchase_sn: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 1688 订单号
    pay_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    courier: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tracking_no: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 国内快递单号
    status: Mapped[str] = mapped_column(String(24), default="draft")  # draft / ordered / paid / shipped / received / cancelled
    raw: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    exported_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 进过货代表格的时间
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=utcnow, onupdate=utcnow)
