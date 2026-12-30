"""外部出图交接。随图片子任务持久化，只在领取和交回时短暂锁定任务。"""
from __future__ import annotations

import hashlib
import hmac
import io
from pathlib import Path
import secrets
import time
from uuid import uuid4

from PIL import Image, ImageOps
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.listing import images, overlay
from app.models import Product, ProductImage, Task
from app.tasks import service
from app.tasks.state import Action, Status

MAX_BYTES = 16 * 1024 * 1024
MAX_SIDE = 4096
LEASE_SECONDS = 1200
PROVIDERS = ("codex", "agy")


class Conflict(Exception):
    """任务、原图或本轮领取凭证已经失效。"""


def lock_task(session: Session, task_id: int) -> Task:
    # SQLite 也支持条件更新。先拿到写锁再读最新队列，防止两次领取或并发交回丢失更新。
    if not images.external():
        raise Conflict("当前服务没有启用外部出图")
    changed = session.execute(
        update(Task).where(Task.id == task_id, Task.type == "listing.images", Task.status == Status.IN_PROGRESS.value,
                           Task.assignee_role == "designer", Task.reviewer_role == "image_qc")
        .values(updated_at=Task.updated_at).execution_options(synchronize_session=False)
    ).rowcount
    if changed != 1:
        raise Conflict("需要执行中的美工任务，并指定 image_qc 质检员")
    return session.get(Task, task_id, populate_existing=True)


def _job(task: Task, image: ProductImage, mode: str) -> dict:
    return {"version": uuid4().hex, "round": task.rounds_used, "sha1": image.sha1, "mode": mode}


def _progress(session: Session, task: Task, product: Product, jobs: dict, processed: int) -> dict:
    images.sync_duplicates(product)
    payload = {**task.payload, "image_jobs": jobs}
    if not jobs:
        leads = images.leaders(product)
        if any(i.status not in {"ready", "passed", "dropped"} for i in leads):
            raise ValueError("还有图片未处理，无法送审")
        note = payload.pop("image_note", "") or "图片处理完成，请质检。"
        summary = "\n".join(images.describe(i) for i in leads)
        service.save_artifact(session, task, created_by="designer", content=summary, kind="deliverable")
        service.apply_action(session, task, Action.SUBMIT, "designer", note)
    task.payload = payload
    session.commit()
    return {"submitted": not jobs, "task_id": task.id, "status": task.status, "processed": processed,
            "stage": "waiting_images" if jobs else task.status, "remaining_ids": [int(k) for k in jobs]}


def enqueue(session: Session, task: Task, product: Product, note: str = "") -> dict:
    if task.reviewer_role != "image_qc":
        raise Conflict("外部出图需要指定 image_qc 质检员")
    images.sync_duplicates(product)
    if not any(i.role == "main" and i.action != "drop" for i in product.images):
        raise ValueError("至少保留一张主图")
    jobs = dict(task.payload.get("image_jobs") or {})
    processed = 0
    if note.strip():
        task.payload = {**task.payload, "image_note": note.strip()}
    for image in images.leaders(product):
        if image.status not in {"pending", "rejected"}:
            continue
        if image.action == "keep":
            images.process_image(product, image)
            processed += 1
        elif image.action == "edit":
            image.plan = {**image.plan, "requires_qc": True}
            mode = images.edit_mode(product, image, force_mode=image.plan.get("force_mode"),
                                    overlay_lines=image.plan.get("overlay_lines"))
            image.status = "pending"
            jobs.setdefault(str(image.id), _job(task, image, mode))
    return _progress(session, task, product, jobs, processed)


def _lookup(session: Session, task: Task, image_id: int) -> tuple[Product, ProductImage, dict]:
    job = (task.payload.get("image_jobs") or {}).get(str(image_id))
    product = session.get(Product, task.payload["product_id"])
    image = next((i for i in images.leaders(product) if i.id == image_id), None) if product else None
    if (not image or not job or image.status != "pending" or image.action != "edit"
            or job["round"] != task.rounds_used or image.sha1 != job["sha1"]):
        raise Conflict("该图片不在本轮待出图列表")
    if not image.src_path or not Path(image.src_path).is_file():
        raise Conflict("找不到原图")
    if hashlib.sha1(Path(image.src_path).read_bytes()).hexdigest() != job["sha1"]:
        raise Conflict("原图内容已变更，请重新准备")
    return product, image, job


def claim(session: Session, task_id: int, provider: str) -> dict | None:
    if provider not in PROVIDERS:
        raise ValueError("仅支持 codex 或 agy")
    task = lock_task(session, task_id)
    jobs = task.payload.get("image_jobs") or {}
    if not jobs or any(j.get("deadline", 0) > time.time() for j in jobs.values()):
        return None
    key = next(iter(jobs))
    product, image, job = _lookup(session, task, int(key))
    lease = secrets.token_urlsafe(32)
    deadline = int(time.time()) + LEASE_SECONDS
    leased = {**job, "provider": provider, "deadline": deadline,
              "lease_hash": hashlib.sha256(lease.encode()).hexdigest()}
    task.payload = {**task.payload, "image_jobs": {**jobs, key: leased}}
    result = {"task_id": task_id, "image_id": image.id, "version": job["version"], "lease": lease,
              "deadline": deadline, "provider": provider, "mode": job["mode"], "size": images.image_size(product),
              "src_path": image.src_path, "preview_path": str(images.ensure_square_preview(product, image)),
              "src_url": f"/api/images/{image.id}/file?kind=src",
              "preview_url": f"/api/images/{image.id}/file?kind=preview",
              "prompt": images.edit_prompt(image, job["mode"]), "problems": image.qc.get("problems", [])}
    session.commit()
    return result


def decode(data: bytes, size: int) -> Image.Image:
    if not data or len(data) > MAX_BYTES:
        raise ValueError("出图文件为空或超过 16 MiB")
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as im:
            if im.width != im.height or not size <= im.width <= MAX_SIDE or getattr(im, "n_frames", 1) != 1:
                raise ValueError(f"需单帧正方形图片，边长 {size} 至 {MAX_SIDE} 像素")
            im.load()
            rgba = ImageOps.exif_transpose(im).convert("RGBA")
            canvas = Image.new("RGB", im.size, "white")
            canvas.paste(rgba, mask=rgba.getchannel("A"))
            return images.to_square(canvas, size)
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("无法解码图片，请交回有效的 PNG、JPEG 或 WebP 文件") from exc


def receive(session: Session, task_id: int, image_id: int, version: str, lease: str, data: bytes | None) -> dict:
    task = lock_task(session, task_id)
    product, image, job = _lookup(session, task, image_id)
    if (version != job["version"] or job.get("deadline", 0) <= time.time()
            or not hmac.compare_digest(job.get("lease_hash", ""), hashlib.sha256(lease.encode()).hexdigest())):
        raise Conflict("领取凭证已过期或不属于本轮图片")
    jobs = dict(task.payload["image_jobs"])
    key = str(image_id)
    if data is None:
        jobs[key] = _job(task, image, job["mode"])
        return _progress(session, task, product, jobs, 0)
    base = decode(data, images.image_size(product))
    mode = job["mode"]
    if mode == "overlay":
        try:
            base = images.apply_overlay_lines(base, images.ensure_square_preview(product, image),
                                              image.plan.get("captions", {}), image.plan.get("overlay_lines") or [])
        except overlay.OverlayError as exc:
            image.plan = {**image.plan, "overlay_error": str(exc)}
            jobs[key] = _job(task, image, "remove")
            return {**_progress(session, task, product, jobs, 0), "fallback": "remove"}
    out = images.product_dir(product) / "out"
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"{image_id}_{version}.jpg"
    images.save_edit(image, base, target, mode)
    image.plan = {**image.plan, "provider": job["provider"], "version": version}
    image.qc, image.oss_key = {}, None
    del jobs[key]
    return _progress(session, task, product, jobs, 1)
