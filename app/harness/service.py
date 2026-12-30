"""外部 harness 原生执行工作流的业务编排，复用各流程已有的确定性逻辑。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents import context, engine
from app.agents.roles import get_role, is_agent
from app.channels.miaoshou.client import MiaoshouError
from app.harness.schemas import (
    CopySubmitIn,
    GeneralSubmitIn,
    ImagesSubmitIn,
    ListingSubmitIn,
    SelectionSubmitIn,
)
from app.listing import catalog, copywriting, image_jobs, images, ops, pipeline
from app.llm import router
from app.llm.deepseek import LLMError
from app.models import Product, Task
from app.muse import bridge
from app.pricing import PricingError
from app.selection import haiying, pipeline as selection
from app.tasks import service as task_service
from app.tasks.state import Action, Status

VALID_IMAGE_ACTIONS = ("drop", "keep", "edit")
VALID_IMAGE_MODES = ("remove", "overlay", "localize")


class HarnessError(Exception):
    def __init__(self, status_code: int, detail: Any):
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def _get_task(session: Session, task_id: int) -> Task:
    task = session.get(Task, task_id)
    if task is None:
        raise HarnessError(404, f"任务 #{task_id} 不存在")
    return task


def _get_product(session: Session, task: Task) -> Product:
    product = session.get(Product, (task.payload or {}).get("product_id"))
    if product is None:
        raise HarnessError(422, f"任务 #{task.id} 没有关联商品")
    return product


def _listing_stage(session: Session, task: Task) -> str:
    product = session.get(Product, (task.payload or {}).get("product_id"))
    children = pipeline._children(session, task)
    if product is None or not product.platform_detail_id or not children:
        return "needs_ingest"
    if any(c.status != Status.DONE.value for c in children.values()):
        return "waiting_children"
    return "ready_to_assemble"


def _recent_feedback(task: Task) -> list[dict]:
    items = [m for m in task.messages if m.kind in ("review", "comment")][-8:]
    return [
        {"author": m.author, "kind": m.kind, "content": m.content, "created_at": m.created_at.isoformat()}
        for m in items
    ]


def _base_context(session: Session, task: Task) -> dict:
    role = get_role(task.assignee_role)
    return {
        "task_id": task.id,
        "parent_id": task.parent_id,
        "type": task.type,
        "platform": task.platform,
        "status": task.status,
        "title": task.title,
        "description": task.description,
        "assignee_role": task.assignee_role,
        "reviewer_role": task.reviewer_role,
        "rounds_used": task.rounds_used,
        "max_rounds": task.max_rounds,
        "role_prompt": context.system_prompt(session, role),
        "memories": context.role_memories(session, role.key),
        "dossier": context.dossier(session, task),
        "recent_feedback": _recent_feedback(task),
    }


def _children_summary(children: dict[str, Task]) -> dict[str, dict]:
    return {
        task_type: {
            "id": child.id,
            "status": child.status,
            "error": child.error,
            "rounds_used": child.rounds_used,
            "max_rounds": child.max_rounds,
        }
        for task_type, child in children.items()
    }


def list_queue(session: Session, *, include_failed: bool = False) -> list[dict]:
    statuses = [Status.PENDING.value, Status.IN_PROGRESS.value]
    if include_failed:
        statuses.append(Status.FAILED.value)
    tasks = session.scalars(select(Task).where(Task.status.in_(statuses)).order_by(Task.id)).all()
    items = []
    for task in tasks:
        if not is_agent(task.assignee_role):
            continue
        if task.type in engine.DETERMINISTIC_EXECUTORS:
            continue
        if not router.is_external(task.assignee_role):
            continue
        if task.status == Status.FAILED.value:
            stage = "failed"
        elif task.type == "listing":
            stage = _listing_stage(session, task)
        elif task.type == "listing.images" and task.payload.get("image_jobs"):
            stage = "waiting_images"
        else:
            stage = "ready"
        items.append({
            "id": task.id,
            "parent_id": task.parent_id,
            "type": task.type,
            "platform": task.platform,
            "title": task.title,
            "status": task.status,
            "stage": stage,
            "assignee_role": task.assignee_role,
            "reviewer_role": task.reviewer_role,
            "rounds_used": task.rounds_used,
            "max_rounds": task.max_rounds,
            "error": task.error,
            "updated_at": task.updated_at.isoformat() if task.updated_at else None,
        })
    return items


def prepare_task(session: Session, task_id: int) -> dict:
    task = _get_task(session, task_id)
    if task.status not in (Status.PENDING.value, Status.IN_PROGRESS.value):
        raise HarnessError(409, f"任务 #{task.id} 当前状态是 {task.status}，无法准备执行")
    if task.status == Status.PENDING.value:
        task_service.apply_action(session, task, Action.START, task.assignee_role)
        session.commit()

    base = _base_context(session, task)
    try:
        if task.type == "listing":
            product = _get_product(session, task)
            children = pipeline.ensure_ingested_and_spawned(session, task, product)
            session.commit()
            summary = _children_summary(children)
            if any(c.status != Status.DONE.value for c in children.values()):
                return {
                    **base,
                    "stage": "waiting_children",
                    "product_id": product.id,
                    "source_title": product.source_title,
                    "children": summary,
                }
            copy_task = children.get("listing.copy")
            copy_art = task_service.latest_artifact(session, copy_task) if copy_task else None
            tree = ops.category_tree(product.site)
            return {
                **base,
                "stage": "ready_to_assemble",
                "product_id": product.id,
                "source_title": product.source_title,
                "source_brief": copywriting.source_brief(product),
                "copy_data": copy_art.data if copy_art else {},
                "rejection_hints": pipeline._rejection_hints(task),
                "top_categories": catalog.top_categories(tree),
                "passed_images": [
                    {
                        "id": img.id,
                        "role": img.role,
                        "position": img.position,
                        "color_name": img.color_name,
                        "src_path": img.src_path,
                        "out_path": img.out_path,
                        "kind": (img.screen or {}).get("kind") or "",
                        "summary": (img.screen or {}).get("summary") or "",
                    }
                    for img in images.leaders(product)
                    if img.status == "passed"
                ],
                "children": summary,
            }

        if task.type == "listing.copy":
            product = _get_product(session, task)
            title_max, option_max = copywriting.site_limits(product)
            latest = task_service.latest_artifact(session, task)
            return {
                **base,
                "stage": "ready",
                "product_id": product.id,
                "source_title": product.source_title,
                "source_brief": copywriting.source_brief(product),
                "title_max": title_max,
                "option_name_max": option_max,
                "rejection_hints": pipeline._rejection_hints(task),
                "latest_copy": latest.data if latest else None,
            }

        if task.type == "listing.images":
            product = _get_product(session, task)
            images.ensure_images(session, product)
            session.commit()
            leaders = []
            for lead in images.leaders(product):
                preview = images.ensure_square_preview(product, lead)
                duplicates = [i.id for i in product.images if i.sha1 == lead.sha1 and i.id != lead.id]
                leaders.append({
                    "id": lead.id,
                    "role": lead.role,
                    "position": lead.position,
                    "color_name": lead.color_name,
                    "src_path": lead.src_path,
                    "preview_path": str(preview),
                    "preview_url": f"/api/images/{lead.id}/file?kind=preview",
                    "src_url": f"/api/images/{lead.id}/file?kind=src",
                    "out_path": lead.out_path,
                    "action": lead.action,
                    "status": lead.status,
                    "screen": lead.screen or {},
                    "plan": lead.plan or {},
                    "qc": lead.qc or {},
                    "duplicate_ids": duplicates,
                })
            return {
                **base,
                "stage": "waiting_images" if task.payload.get("image_jobs") else "ready",
                "remaining_ids": [int(k) for k in task.payload.get("image_jobs", {})],
                "image_backend": "external" if images.external() else "comfyui",
                "product_id": product.id,
                "source_title": product.source_title,
                "image_size": images.image_size(product),
                "image_text_mode": images.text_mode(product),
                "rejection_hints": pipeline._rejection_hints(task),
                "leaders": leaders,
            }

        if task.type == "selection":
            platform = task.platform or "shopee"
            site = (task.payload or {}).get("site", "TW")
            cfg = selection.load_config(f"{platform}_{site.lower()}")
            try:
                market, fresh = selection.ensure_market_fetched(session, task, cfg)
            except bridge.Pending:
                return {**base, "stage": "waiting_browser", "site": site}
            if not fresh:
                raise HarnessError(422, "按这些条件没有查到新的商品（查到的都已经是候选了）。换关键词或放宽条件再试。")
            return {
                **base,
                "stage": "ready",
                "site": site,
                "market_count": len(market),
                "fresh_count": len(fresh),
                "max_candidates": int(cfg.get("max_candidates", 10)),
                "rules": str(cfg.get("rules", "")).strip(),
                "fresh": fresh,
            }

        return {**base, "stage": "ready"}
    except HarnessError:
        raise
    except (MiaoshouError, haiying.HaiyingError, httpx.HTTPError) as exc:
        raise HarnessError(502, str(exc)) from exc
    except (pipeline.ListingError, selection.SelectionError, PricingError, ValueError, RuntimeError) as exc:
        raise HarnessError(422, str(exc)) from exc


def get_listing_categories(session: Session, task_id: int, top_cids: list[int]) -> dict:
    task = _get_task(session, task_id)
    if task.type != "listing":
        raise HarnessError(422, f"任务 #{task_id} 不是上架父任务（类型：{task.type}）")
    if not top_cids:
        raise HarnessError(422, "至少需要提供 1 个一级类目编号 top_cids")
    product = _get_product(session, task)
    try:
        tree = ops.category_tree(product.site)
    except (MiaoshouError, httpx.HTTPError) as exc:
        raise HarnessError(502, str(exc)) from exc
    leaves = catalog.leaf_categories_for(tree, top_cids)
    if not leaves:
        raise HarnessError(422, f"在一级类目 {top_cids} 下没有找到可用的末级类目")
    return {"task_id": task.id, "site": product.site, "leaves": leaves}


def get_listing_attributes(session: Session, task_id: int, cid: int) -> dict:
    task = _get_task(session, task_id)
    if task.type != "listing":
        raise HarnessError(422, f"任务 #{task_id} 不是上架父任务（类型：{task.type}）")
    product = _get_product(session, task)
    try:
        _, global_shop_id = pipeline.shop_ids(session, product)
        attrs = ops.category_attributes(cid, global_shop_id)
    except (MiaoshouError, httpx.HTTPError) as exc:
        raise HarnessError(502, str(exc)) from exc
    except pipeline.ListingError as exc:
        raise HarnessError(422, str(exc)) from exc
    return {
        "task_id": task.id,
        "site": product.site,
        "cid": cid,
        "attributes": catalog.attribute_specs(attrs, product.site),
    }


def _parse(model_cls, raw_body: dict):
    try:
        return model_cls.model_validate(raw_body)
    except ValidationError as exc:
        raise HarnessError(422, exc.errors()) from exc


def _submit_copy(session: Session, task: Task, raw_body: dict) -> dict:
    parsed = _parse(CopySubmitIn, raw_body)
    product = _get_product(session, task)
    payload = parsed.model_dump()
    problems = copywriting.validate(payload, product)
    if problems:
        raise HarnessError(422, {"message": "文案不符合格式要求", "problems": problems})
    copy = copywriting.submit_copy(session, task, product, payload)
    return {"submitted": True, "task_id": task.id, "status": task.status, "copy": copy}


def _submit_images(session: Session, task: Task, raw_body: dict) -> dict:
    parsed = _parse(ImagesSubmitIn, raw_body)
    external = images.external()
    if external:
        task = image_jobs.lock_task(session, task.id)
    elif task.payload.get("image_jobs"):
        raise HarnessError(409, "请在外部出图模式完成当前图片任务")
    product = _get_product(session, task)
    images.ensure_images(session, product)
    leads = images.leaders(product)
    leaders_by_id = {img.id: img for img in leads}
    queued = dict(task.payload.get("image_jobs") or {})
    if len({i.id for i in parsed.images}) != len(parsed.images):
        raise HarnessError(422, "同一图片只能提交一份决策")

    for item in parsed.images:
        if item.id not in leaders_by_id:
            raise HarnessError(422, f"图片 #{item.id} 不是本商品的去重主图/颜色图")
        if item.action is not None and item.action not in VALID_IMAGE_ACTIONS:
            raise HarnessError(422, f"图片 #{item.id} 的 action 无效：{item.action}（可选：{', '.join(VALID_IMAGE_ACTIONS)}）")
        if item.mode is not None and item.mode not in VALID_IMAGE_MODES:
            raise HarnessError(422, f"图片 #{item.id} 的 mode 无效：{item.mode}（可选：{', '.join(VALID_IMAGE_MODES)}）")

        img = leaders_by_id[item.id]
        previous = (img.action, img.screen, img.plan)
        changed = False
        if item.screen is not None:
            images.apply_screen(img, item.screen, action=item.action)
            changed = True
        elif item.action is not None:
            img.action = item.action
            if item.action == "drop":
                img.status = "dropped"
            changed = True

        plan = dict(img.plan or {})
        if item.captions is not None:
            plan["captions"] = {**(plan.get("captions") or {}), **item.captions}
            changed = True
        if item.lines is not None:
            if not external or item.lines != plan.get("overlay_lines") or img.status == "rejected":
                plan.pop("overlay_error", None)
            plan["overlay_lines"] = item.lines
            changed = True
        if item.mode is not None:
            plan["force_mode"] = item.mode
            changed = True
        if plan != (img.plan or {}):
            img.plan = plan

        if external:
            if img.action == "keep" and (previous[0] == "edit" or img.plan.get("requires_qc")
                                         or img.screen.get("has_watermark") or img.screen.get("watermarks")
                                         or img.screen.get("captions") or not img.screen.get("is_product")):
                raise HarnessError(422, "需编辑或已改图的图片不能标为 keep 跳过质检")
            if previous == (img.action, img.screen, img.plan):
                continue
            if img.status == "ready" and img.action != "drop":
                raise HarnessError(409, "该图已经交回，请等待质检")
            queued.pop(str(img.id), None)
            img.out_path, img.oss_key = None, None
        if changed and img.action != "drop":
            img.status = "pending"

    missing = [img.id for img in leads if not img.screen and img.action != "drop"]
    if missing:
        raise HarnessError(422, {"message": "还有未给出筛图结果的图片", "missing_ids": missing})

    images.sync_duplicates(product)
    if not any(i.role == "main" and i.action != "drop" for i in product.images):
        raise HarnessError(422, "筛图后没有可用的主图，请至少保留一张主图或换货源")

    if external:
        task.payload = {**task.payload, "image_jobs": queued}
        return image_jobs.enqueue(session, task, product, parsed.note)

    session.commit()  # 先把所有决策落库，再逐张跑耗时的 ComfyUI

    todo = [i for i in leads if i.action in ("edit", "keep") and i.status in ("pending", "rejected")]
    batch = todo[: parsed.batch_limit] if parsed.batch_limit else todo
    for img in batch:
        images.process_image(
            product,
            img,
            llm=None,
            overlay_lines=(img.plan or {}).get("overlay_lines"),
            force_mode=(img.plan or {}).get("force_mode"),
        )
        session.commit()

    remaining = [i.id for i in leads if i.action in ("edit", "keep") and i.status in ("pending", "rejected")]
    images.sync_duplicates(product)
    if remaining:
        session.commit()
        return {
            "submitted": False,
            "task_id": task.id,
            "status": task.status,
            "processed": len(batch),
            "remaining_ids": remaining,
        }

    summary = "\n".join(images.describe(i) for i in leads)
    task_service.save_artifact(session, task, created_by="designer", content=summary, kind="deliverable")
    task_service.apply_action(session, task, Action.SUBMIT, "designer", parsed.note.strip() or f"本轮处理了 {len(batch)} 张图。")
    session.commit()
    return {"submitted": True, "task_id": task.id, "status": task.status, "processed": len(batch)}


def _submit_listing(session: Session, task: Task, raw_body: dict) -> dict:
    parsed = _parse(ListingSubmitIn, raw_body)
    product = _get_product(session, task)
    children = pipeline._children(session, task)
    if not children or any(c.status != Status.DONE.value for c in children.values()):
        raise HarnessError(409, "文案和图片子任务尚未全部完成，不能组装草稿")
    copy_task = children.get("listing.copy")
    copy_art = task_service.latest_artifact(session, copy_task) if copy_task else None
    if copy_art is None:
        raise HarnessError(409, "找不到文案子任务的交付物")

    tree = ops.category_tree(product.site)
    leaf = catalog.find_leaf(tree, parsed.cid)
    if leaf is None:
        raise HarnessError(422, f"末级类目编号 {parsed.cid} 不存在或不可用")
    cid, path = leaf
    shop_id, global_shop_id = pipeline.shop_ids(session, product)
    attrs = ops.category_attributes(cid, global_shop_id)
    maps, notes = catalog.build_attribute_maps(attrs, product.site, parsed.attributes)
    resolved = {"cid": cid, "category_path": path, "attribute_maps": maps, "attribute_notes": notes}
    listing = pipeline.assemble_and_submit(session, task, product, resolved, copy_art.data, shop_id, note=parsed.note.strip())
    return {"submitted": True, "task_id": task.id, "status": task.status, "listing": listing}


def _submit_selection(session: Session, task: Task, raw_body: dict) -> dict:
    if bridge.enabled() and task.payload.get("market") is None:
        raise HarnessError(409, "请先通过 prepare 完成 Muse 海鹰查询")
    parsed = _parse(SelectionSubmitIn, raw_body)
    platform = task.platform or "shopee"
    site = (task.payload or {}).get("site", "TW")
    cfg = selection.load_config(f"{platform}_{site.lower()}")
    market, fresh = selection.ensure_market_fetched(session, task, cfg)
    candidates, summary = selection.submit_selection(
        session,
        task,
        market,
        fresh,
        cfg,
        {"picks": parsed.picks, "summary": parsed.summary},
        note=parsed.note.strip(),
    )
    return {
        "submitted": True,
        "task_id": task.id,
        "status": task.status,
        "candidate_count": len(candidates),
        "summary": summary,
    }


def _submit_general(session: Session, task: Task, raw_body: dict) -> dict:
    parsed = _parse(GeneralSubmitIn, raw_body)
    task_service.save_artifact(session, task, created_by=task.assignee_role, content=parsed.deliverable.strip())
    task_service.apply_action(session, task, Action.SUBMIT, task.assignee_role, parsed.note.strip())
    return {"submitted": True, "task_id": task.id, "status": task.status}


def submit_task(session: Session, task_id: int, raw_body: dict) -> dict:
    task = _get_task(session, task_id)
    if task.status != Status.IN_PROGRESS.value:
        raise HarnessError(409, f"任务 #{task.id} 当前状态是 {task.status}，请先调用 prepare 或等待审核完成")
    try:
        if task.type == "listing.copy":
            return _submit_copy(session, task, raw_body)
        if task.type == "listing.images":
            return _submit_images(session, task, raw_body)
        if task.type == "listing":
            return _submit_listing(session, task, raw_body)
        if task.type == "selection":
            return _submit_selection(session, task, raw_body)
        return _submit_general(session, task, raw_body)
    except HarnessError:
        raise
    except (MiaoshouError, haiying.HaiyingError, httpx.HTTPError) as exc:
        raise HarnessError(502, str(exc)) from exc
    except (pipeline.ListingError, selection.SelectionError, PricingError, LLMError, ValueError, RuntimeError) as exc:
        raise HarnessError(422, str(exc)) from exc


def wait_snapshot(session: Session, task_id: int) -> dict:
    task = _get_task(session, task_id)
    latest_msg = next((m for m in reversed(task.messages) if m.kind == "review"), None)
    latest_review = (
        {"author": latest_msg.author, "content": latest_msg.content, "created_at": latest_msg.created_at.isoformat()}
        if latest_msg
        else None
    )
    rejected_images = []
    if task.type == "listing.images" and (task.payload or {}).get("product_id"):
        product = session.get(Product, task.payload["product_id"])
        if product is not None:
            for lead in images.leaders(product):
                if lead.status == "rejected":
                    preview_path = None
                    if lead.src_path and Path(lead.src_path).exists():
                        preview_path = str(images.ensure_square_preview(product, lead))
                    rejected_images.append({
                        "id": lead.id,
                        "role": lead.role,
                        "color_name": lead.color_name,
                        "qc": lead.qc or {},
                        "out_path": lead.out_path,
                        "preview_path": preview_path,
                    })
    return {
        "task_id": task.id,
        "type": task.type,
        "status": task.status,
        "error": task.error,
        "rounds_used": task.rounds_used,
        "max_rounds": task.max_rounds,
        "latest_review": latest_review,
        "rejected_images": rejected_images,
    }
