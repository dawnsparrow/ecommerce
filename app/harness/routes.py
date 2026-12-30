"""/api/harness 路由定义。"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from app import db
from app.api.routes import get_session
from app.harness import service as harness_service
from app.harness.service import HarnessError
from app.listing import image_jobs
from app.web import auth
from app.muse import bridge
from app.tasks.state import Status

router = APIRouter(prefix="/api/harness", tags=["harness"])
SessionLocal = db.SessionLocal


def _handle(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except HarnessError as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    except image_jobs.Conflict as exc:
        raise HTTPException(409, str(exc)) from None


def _image_access(request: Request):
    if not auth.is_local(request) and not auth.token_ok(request.headers.get("x-access-token")):
        raise HTTPException(401, "需要同机直连或有效的访问口令")


@router.post("/tasks/{task_id}/images/claim", dependencies=[Depends(_image_access)])
def claim_image(task_id: int, provider: str, session: Session = Depends(get_session)):
    if provider not in image_jobs.PROVIDERS:
        raise HTTPException(422, "不支持的出图工具")
    return _handle(image_jobs.claim, session, task_id, provider)


def _receive(request: Request, session: Session, task_id: int, image_id: int, data: bytes | None):
    try:
        return _handle(image_jobs.receive, session, task_id, image_id, request.headers.get("x-image-version", ""),
                       request.headers.get("x-image-lease", ""), data)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/tasks/{task_id}/images/{image_id}/result", dependencies=[Depends(_image_access)])
async def upload_image(task_id: int, image_id: int, request: Request, session: Session = Depends(get_session)):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > image_jobs.MAX_BYTES:
            raise HTTPException(413, "图片不能超过 16 MiB")
        data.extend(chunk)
    return await run_in_threadpool(_receive, request, session, task_id, image_id, bytes(data))


@router.post("/tasks/{task_id}/images/{image_id}/release", dependencies=[Depends(_image_access)])
def release_image(task_id: int, image_id: int, request: Request, session: Session = Depends(get_session)):
    return _receive(request, session, task_id, image_id, None)


@router.get("/muse")
def muse_info():
    if not bridge.enabled():
        raise HTTPException(404, "当前服务未启用 Muse")
    return {"queue_id": bridge.queue_id(), "allow_writes": not bridge.read_only()}


@router.get("/queue")
def list_queue(include_failed: bool = False, session: Session = Depends(get_session)):
    """返回等待外部 harness 执行的任务列表。"""
    return _handle(harness_service.list_queue, session, include_failed=include_failed)


@router.post("/tasks/{task_id}/prepare")
def prepare_task(task_id: int, session: Session = Depends(get_session)):
    """幂等启动任务并准备执行所需上下文和前置确定性产出。"""
    return _handle(harness_service.prepare_task, session, task_id)


@router.get("/listings/{task_id}/categories")
def listing_categories(
    task_id: int,
    top_cids: str = Query(..., description="逗号分隔的 1~2 个一级类目编号"),
    session: Session = Depends(get_session),
):
    """按选定的一级类目返回全部末级类目路径。"""
    parsed: list[int] = []
    for raw in top_cids.split(","):
        text = raw.strip()
        if not text:
            continue
        try:
            parsed.append(int(text))
        except ValueError:
            raise HTTPException(422, f"top_cids 包含无效的编号：{text!r}") from None
    return _handle(harness_service.get_listing_categories, session, task_id, parsed)


@router.get("/listings/{task_id}/attributes")
def listing_attributes(
    task_id: int,
    cid: int = Query(..., description="目标末级类目编号"),
    session: Session = Depends(get_session),
):
    """返回目标末级类目的必填和选填属性规格。"""
    return _handle(harness_service.get_listing_attributes, session, task_id, cid)


@router.post("/tasks/{task_id}/submit")
def submit_task(task_id: int, body: dict[str, Any], session: Session = Depends(get_session)):
    """提交外部 harness 的决策，运行确定性校验/后处理并推进审核。"""
    result = _handle(harness_service.submit_task, session, task_id, body)
    # 让紧随 submit 的 wait 能读到本次提交。
    session.commit()
    return result


@router.get("/tasks/{task_id}/wait")
async def wait_task(
    task_id: int,
    timeout: float = Query(120.0, ge=0.0, le=600.0),
    poll_interval: float = Query(2.0, ge=0.05, le=10.0),
):
    """异步等待后台 codex 审核结束（离开 in_review 立即返回）。"""
    deadline = time.monotonic() + timeout
    while True:
        with SessionLocal() as session:
            snap = _handle(harness_service.wait_snapshot, session, task_id)
        if snap["status"] != Status.IN_REVIEW.value:
            return {**snap, "done_waiting": True}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {**snap, "done_waiting": False}
        await asyncio.sleep(min(poll_interval, remaining))
