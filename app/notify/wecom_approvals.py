"""企微群审批，复用项目的任务状态机和 Agent 重做流程。"""
from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import or_, select, tuple_

from app.config import Settings
from app.db import SessionLocal
from app.models import Task, WeComApprovalDelivery, WeComApprovalReceipt
from app.notify.wecom_listing_preview import DraftImage, draft_parts
from app.operations import delist
from app.tasks import service
from app.tasks.state import Action, OWNER, OWNER_QUEUE, Status, TransitionError

CARD_ID = r"([0-9]{1,18})-[0-9a-f]{16}"
REJECT = re.compile(rf"打回\s+#?(?P<card>{CARD_ID})\s+(?P<comment>.+)", re.DOTALL)
CONFIRM_LABELS = {"listing": "确认发布", delist.TASK_TYPE: "确认下架"}


@dataclass(frozen=True)
class Reply:
    text: str = ""
    card: dict | None = None
    userids: tuple[str, ...] = ()
    followup: str = ""


class ApprovalFlow:
    def __init__(self, settings: Settings, sessions=SessionLocal):
        self.settings = settings
        self.sessions = sessions
        self.chat_id = settings.wecom_bot_chat_id.strip()
        self.bot_id = settings.wecom_bot_id.strip()
        self.secret = settings.wecom_bot_secret.strip().encode()
        self.approvers = {value for value in re.split(r"[,，\s]+", settings.wecom_bot_approver_ids) if value}
        self.destination = hmac.new(self.secret, f"{self.bot_id}\n{self.chat_id}".encode(), "sha256").hexdigest()
        self._last_scanned_task = 0
        self._last_scanned_receipt: tuple[datetime, str] | None = None

    def _card_id(self, task: Task) -> str:
        revision = f"{self.destination}:{task.id}:{task.status}:{task.updated_at.isoformat()}"
        return f"{task.id}-{hashlib.sha256(revision.encode()).hexdigest()[:16]}"

    def _card(self, task: Task, card_id: str, *, subtitle="", confirm=False) -> dict:
        if confirm:
            buttons = [self._button(CONFIRM_LABELS[task.type], "confirm", 2), self._button("返回", "back", 1)]
        else:
            buttons = [self._button("批准", "approve", 1), self._button("打回并填写意见", "reject", 2)]
        card = {
            "card_type": "button_interaction", "task_id": card_id,
            "main_title": {"title": f"任务 #{task.id} · {service.STATUS_LABEL[Status(task.status)]}", "desc": task.title[:112]},
            "sub_title_text": subtitle or f"打回时请填写意见，任务编号 #{card_id}",
            "button_list": buttons,
        }
        if task.type == delist.TASK_TYPE:
            card["horizontal_content_list"] = [
                {"keyname": "店铺", "value": str(task.payload.get("seller_label") or "")[:30]},
                {"keyname": "商品 ID", "value": str(task.payload.get("shop_item_id") or "")},
            ]
        if base := self.settings.public_base_url.rstrip("/"):
            card["card_action"] = {"type": 1, "url": f"{base}/m#task/{task.id}"}
        return card

    @staticmethod
    def _button(text: str, key: str, style: int) -> dict:
        return {"text": text, "key": key, "style": style}

    def pending_cards(self) -> list[dict]:
        if not self.chat_id:
            return []
        with self.sessions() as session:
            query = select(Task).outerjoin(WeComApprovalDelivery).where(
                Task.status.in_(OWNER_QUEUE), or_(
                    WeComApprovalDelivery.task_id.is_(None),
                    WeComApprovalDelivery.task_updated_at != Task.updated_at,
                    WeComApprovalDelivery.destination != self.destination,
                    WeComApprovalDelivery.preview_next.is_not(None),
                ),
            ).order_by(Task.id).limit(10)
            tasks = session.scalars(query.where(Task.id > self._last_scanned_task)).all()
            if not tasks and self._last_scanned_task:
                tasks = session.scalars(query).all()
            self._last_scanned_task = tasks[-1].id if tasks else 0
            return [self._card(task, self._card_id(task)) for task in tasks]

    def preview(self, card_id: str) -> tuple[int, list[str | DraftImage]] | None:
        with self.sessions() as session:
            task = session.get(Task, int(card_id.split("-", 1)[0]))
            if not task or task.status not in OWNER_QUEUE or not hmac.compare_digest(self._card_id(task), card_id):
                return None
            delivery = session.get(WeComApprovalDelivery, task.id)
            if delivery and delivery.destination == self.destination and delivery.task_updated_at == task.updated_at:
                if delivery.preview_next is None:
                    return None
                return delivery.preview_next, draft_parts(session, task, card_id)
            return 0, draft_parts(session, task, card_id)

    def record_delivery(self, card_id: str, preview_next: int | None = None) -> bool:
        with self.sessions.begin() as session:
            task = session.get(Task, int(card_id.split("-", 1)[0]))
            if task and hmac.compare_digest(self._card_id(task), card_id):
                session.merge(WeComApprovalDelivery(
                    task_id=task.id, task_updated_at=task.updated_at, destination=self.destination, preview_next=preview_next,
                ))
                return True
            return False

    def pending_receipts(self) -> list[tuple[str, str]]:
        if not self.chat_id:
            return []
        with self.sessions() as session:
            receipt_order = (WeComApprovalReceipt.created_at, WeComApprovalReceipt.card_id)
            query = select(*receipt_order, WeComApprovalReceipt.content).where(
                WeComApprovalReceipt.destination == self.destination, WeComApprovalReceipt.sent.is_(False),
            ).order_by(*receipt_order).limit(10)
            rows = []
            if self._last_scanned_receipt:
                rows = session.execute(query.where(tuple_(*receipt_order) > self._last_scanned_receipt)).all()
            if not rows:
                rows = session.execute(query).all()
            self._last_scanned_receipt = (rows[-1].created_at, rows[-1].card_id) if rows else None
            return [(card_id, content) for _, card_id, content in rows]

    def mark_receipt_sent(self, card_id: str) -> None:
        with self.sessions.begin() as session:
            receipt = session.get(WeComApprovalReceipt, card_id)
            if receipt and receipt.destination == self.destination:
                receipt.sent = True

    def handle(self, frame: dict) -> Reply | None:
        body = frame.get("body") or {}
        user_id = (body.get("from") or {}).get("userid")
        if body.get("aibotid") != self.bot_id or not user_id or body.get("chattype") != "group":
            return None
        chat_id = body.get("chatid")
        if not chat_id:
            return None
        if body.get("msgtype") == "text":
            if user_id not in self.approvers:
                return None
            content = str((body.get("text") or {}).get("content") or "").strip()
            content = re.sub(r"^@[^\r\n]+?\s+(?=打回(?:\s|$)|查看群ID$)", "", content, count=1)
            if content == "查看群ID":
                return Reply(text=f"当前群 ID：{chat_id}")
            if chat_id != self.chat_id or not content.startswith("打回"):
                return None
            match = REJECT.fullmatch(content)
            if not match or not match["comment"].strip():
                return Reply(text="请按卡片上的格式回复：打回 #任务编号 修改意见")
            comment = match["comment"].strip()
            if len(comment) > 2000:
                return Reply(text="修改意见请控制在 2000 字以内。")
            return self._decide(match["card"], user_id, "reject_with_comment", comment)
        if chat_id != self.chat_id or body.get("msgtype") != "event":
            return None
        event = body.get("event") or {}
        if event.get("eventtype") != "template_card_event":
            return None
        card_event = event.get("template_card_event") or event
        key, card_id = card_event.get("event_key"), card_event.get("task_id")
        if key in {"approve", "confirm", "back", "reject"} and isinstance(card_id, str) and re.fullmatch(CARD_ID, card_id):
            if user_id not in self.approvers:
                return self._result_card(card_id, "当前账号没有审批权限。", (user_id,), button_text="无审批权限")
            return self._decide(card_id, user_id, key)
        if key == "done" and isinstance(card_id, str) and re.fullmatch(CARD_ID, card_id):
            return self._result_card(card_id, "该审批已处理，无需重复操作。", (user_id,), button_text="已处理")
        return None

    def _decide(self, card_id: str, user_id: str, key: str, comment: str = "") -> Reply:
        is_text = key == "reject_with_comment"
        try:
            with self.sessions.begin() as session:
                task = session.get(Task, int(card_id.split("-", 1)[0]))
                if task is None or task.status not in OWNER_QUEUE or not hmac.compare_digest(self._card_id(task), card_id):
                    raise TransitionError("此轮审批已失效，请使用最新卡片。")
                if key == "reject":
                    instruction = f"请在群聊天输入框 @机器人\n打回 #{card_id} 修改意见"
                    if task.type == "listing":
                        instruction += "\n文案重做请在意见前加「文案：」。"
                    followup = f"**任务 #{task.id} · 填写打回意见**\n{task.title}\n\n{instruction}"
                    return Reply(card=self._card(task, card_id, subtitle=instruction), userids=(user_id,), followup=followup)
                if key == "back":
                    return Reply(card=self._card(task, card_id), userids=(user_id,))
                if key == "approve" and task.type in CONFIRM_LABELS:
                    subtitle = f"请核对任务详情。点击「{CONFIRM_LABELS[task.type]}」后，后台会执行该操作。"
                    return Reply(card=self._card(task, card_id, subtitle=subtitle, confirm=True), userids=(user_id,))
                action = Action.OWNER_REJECT if is_text else Action.OWNER_APPROVE
                if task.type == delist.TASK_TYPE:
                    delist.apply_decision(session, task, action, OWNER, comment)
                    message = "已打回，下架请求已取消。" if is_text else "已批准，等待后台执行下架。"
                else:
                    if is_text and task.type == "listing" and (copy := re.fullmatch(r"文案[：:]\s*(.*)", comment, re.DOTALL)):
                        child = session.scalar(select(Task).where(Task.parent_id == task.id, Task.type == "listing.copy"))
                        if not copy[1].strip() or child is None or child.status != Status.DONE:
                            raise TransitionError("请填写具体文案意见，并确认文案子任务已完成。")
                        service.apply_action(session, child, Action.REOPEN, OWNER, copy[1].strip())
                    service.apply_action(session, task, action, OWNER, comment)
                    message = "已打回，意见已记入任务。" if is_text else "已批准。"
                session.add(WeComApprovalReceipt(
                    card_id=card_id, destination=self.destination,
                    content=f"**任务 #{task.id} · {message}**\n{task.title}\n审批编号 #{card_id}",
                ))
                reply = (
                    Reply(text=f"任务 #{task.id} {message}")
                    if is_text
                    else self._result_card(
                        card_id,
                        f"任务 #{task.id} {message}",
                        button_text="已打回" if is_text else "已批准",
                        task=task,
                    )
                )
        except TransitionError as exc:
            return Reply(text=str(exc)) if is_text else self._result_card(card_id, str(exc), (user_id,), button_text="已失效")
        return reply

    def _result_card(
        self,
        card_id: str,
        title: str,
        userids: tuple[str, ...] = (),
        *,
        button_text: str = "已处理",
        task: Task | None = None,
    ) -> Reply:
        main_title: dict[str, str] = {"title": title[:26]}
        if task is not None:
            main_title["desc"] = task.title[:30]
        card: dict = {
            "card_type": "button_interaction",
            "task_id": card_id,
            "main_title": main_title,
            "button_list": [self._button(button_text[:10], "done", 2)],
        }
        if len(title) > 26:
            card["sub_title_text"] = title[:112]
        if task is not None:
            if task.type == delist.TASK_TYPE:
                card["horizontal_content_list"] = [
                    {"keyname": "店铺", "value": str(task.payload.get("seller_label") or "")[:26]},
                    {"keyname": "商品 ID", "value": str(task.payload.get("shop_item_id") or "")[:26]},
                ]
            if base := self.settings.public_base_url.rstrip("/"):
                card["card_action"] = {"type": 1, "url": f"{base}/m#task/{task.id}"}
        return Reply(card=card, userids=userids)
