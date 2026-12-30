"""运营巡检（骨架）。

每项检查是一个定时作业：查出问题就调用 raise_issue() 生成一个 ops.issue 任务，
由运营分析师分析原因并提出具体动作，运营相关的改价和广告预算需要老板批准。
同一个问题（相同的 key）在上一个任务结束前不会重复生成。

已实现：生成问题任务的机制，以及“发布后一直没确认上架”这一项检查。
计划中的检查（数据还没接通，没有注册）：
    滞销           上架多日没有订单                      需要订单和商品的对应关系
    货源失效       1688 货源下架、涨价、缺货             需要定期重新采集货源
    售后与取消率   退货退款、取消订单的比例异常           妙手有售后列表接口，待接入
    价格竞争力     我们的售价明显高于市场同类             需要选品的市场数据
流量、转化、广告数据妙手不提供，只能从卖家中心导出报表。
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import scheduler
from app.models import Product, Task
from app.tasks import service
from app.tasks.state import Status

ISSUE_TYPE = "ops.issue"
OPEN_STATUSES = [s.value for s in (Status.PENDING, Status.IN_PROGRESS, Status.IN_REVIEW, Status.AWAITING_APPROVAL, Status.ESCALATED, Status.FAILED)]


def raise_issue(session: Session, *, key: str, title: str, description: str, platform: str | None = None, payload: dict | None = None) -> Task | None:
    """生成一个运营问题任务。同一个 key 已有未结束的任务时不重复生成，返回 None。"""
    for existing in session.scalars(select(Task).where(Task.type == ISSUE_TYPE, Task.status.in_(OPEN_STATUSES))):
        if existing.payload.get("issue_key") == key:
            return None
    return service.create_task(
        session,
        title=title,
        description=description + "\n\n请分析原因，给出具体可执行的动作。涉及改价或广告预算的动作只提建议，由老板决定。",
        type=ISSUE_TYPE,
        platform=platform,
        payload={"issue_key": key, **(payload or {})},
        assignee_role="ops_analyst",
        requires_owner_approval=True,
        assigner="system",
    )


@scheduler.job("ops.unconfirmed_publish", 360, "发布后一直没确认上架的商品，提醒老板去卖家中心核对")
def check_unconfirmed_publish(session: Session) -> dict:
    raised = 0
    for product in session.scalars(select(Product).where(Product.status == "publish_unconfirmed")):
        issue = raise_issue(
            session,
            key=f"unconfirmed_publish:{product.id}",
            title=f"发布未确认：{product.listing.get('title') or product.source_title}",
            description=f"商品 #{product.id} 已提交发布，但系统没能确认它出现在店铺里。失败原因在妙手后台的发布记录里。",
            platform=product.platform,
            payload={"product_id": product.id},
        )
        raised += issue is not None
    return {"raised": raised}
