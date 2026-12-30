from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.roles import ROLES
from app.llm import router as model_router
from app.api import schemas
from app.channels.miaoshou.client import MiaoshouError
from app.channels.miaoshou.shops import sync_shops
from app.db import SessionLocal
from app.listing import images
from app.listing.pipeline import ListingError, create_listing
from app.config import DATA_DIR
from app import scheduler
from app.models import JobState, Order, Product, ProductImage, RoleMemory, SelectionCandidate, Shop, Task
from app.operations import delist
from app.pricing import PricingError
from app.selection import pipeline as selection
from app.orders.sync import sync_orders
from app.fulfillment import pipeline as fulfillment
from app.tasks import service
from app.tasks.state import OWNER, OWNER_QUEUE, Action, TransitionError
from app.web import auth

router = APIRouter(prefix="/api")


def get_session():
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _task(session: Session, task_id: int) -> Task:
    task = session.get(Task, task_id)
    if task is None:
        raise HTTPException(404, f"任务 #{task_id} 不存在")
    return task


def _check_role(key: str | None, field: str) -> None:
    if key is not None and (key not in ROLES or not ROLES[key].enabled):
        raise HTTPException(422, f"{field} 不是可用的角色：{key}")


@router.get("/roles")
def list_roles():
    return [
        {
            "key": r.key, "name": r.name, "human": r.human, "enabled": r.enabled, "tools": r.tools, "prompt": r.prompt,
            "model": None if r.human else model_router.spec_for(r.key).label,
        }
        for r in ROLES.values()
    ]


@router.post("/tasks", response_model=schemas.TaskOut, status_code=201)
def create_task(body: schemas.TaskCreate, session: Session = Depends(get_session)):
    if body.type == delist.TASK_TYPE:
        raise HTTPException(422, "下架任务请使用 /api/delists")
    _check_role(body.assignee_role, "assignee_role")
    _check_role(body.reviewer_role, "reviewer_role")
    if body.reviewer_role == body.assignee_role:
        raise HTTPException(422, "执行人和审核人不能是同一个角色")
    if body.parent_id is not None:
        _task(session, body.parent_id)
    return service.create_task(session, **body.model_dump())


@router.get("/tasks", response_model=list[schemas.TaskOut])
def list_tasks(
    status: str | None = None,
    type: str | None = None,
    platform: str | None = None,
    parent_id: int | None = None,
    limit: int = 100,
    session: Session = Depends(get_session),
):
    query = select(Task).order_by(Task.id.desc()).limit(min(limit, 500))
    if status:
        query = query.where(Task.status.in_(status.split(",")))
    if type:
        query = query.where(Task.type == type)
    if platform:
        query = query.where(Task.platform == platform)
    if parent_id is not None:
        query = query.where(Task.parent_id == parent_id)
    return session.scalars(query).all()


@router.get("/approvals", response_model=list[schemas.TaskOut])
def approval_queue(session: Session = Depends(get_session)):
    """等老板处理的任务：待批准 + 已升级。"""
    return session.scalars(
        select(Task).where(Task.status.in_([s.value for s in OWNER_QUEUE])).order_by(Task.updated_at)
    ).all()


@router.get("/tasks/{task_id}", response_model=schemas.TaskDetail)
def get_task(task_id: int, session: Session = Depends(get_session)):
    return _task(session, task_id)


@router.post("/tasks/{task_id}/comments", response_model=schemas.MessageOut, status_code=201)
def add_comment(task_id: int, body: schemas.CommentIn, session: Session = Depends(get_session)):
    return service.add_message(session, _task(session, task_id), body.author, body.content)


@router.post("/tasks/{task_id}/actions", response_model=schemas.TaskOut)
def do_action(task_id: int, body: schemas.ActionIn, request: Request, session: Session = Depends(get_session)):
    task = _task(session, task_id)
    try:
        action = Action(body.action)
    except ValueError:
        raise HTTPException(422, f"未知动作：{body.action}，可选：{[a.value for a in Action]}") from None
    try:
        if task.type == delist.TASK_TYPE:
            if not (auth.token_ok(request.cookies.get(auth.COOKIE)) or auth.token_ok(request.headers.get("x-access-token"))):
                raise HTTPException(401, "下架审批需要老板的访问口令")
            decided = delist.apply_decision(session, task, action, OWNER, body.comment)
            # 下一请求可能在响应发出后立即执行下架，不能等依赖清理时才提交审批。
            session.commit()
            return decided
        if (task.type == "listing.images" and action in {Action.SUBMIT, Action.REVIEW_PASS}
                and (images.external() or task.payload.get("image_jobs"))):
            raise TransitionError("外部图片任务必须通过图片交付流程和质检")
        if action == Action.SUBMIT and body.deliverable:
            service.save_artifact(session, task, created_by=body.actor, content=body.deliverable)
        return service.apply_action(session, task, action, body.actor, body.comment)
    except TransitionError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/delists", response_model=schemas.TaskOut, status_code=201)
def new_delist(body: schemas.DelistIn, session: Session = Depends(get_session)):
    """按 Shopee 商品 ID 提交台湾店下架审批，批准后由后台执行。"""
    try:
        task = delist.request_delist(session, **body.model_dump())
        session.commit()
        return task
    except delist.DelistError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/delists/run")
def run_delists_now(body: schemas.DelistRunIn | None = None, session: Session = Depends(get_session)):
    """立即执行一轮已批准的 Shopee 台湾店下架任务（只处理老板已批准的任务）。

    与定时作业共用互斥锁：已有一轮在执行时返回 409，不会重复操作浏览器。
    返回本轮 attempted / confirmed / retry / blocked / waiting_login 统计。
    """
    result = delist.run_approved(session, limit=body.limit if body else None)
    if result.get("busy"):
        raise HTTPException(409, "已有一轮下架任务正在执行，请稍后查看结果")
    return result


@router.post("/listings", response_model=schemas.TaskOut, status_code=201)
def new_listing(body: schemas.ListingIn, session: Session = Depends(get_session)):
    """给一个 1688 链接，启动上架流水线。返回父任务。"""
    try:
        return create_listing(session, body.source_url, body.platform, body.site, body.goods_type)
    except ListingError as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/products", response_model=list[schemas.ProductOut])
def list_products(session: Session = Depends(get_session)):
    return session.scalars(select(Product).order_by(Product.id.desc())).all()


@router.get("/products/{product_id}", response_model=schemas.ProductDetail)
def get_product(product_id: int, session: Session = Depends(get_session)):
    product = session.get(Product, product_id)
    if product is None:
        raise HTTPException(404, f"商品 #{product_id} 不存在")
    return product


@router.get("/images/{image_id}/file")
def image_file(image_id: int, kind: str = "out", session: Session = Depends(get_session)):
    """商品图片文件。支持成品图、供应商原图和方形预览图。"""
    image = session.get(ProductImage, image_id)
    if kind not in {"out", "src", "preview"}:
        raise HTTPException(422, "kind 只能是 out、src 或 preview")
    path = (image.out_path if kind == "out" else image.src_path) if image else None
    if not path or not Path(path).is_file():
        raise HTTPException(404, "图片不存在")
    if DATA_DIR.resolve() not in Path(path).resolve().parents:
        raise HTTPException(403, "不允许访问这个路径")
    if kind == "preview":
        path = images.ensure_square_preview(image.product, image)
        if DATA_DIR.resolve() not in path.resolve().parents:
            raise HTTPException(403, "不允许访问这个路径")
    return FileResponse(path, headers={"Cache-Control": "private, max-age=3600"})


@router.get("/orders", response_model=list[schemas.OrderOut])
def list_orders(limit: int = 100, session: Session = Depends(get_session)):
    return session.scalars(select(Order).order_by(Order.id.desc()).limit(min(limit, 500))).all()


@router.post("/orders/sync")
def sync_orders_now(session: Session = Depends(get_session)):
    """立即从妙手同步一次订单（平时每隔几分钟自动同步）。"""
    try:
        return sync_orders(session)
    except MiaoshouError as exc:
        raise HTTPException(502, str(exc)) from None


@router.get("/jobs")
def list_jobs(session: Session = Depends(get_session)):
    """定时作业及其上次运行情况。"""
    states = {s.name: s for s in session.scalars(select(JobState))}
    return [
        {
            "name": j.name, "description": j.description, "interval_minutes": j.interval_minutes,
            "last_run_at": states[j.name].last_run_at if j.name in states else None,
            "last_status": states[j.name].last_status if j.name in states else "",
            "last_result": states[j.name].last_result if j.name in states else {},
        }
        for j in scheduler.JOBS.values()
    ]


@router.post("/selections", response_model=schemas.TaskOut, status_code=201)
def create_selection(body: schemas.SelectionIn, session: Session = Depends(get_session)):
    """建一个选品任务：查市场数据、筛出候选、出报告。会消耗海鹰当天的查询页数。"""
    try:
        task = selection.create_selection(session, **body.model_dump())
        session.commit()
        return task
    except selection.SelectionError as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/candidates", response_model=list[schemas.CandidateOut])
def list_candidates(status: str | None = None, task_id: int | None = None, session: Session = Depends(get_session)):
    query = select(SelectionCandidate).order_by(SelectionCandidate.id.desc())
    if status:
        query = query.where(SelectionCandidate.status.in_(status.split(",")))
    if task_id is not None:
        query = query.where(SelectionCandidate.task_id == task_id)
    return session.scalars(query).all()


def _candidate(session: Session, candidate_id: int) -> SelectionCandidate:
    candidate = session.get(SelectionCandidate, candidate_id)
    if candidate is None:
        raise HTTPException(404, "候选不存在")
    return candidate


@router.post("/candidates/{candidate_id}/source", response_model=schemas.CandidateOut)
def attach_candidate_source(candidate_id: int, body: schemas.CandidateSourceIn, session: Session = Depends(get_session)):
    """给候选补上 1688 货源链接：经妙手读出货价和重量，做利润测算。约需半分钟。"""
    try:
        return selection.attach_source(session, _candidate(session, candidate_id), body.source_url)
    except (selection.SelectionError, ListingError, PricingError, MiaoshouError, RuntimeError) as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/candidates/{candidate_id}/reject", response_model=schemas.CandidateOut)
def reject_candidate(candidate_id: int, session: Session = Depends(get_session)):
    candidate = _candidate(session, candidate_id)
    if candidate.status == "selected":
        raise HTTPException(409, "这个候选已经送去上架，不能再放弃")
    candidate.status = "rejected"
    return candidate


@router.post("/candidates", response_model=schemas.CandidateOut, status_code=201)
def add_candidate(body: schemas.CandidateIn, session: Session = Depends(get_session)):
    """手动记录一个选品候选，系统给出利润测算。（自动找候选还没实现）"""
    try:
        return selection.add_candidate(session, **body.model_dump())
    except PricingError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/candidates/{candidate_id}/approve", response_model=schemas.TaskOut)
def approve_candidate(candidate_id: int, session: Session = Depends(get_session)):
    """选中这个候选：为它建上架任务。"""
    candidate = session.get(SelectionCandidate, candidate_id)
    if candidate is None:
        raise HTTPException(404, "候选不存在")
    if candidate.status == "selected":
        raise HTTPException(409, f"这个候选已经选中过（上架任务 #{candidate.listing_task_id}）")
    try:
        return selection.approve_candidate(session, candidate)
    except (ListingError, selection.SelectionError) as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/memories", response_model=list[schemas.MemoryOut])
def list_memories(session: Session = Depends(get_session)):
    return session.scalars(select(RoleMemory).order_by(RoleMemory.id)).all()


@router.post("/memories", response_model=schemas.MemoryOut, status_code=201)
def add_memory(body: schemas.MemoryIn, session: Session = Depends(get_session)):
    if body.role_key != "*":
        _check_role(body.role_key, "role_key")
    memory = RoleMemory(role_key=body.role_key, content=body.content, source="owner")
    session.add(memory)
    session.flush()
    return memory


@router.delete("/memories/{memory_id}", status_code=204)
def disable_memory(memory_id: int, session: Session = Depends(get_session)):
    memory = session.get(RoleMemory, memory_id)
    if memory is None:
        raise HTTPException(404, "准则不存在")
    memory.active = False


@router.get("/shops", response_model=list[schemas.ShopOut])
def list_shops(session: Session = Depends(get_session)):
    return session.scalars(select(Shop).order_by(Shop.id)).all()


@router.post("/shops/sync", response_model=list[schemas.ShopOut])
def sync(session: Session = Depends(get_session)):
    try:
        return sync_shops(session)
    except MiaoshouError as exc:
        raise HTTPException(502, str(exc)) from None


@router.get("/fulfillment/orders", response_model=list[schemas.FulfillmentOrderOut])
def list_fulfillment(limit: int = 50, session: Session = Depends(get_session)):
    """查看最近订单及其自动采购、快递和货代履约状态。"""
    return fulfillment.list_fulfillment_orders(session, limit=limit)


@router.post("/fulfillment/run")
def run_fulfillment(body: schemas.FulfillmentRunIn, session: Session = Depends(get_session)):
    """立即同步并推进一轮自动采购与履约。"""
    try:
        return fulfillment.run_fulfillment_cycle(
            session,
            sync=body.sync,
            dry_run=body.dry_run,
            order_sn=body.order_sn,
        )
    except MiaoshouError as exc:
        raise HTTPException(502, str(exc)) from None


@router.post("/fulfillment/keepalive")
def keepalive_fulfillment(session: Session = Depends(get_session)):
    """对妙手 ERP 网页会话做一次只读保活；掉线时保留可见登录页并提醒手动登录。"""
    return fulfillment.keepalive_miaoshou_session(session)


@router.post("/fulfillment/orders/{order_id}/retry", response_model=schemas.FulfillmentOrderOut)
def retry_fulfillment(order_id: int, body: schemas.FulfillmentRetryIn, session: Session = Depends(get_session)):
    """核对阻塞项后手动放行，让订单继续自动履约。"""
    try:
        order = fulfillment.retry_order(session, order_id, override_buyer_message=body.override_buyer_message)
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(404 if "不存在" in msg else 409, msg) from None
    return fulfillment.order_overview(session, order)
