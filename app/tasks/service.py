"""任务的增删改：所有状态变化都从这里走，保证线程里留痕、需要老板处理时发提醒。"""
from __future__ import annotations

import logging

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Artifact, Task, TaskMessage
from app.notify import wecom
from app.tasks.state import OWNER, Action, Status, TaskView, TransitionError, allowed_actor, transition

log = logging.getLogger(__name__)

STATUS_LABEL = {
    Status.PENDING: "待开始",
    Status.IN_PROGRESS: "执行中",
    Status.IN_REVIEW: "待审核",
    Status.AWAITING_APPROVAL: "待你批准",
    Status.ESCALATED: "已升级给你",
    Status.DONE: "完成",
    Status.FAILED: "失败",
    Status.CANCELLED: "已取消",
}
NOTIFY_ON = {Status.AWAITING_APPROVAL, Status.ESCALATED, Status.FAILED}


def create_task(
    session: Session,
    *,
    title: str,
    assignee_role: str,
    description: str = "",
    type: str = "general",
    platform: str | None = None,
    payload: dict | None = None,
    reviewer_role: str | None = None,
    requires_owner_approval: bool = False,
    max_rounds: int = 3,
    assigner: str = OWNER,
    parent_id: int | None = None,
) -> Task:
    task = Task(
        title=title,
        description=description,
        type=type,
        platform=platform,
        payload=payload or {},
        assignee_role=assignee_role,
        reviewer_role=reviewer_role,
        requires_owner_approval=requires_owner_approval,
        max_rounds=max_rounds,
        assigner=assigner,
        parent_id=parent_id,
        status=Status.PENDING.value,
    )
    session.add(task)
    session.flush()
    return task


def add_message(session: Session, task: Task, author: str, content: str, kind: str = "comment") -> TaskMessage:
    msg = TaskMessage(task_id=task.id, author=author, kind=kind, content=content)
    session.add(msg)
    session.flush()
    return msg


def save_artifact(
    session: Session,
    task: Task,
    *,
    created_by: str,
    content: str = "",
    kind: str = "deliverable",
    data: dict | None = None,
    file_path: str | None = None,
) -> Artifact:
    latest = session.scalar(
        select(func.max(Artifact.version)).where(Artifact.task_id == task.id, Artifact.kind == kind)
    )
    artifact = Artifact(
        task_id=task.id,
        kind=kind,
        version=(latest or 0) + 1,
        content=content,
        data=data or {},
        file_path=file_path,
        created_by=created_by,
    )
    session.add(artifact)
    session.flush()
    return artifact


def latest_artifact(session: Session, task: Task, kind: str = "deliverable") -> Artifact | None:
    return session.scalar(
        select(Artifact).where(Artifact.task_id == task.id, Artifact.kind == kind).order_by(Artifact.version.desc())
    )


def notify(task: Task, text: str) -> None:
    base = get_settings().public_base_url.rstrip("/")
    link = f"\n查看并处理：{base}/m#task/{task.id}" if base else ""
    wecom.send_text(text + link, task.platform)


def apply_action(session: Session, task: Task, action: Action, actor: str, comment: str = "") -> Task:
    if not allowed_actor(action, actor, task.assignee_role, task.reviewer_role):
        raise TransitionError(f"{actor} 无权对任务 #{task.id} 执行 {action.value}")
    view = TaskView(
        status=Status(task.status),
        has_reviewer=bool(task.reviewer_role),
        requires_owner_approval=task.requires_owner_approval,
        rounds_used=task.rounds_used,
        max_rounds=task.max_rounds,
        failed_from=Status(task.failed_from) if task.failed_from else None,
    )
    outcome = transition(view, action)
    if action in {Action.OWNER_APPROVE, Action.OWNER_REJECT, Action.REOPEN, Action.CANCEL}:
        # 同时从审批页和企微处理时，只接受仍基于当前状态和版本的操作。
        with session.no_autoflush:
            changed = session.execute(
                update(Task).where(Task.id == task.id, Task.status == task.status, Task.updated_at == task.updated_at)
                .values(updated_at=Task.updated_at).execution_options(synchronize_session=False)
            ).rowcount
        if changed != 1:
            raise TransitionError("任务已更新，请查看最新版本再操作")
    before = view.status
    task.status = outcome.status.value
    task.rounds_used = outcome.rounds_used
    task.failed_from = outcome.failed_from.value if outcome.failed_from else None
    task.error = comment if action == Action.FAIL else None

    kind = {
        Action.SUBMIT: "submission",
        Action.REVIEW_PASS: "review",
        Action.REVIEW_REJECT: "review",
        Action.OWNER_APPROVE: "review",
        Action.OWNER_REJECT: "review",
        Action.REOPEN: "review",
    }.get(action, "system")
    verdict = {
        Action.REVIEW_PASS: "【审核通过】",
        Action.REVIEW_REJECT: "【打回】",
        Action.OWNER_APPROVE: "【批准】",
        Action.OWNER_REJECT: "【打回】",
        Action.REOPEN: "【退回重做】",
    }.get(action, "")
    text = (verdict + comment).strip() or f"{STATUS_LABEL[before]} → {STATUS_LABEL[outcome.status]}"
    add_message(session, task, actor, text, kind)
    if action == Action.REVIEW_REJECT and outcome.status == Status.ESCALATED:
        add_message(session, task, "system", f"已打回 {task.rounds_used} 次仍未通过，升级给老板处理。", "system")

    if action == Action.REOPEN:
        task.payload = {k: v for k, v in task.payload.items() if k != "after_done"}
    if outcome.status in NOTIFY_ON:
        detail = f"\n原因：{comment[:300]}" if outcome.status == Status.FAILED and comment else ""
        notify(task, f"[{STATUS_LABEL[outcome.status]}] 任务 #{task.id}：{task.title}{detail}")
    session.flush()
    return task
