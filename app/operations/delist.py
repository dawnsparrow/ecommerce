"""执行老板批准的 Shopee 台湾店下架任务。"""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import pricing, scheduler
from app.config import get_settings
from app.models import Product, Task
from app.muse import actions, bridge
from app.tasks import service
from app.tasks.state import OWNER, Action, Status, TransitionError

log = logging.getLogger(__name__)

TASK_TYPE = "ops.delist"
ITEM_ID = re.compile(r"[0-9]{6,20}")
BROWSER_TIMEOUT = 120
ATTEMPT_LEASE = timedelta(minutes=5)
DEFAULT_PROFILE = "Profile 1"  # Ego Browser 的 isDefault Profile（「您的 Chrome」），日常登录 Shopee 卖家中心
RUN_LOCK = threading.Lock()  # 同一进程内定时作业与手动触发互斥；跨进程由 _claim 的条件更新兜底
TERMINAL_EXECUTION = {"confirmed", "blocked"}
RESULT_STATES = TERMINAL_EXECUTION | {"waiting_login", "retry"}
LABELS = {
    "confirmed": "已确认下架",
    "blocked": "下架执行暂停",
    "waiting_login": "待登录 Shopee，已保留批准",
    "retry": "等待重试",
}


class DelistError(Exception):
    pass


@dataclass(frozen=True)
class BrowserResult:
    state: str
    message: str


def utcnow() -> datetime:
    return datetime.now(UTC)


def seller_label() -> str:
    return str(pricing.load_site("shopee_tw").get("seller_center_shop_label") or "").strip()


def browser_profile() -> str:
    """Shopee 下架脚本固定使用的 Ego Profile：环境变量 > business.toml > Profile 1。只影响下架，不影响妙手。"""
    configured = get_settings().shopee_delist_browser_profile.strip()
    if configured:
        return configured
    try:
        configured = str(pricing.load_site("shopee_tw").get("seller_center_browser_profile") or "").strip()
    except Exception:  # noqa: BLE001  配置文件异常时仍固定到默认 Profile
        log.warning("读取 seller_center_browser_profile 失败，下架使用 %s", DEFAULT_PROFILE, exc_info=True)
        configured = ""
    return configured or DEFAULT_PROFILE


def poll_seconds() -> float:
    """下架轮询周期（秒）。停用（0）时按 60 分钟计算 waiting_login 的延后。"""
    minutes = get_settings().approved_delist_minutes
    return (minutes if minutes > 0 else 60.0) * 60


def request_delist(session: Session, *, shop_item_id: str, title: str, reason: str) -> Task:
    shop = seller_label()
    if not shop:
        raise DelistError("台湾店卖家中心名称尚未配置")
    if not ITEM_ID.fullmatch(shop_item_id) or not title.strip() or not reason.strip():
        raise DelistError("需要准确的 Shopee 商品 ID、商品名称和下架依据")

    current = session.scalars(
        select(Task).where(Task.type == TASK_TYPE, Task.status.in_([Status.AWAITING_APPROVAL, Status.DONE]))
        .order_by(Task.id.desc())
    )
    for task in current:
        if task.payload.get("shop_item_id") != shop_item_id or task.payload.get("seller_label") != shop:
            continue
        if task.payload.get("execution", {}).get("state") not in TERMINAL_EXECUTION:
            return task

    task = service.create_task(
        session, title=f"下架：{title.strip()}", type=TASK_TYPE, platform="shopee",
        description="批准后由项目后台在 Shopee 卖家中心执行下架，并回查商品状态。",
        assignee_role=OWNER, assigner="system", requires_owner_approval=True,
        payload={"shop_item_id": shop_item_id, "seller_label": shop, "site": "TW",
                 "approved_title": title.strip(), "execution": {"state": "queued"}},
    )
    service.save_artifact(
        session, task, created_by="system",
        content=f"店铺 {shop}\nShopee 商品 ID {shop_item_id}\n商品 {title.strip()}\n\n下架依据\n{reason.strip()}",
    )
    service.apply_action(session, task, Action.START, OWNER)
    return service.apply_action(session, task, Action.SUBMIT, OWNER, "等待你确认是否下架。")


def apply_decision(session: Session, task: Task, action: Action, actor: str, comment: str) -> Task:
    if actor != OWNER or action not in {Action.OWNER_APPROVE, Action.OWNER_REJECT, Action.CANCEL}:
        raise TransitionError("下架任务由老板批准、打回或取消")
    decided = session.execute(update(Task).where(
        Task.id == task.id, Task.status == Status.AWAITING_APPROVAL,
        Task.updated_at == task.updated_at, Task.payload == task.payload,
    ).values(payload={**task.payload, "approval_recorded": action == Action.OWNER_APPROVE})
        .execution_options(synchronize_session=False)).rowcount
    if decided != 1:
        raise TransitionError("下架任务已处理，请刷新查看状态")
    session.refresh(task)
    service.apply_action(session, task, action, actor, comment)
    if action == Action.OWNER_REJECT:
        service.apply_action(session, task, Action.CANCEL, OWNER, "下架请求已打回。")
    return task


def run_browser(shop_item_id: str, shop: str, title: str, *, read_only: bool = False, profile_id: str | None = None) -> BrowserResult:
    if bridge.enabled():
        return BrowserResult(*actions.shopee(shop_item_id, shop, title, read_only))
    exe = shutil.which("ego-browser")
    if not exe:
        return BrowserResult("blocked", "找不到 ego-browser 命令")
    script = Path(__file__).with_name("shopee_delist.mjs").read_text(encoding="utf-8")
    resolved_profile = (browser_profile() if profile_id is None else profile_id.strip()) or DEFAULT_PROFILE
    config = json.dumps({
        "itemId": shop_item_id, "shop": shop, "title": title,
        "readOnly": read_only, "profileId": resolved_profile,
    }, ensure_ascii=True)
    try:
        result = subprocess.run(
            [exe, "nodejs"], input=script.replace("__DELIST_CONFIG__", config).encode("utf-8"),
            capture_output=True, timeout=BROWSER_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        log.warning("下架浏览器调用超时 item=%s profile=%s", shop_item_id, resolved_profile or "(default)")
        return BrowserResult("retry", f"浏览器调用超时（>{BROWSER_TIMEOUT}s），下次会先回查商品状态")
    except OSError as exc:
        log.warning("下架浏览器启动失败 item=%s err=%s", shop_item_id, exc)
        return BrowserResult("retry", f"浏览器调用中断（{type(exc).__name__}），下次会先回查商品状态")
    output = (result.stdout + b"\n" + result.stderr).decode("utf-8", "replace")
    matches = re.findall(r"<<<DELIST>>>([^\r\n]+)<<<END>>>", output)
    if matches:
        try:
            reply = json.loads(matches[-1])
        except json.JSONDecodeError:
            reply = None
        if isinstance(reply, dict) and reply.get("state") in RESULT_STATES and isinstance(reply.get("message"), str):
            log.info("下架浏览器结果 item=%s profile=%s state=%s code=%s stage=%s", shop_item_id,
                     reply.get("profileId") or resolved_profile, reply["state"], reply.get("code"), reply.get("stage"))
            return BrowserResult(reply["state"], reply["message"])
    tail = " ".join(output.strip().splitlines()[-2:])[:160]
    log.warning("下架浏览器未返回结果 item=%s rc=%s tail=%s", shop_item_id, result.returncode, tail)
    suffix = f"（rc={result.returncode}：{tail}）" if tail else f"（rc={result.returncode}）"
    return BrowserResult("retry", f"浏览器尚未返回可核对的结果{suffix}")


def _claim(session: Session, task: Task, moment: datetime) -> str | None:
    execution = task.payload["execution"]
    state = execution["state"]
    if state in TERMINAL_EXECUTION or execution.get("run_after", 0) > moment.timestamp():
        return None
    claim = uuid4().hex
    replacement = {**task.payload, "execution": {
        **execution, "state": "running", "claim": claim, "run_after": (moment + ATTEMPT_LEASE).timestamp(),
    }}
    changed = session.execute(
        update(Task).where(Task.id == task.id, Task.status == Status.DONE, Task.payload == task.payload)
        .values(payload=replacement).execution_options(synchronize_session=False)
    ).rowcount
    session.commit()
    return claim if changed else None


@scheduler.job("ops.approved_delist", get_settings().approved_delist_minutes, "执行已批准的 Shopee 台湾店下架任务")
def run_approved(session: Session, *, browser=run_browser, now: datetime | None = None, limit: int | None = None) -> dict:
    """处理一轮已批准的下架任务：最多 limit 条，遇到 waiting_login 立即结束本轮。

    已有一轮在本进程内运行时不重复执行，返回 {"busy": True}。
    """
    if bridge.read_only():
        return {"attempted": 0, "read_only": True}
    if not RUN_LOCK.acquire(blocking=False):
        log.info("下架任务已在执行中，跳过本次触发")
        return {"attempted": 0, "busy": True}
    try:
        return _run_round(session, browser=browser, now=now, limit=limit)
    finally:
        RUN_LOCK.release()


def _run_round(session: Session, *, browser, now: datetime | None, limit: int | None) -> dict:
    moment = now or utcnow()
    max_items = max(1, limit if limit is not None else get_settings().approved_delist_batch_limit)
    counters = {"attempted": 0, "confirmed": 0, "blocked": 0, "waiting_login": 0, "retry": 0}
    tasks = list(session.scalars(select(Task).where(
        Task.type == TASK_TYPE, Task.status == Status.DONE, Task.requires_owner_approval.is_(True),
    ).order_by(Task.id)))
    for task in tasks:
        if counters["attempted"] >= max_items:
            break
        if task.payload.get("approval_recorded") is not True:
            continue
        old = task.payload["execution"]
        claim = _claim(session, task, utcnow() if bridge.enabled() and now is None else moment)
        if claim is None:
            continue
        session.refresh(task)
        product_id = task.payload["shop_item_id"]
        shop = task.payload["seller_label"]
        title = task.payload.get("approved_title")
        if bridge.enabled() and old.get("state") == "running":
            result = BrowserResult("blocked", "上次下架执行中断，请在卖家中心核对商品状态")
        elif shop != seller_label() or not ITEM_ID.fullmatch(product_id) or not title:
            result = BrowserResult("blocked", "当前配置与获批任务的店铺或商品 ID 不一致")
        else:
            result = browser(product_id, shop, title)
        counters["attempted"] += 1
        session.refresh(task)
        if (task.status != Status.DONE or task.payload.get("approval_recorded") is not True
                or task.payload["execution"].get("claim") != claim):
            continue
        state, detail = result.state, result.message
        errors = old.get("errors", 0) + (state == "retry")
        if state == "retry" and errors >= 3:
            state = "blocked"
        # waiting_login 延后一整个轮询周期，避免登录失效的任务每轮占着队头。
        delay = poll_seconds() if state == "waiting_login" else 60
        finished = now or utcnow()
        payload = {**task.payload, "execution": {
            "state": state, "detail": detail, "errors": errors,
            "run_after": (finished + timedelta(seconds=delay)).timestamp(),
        }}
        changed = session.execute(
            update(Task).where(Task.id == task.id, Task.status == Status.DONE, Task.payload == task.payload)
            .values(payload=payload).execution_options(synchronize_session=False)
        ).rowcount
        if changed != 1:
            session.rollback()
            continue
        session.refresh(task)
        if old.get("state") != state or old.get("detail") != detail:
            service.add_message(session, task, "system", f"{LABELS[state]}。{detail}", "system")
        if state == "confirmed":
            for product in session.scalars(select(Product).where(Product.platform == "shopee", Product.site == "TW")):
                if str(product.listing.get("shop_item_id") or "") == product_id:
                    product.status = "unlisted"
        if state in counters:
            counters[state] += 1
        log.info("下架任务 #%s item=%s -> %s（errors=%s）：%s", task.id, product_id, state, errors, detail)
        session.commit()
        if state == "waiting_login":
            log.warning("下架任务 #%s 遇到 Shopee 登录失效，本轮提前结束；请在 %s 重新登录卖家中心",
                        task.id, "Muse 浏览器" if bridge.enabled() else f"Ego Browser「{browser_profile()}」")
            break
    return counters
