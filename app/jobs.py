"""已注册的定时作业。新增作业时在这里加，或在各业务模块里用 @scheduler.job 注册后在此导入。"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app import scheduler
from app.config import get_settings
from app.fulfillment.pipeline import keepalive_miaoshou_session, run_fulfillment_cycle
from app.operations import delist  # noqa: F401  注册批准后的下架工作
from app.operations import patrol  # noqa: F401  注册运营巡检的各项检查
from app.orders.sync import sync_orders


@scheduler.job("orders.sync", get_settings().order_sync_minutes, "从妙手同步订单；新订单和临近最迟发货时间的订单发提醒")
def orders_sync(session: Session) -> dict:
    return sync_orders(session)


@scheduler.job("fulfillment.tick", get_settings().fulfillment_tick_minutes, "推进可出货订单的自动采购、国内单号同步、申请运单号与推货代")
def fulfillment_tick(session: Session) -> dict:
    return run_fulfillment_cycle(session, sync=False)


@scheduler.job("miaoshou.keepalive", get_settings().miaoshou_keepalive_minutes, "妙手 ERP 网页会话保活；掉线时保留可见登录页并提醒手动完成验证码登录")
def miaoshou_keepalive(session: Session) -> dict:
    return keepalive_miaoshou_session(session)
