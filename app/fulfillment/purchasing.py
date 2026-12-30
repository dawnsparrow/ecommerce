"""采购跟单入口与商家编码解析。

订单怎么对应到货源：上架时每个规格的商家编码保留了货源信息，形如 "货源ID_货源颜色名_货源尺寸名"
（见 app/listing/assemble.py），老商品则会通过妙手发布记录反查 1688 货源链接。
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.agents import engine
from app.llm.deepseek import ChatModel
from app.models import Order, Task


@dataclass(frozen=True)
class SourceRef:
    """从商家编码还原出的货源信息。"""

    source_item_id: str
    color: str = ""
    size: str = ""

    @property
    def source_url(self) -> str:
        return f"https://detail.1688.com/offer/{self.source_item_id}.html"


def parse_seller_sku(seller_sku: str) -> SourceRef | None:
    """商家编码形如 "7000000000001_1#米白色_40*40cm(示例枕套130g)"。不是这个形状的返回 None。"""
    parts = (seller_sku or "").split("_", 2)
    if not parts[0].isdigit() or len(parts[0]) < 6:
        return None
    return SourceRef(parts[0], parts[1] if len(parts) > 1 else "", parts[2] if len(parts) > 2 else "")


@engine.executor("purchase", needs_llm=False)
def execute_purchase(session: Session, task: Task, llm: ChatModel):
    from app.fulfillment.pipeline import run_fulfillment_cycle

    order_id = (task.payload or {}).get("order_id")
    if not order_id:
        raise ValueError("采购任务缺少 order_id")
    order = session.get(Order, int(order_id))
    if order is None:
        raise ValueError(f"订单 #{order_id} 不存在")
    summary = run_fulfillment_cycle(session, sync=False, order_sn=order.order_sn)
    if summary.get("read_only"):
        return False
    detail = (summary.get("details") or [{}])[0]
    return f"订单 {order.order_sn} 履约推进完成：状态 {detail.get('state')}，动作 {detail.get('action')}"
