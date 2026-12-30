"""任务状态机（纯函数，不碰数据库）。

    待分配 → 执行中 → 待审核 → 通过 → [待老板批准] → 完成
                 ↑        └ 打回（轮数 +1；达到上限则升级给老板）
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Status(StrEnum):
    PENDING = "pending"  # 待分配/待开始
    IN_PROGRESS = "in_progress"  # 执行中
    IN_REVIEW = "in_review"  # 待审核
    AWAITING_APPROVAL = "awaiting_approval"  # 审核通过，等老板批准
    ESCALATED = "escalated"  # 打回次数用尽，升级给老板
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Action(StrEnum):
    START = "start"
    SUBMIT = "submit"
    REVIEW_PASS = "review_pass"
    REVIEW_REJECT = "review_reject"
    OWNER_APPROVE = "owner_approve"
    OWNER_REJECT = "owner_reject"
    FAIL = "fail"
    RETRY = "retry"
    REOPEN = "reopen"  # 老板把已完成的任务退回重做
    CANCEL = "cancel"


TERMINAL = {Status.DONE, Status.CANCELLED}
OWNER_QUEUE = {Status.AWAITING_APPROVAL, Status.ESCALATED}
OWNER = "owner"


class TransitionError(Exception):
    pass


@dataclass(frozen=True)
class TaskView:
    status: Status
    has_reviewer: bool
    requires_owner_approval: bool
    rounds_used: int
    max_rounds: int
    failed_from: Status | None = None


@dataclass(frozen=True)
class Outcome:
    status: Status
    rounds_used: int
    failed_from: Status | None = None


def _after_pass(t: TaskView) -> Status:
    return Status.AWAITING_APPROVAL if t.requires_owner_approval else Status.DONE


def transition(t: TaskView, action: Action) -> Outcome:
    s = t.status
    keep = lambda status: Outcome(status, t.rounds_used)  # noqa: E731

    if action == Action.CANCEL and s not in TERMINAL:
        return keep(Status.CANCELLED)
    if action == Action.START and s == Status.PENDING:
        return keep(Status.IN_PROGRESS)
    if action == Action.SUBMIT and s == Status.IN_PROGRESS:
        return keep(Status.IN_REVIEW if t.has_reviewer else _after_pass(t))
    if action == Action.REVIEW_PASS and s == Status.IN_REVIEW:
        return keep(_after_pass(t))
    if action == Action.REVIEW_REJECT and s == Status.IN_REVIEW:
        used = t.rounds_used + 1
        return Outcome(Status.ESCALATED if used >= t.max_rounds else Status.IN_PROGRESS, used)
    if action == Action.OWNER_APPROVE and s in OWNER_QUEUE:
        return keep(Status.DONE)
    if action == Action.OWNER_REJECT and s in OWNER_QUEUE:
        return Outcome(Status.IN_PROGRESS, 0)  # 老板打回后重新给满轮数
    if action == Action.FAIL and s in (Status.IN_PROGRESS, Status.IN_REVIEW):
        return Outcome(Status.FAILED, t.rounds_used, failed_from=s)
    if action == Action.REOPEN and s == Status.DONE:
        return Outcome(Status.IN_PROGRESS, 0)
    if action == Action.RETRY and s == Status.FAILED:
        return keep(t.failed_from or Status.IN_PROGRESS)
    raise TransitionError(f"状态 {s.value} 下不能执行 {action.value}")


def allowed_actor(action: Action, actor: str, assignee: str, reviewer: str | None) -> bool:
    """老板可以做任何动作；角色只能做自己职责内的动作。"""
    if actor == OWNER:
        return True
    if action in (Action.START, Action.SUBMIT):
        return actor == assignee
    if action in (Action.REVIEW_PASS, Action.REVIEW_REJECT):
        return actor == reviewer
    if action == Action.FAIL:
        return actor in (assignee, reviewer, "system")
    return False
