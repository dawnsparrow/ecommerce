"""任务引擎：轮询需要 AI 角色处理的任务，执行一步（执行或审核），推动状态流转。

每种任务类型可以注册自己的执行器（例如第 2 阶段的生图）；没注册的走通用的文本执行器。
"""
from __future__ import annotations

import logging
import threading
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents import context
from app.agents.roles import get_role, is_agent
from app.db import SessionLocal
from app.llm import router
from app.llm.deepseek import ChatModel, LLMError, parse_json
from app.models import Task
from app.tasks import service
from app.tasks.state import Action, Status

log = logging.getLogger(__name__)

Executor = Callable[[Session, Task, ChatModel], "bool | None"]
EXECUTORS: dict[str, Executor] = {}
REVIEWERS: dict[str, Executor] = {}
AFTER_DONE: dict[str, Callable[[Session, Task], None]] = {}
DETERMINISTIC_EXECUTORS: set[str] = set()


def executor(task_type: str, *, needs_llm: bool = True):
    def register(fn: Executor) -> Executor:
        EXECUTORS[task_type] = fn
        if needs_llm:
            DETERMINISTIC_EXECUTORS.discard(task_type)
        else:
            DETERMINISTIC_EXECUTORS.add(task_type)
        return fn

    return register


def reviewer(task_type: str):
    def register(fn: Executor) -> Executor:
        REVIEWERS[task_type] = fn
        return fn

    return register


def after_done(task_type: str):
    """任务完成（含老板批准）后执行一次的动作，例如发布。"""

    def register(fn):
        AFTER_DONE[task_type] = fn
        return fn

    return register


def default_execute(session: Session, task: Task, llm: ChatModel) -> None:
    role = get_role(task.assignee_role)
    reply = parse_json(llm.chat(context.build_messages(session, task, role, "execute"), json_mode=True))
    deliverable = str(reply.get("deliverable") or "").strip()
    if not deliverable:
        raise LLMError("执行人没有给出交付物")
    service.save_artifact(session, task, created_by=role.key, content=deliverable)
    service.apply_action(session, task, Action.SUBMIT, role.key, str(reply.get("note") or "").strip())


def default_review(session: Session, task: Task, llm: ChatModel) -> None:
    role = get_role(task.reviewer_role)
    reply = parse_json(llm.chat(context.build_messages(session, task, role, "review"), json_mode=True))
    verdict = str(reply.get("verdict") or "").strip().lower()
    comments = str(reply.get("comments") or "").strip()
    if verdict not in ("pass", "reject"):
        raise LLMError(f"审核人给出了无法识别的结论：{verdict!r}")
    if verdict == "reject" and not comments:
        raise LLMError("审核人打回但没有写原因")
    service.apply_action(session, task, Action.REVIEW_PASS if verdict == "pass" else Action.REVIEW_REJECT, role.key, comments)


def step(session: Session, task: Task, llm: ChatModel | None = None) -> bool:
    """对一个任务推进一步。返回是否做了事。

    llm 不传时按这一步的角色从 config/models.toml 选模型；传了就全部用它（测试用）。
    """
    status = Status(task.status)
    if status in (Status.PENDING, Status.IN_PROGRESS) and is_agent(task.assignee_role):
        actor, run = task.assignee_role, EXECUTORS.get(task.type, default_execute)
        needs_llm = task.type not in DETERMINISTIC_EXECUTORS
        if llm is None and needs_llm and router.is_external(actor):
            return False
        if status == Status.PENDING:
            service.apply_action(session, task, Action.START, actor)
    elif status == Status.IN_REVIEW and is_agent(task.reviewer_role):
        actor, run = task.reviewer_role, REVIEWERS.get(task.type, default_review)
        needs_llm = True
        if llm is None and router.is_external(actor):
            return False
    else:
        return False

    session.commit()  # 开始状态先落库，后面出错只回滚这一步的产出
    try:
        if llm is None and needs_llm:
            llm = router.model_for(actor)
            log.debug("任务 #%s：%s 使用 %s", task.id, actor, router.spec_for(actor).label)
        if llm is not None and context.compact_thread(session, task, llm):
            session.commit()
        progressed = run(session, task, llm)
        session.commit()
        return progressed is not False  # 执行器返回 False 表示还在等别的任务，本轮没有进展
    except Exception as exc:
        session.rollback()
        log.exception("任务 #%s 执行出错", task.id)
        service.apply_action(session, task, Action.FAIL, "system", f"{type(exc).__name__}: {exc}"[:1000])
        session.commit()
    return True


def tick(llm: ChatModel | None = None, session_factory=SessionLocal) -> int:
    """处理一轮所有可推进的任务，返回推进的步数。"""
    with session_factory() as session:
        ids = session.scalars(
            select(Task.id)
            .where(Task.status.in_([Status.PENDING.value, Status.IN_PROGRESS.value, Status.IN_REVIEW.value]))
            .order_by(Task.id)
        ).all()
    done = 0
    for task_id in ids:
        with session_factory() as session:
            task = session.get(Task, task_id)
            if task and step(session, task, llm):
                done += 1
    return done + run_after_done(session_factory)


def run_after_done(session_factory=SessionLocal) -> int:
    if not AFTER_DONE:
        return 0
    with session_factory() as session:
        ids = session.scalars(
            select(Task.id).where(Task.status == Status.DONE.value, Task.type.in_(list(AFTER_DONE))).order_by(Task.id)
        ).all()
    ran = 0
    for task_id in ids:
        with session_factory() as session:
            task = session.get(Task, task_id)
            if not task or task.payload.get("after_done"):
                continue
            try:
                AFTER_DONE[task.type](session, task)
                result = "ok"
            except Exception as exc:
                session.rollback()
                task = session.get(Task, task_id)
                log.exception("任务 #%s 完成后的动作出错", task_id)
                result = f"error: {type(exc).__name__}: {exc}"[:500]
                service.add_message(session, task, "system", f"完成后的动作失败：{result}", "system")
                service.notify(task, f"[失败] 任务 #{task.id}：{task.title}\n完成后的动作失败：{result[:300]}")
            task.payload = {**task.payload, "after_done": result}
            session.commit()
            ran += 1
    return ran


class Worker:
    """后台线程：推进任务，并运行到期的定时作业。单线程顺序执行，不会并发处理同一个任务。"""

    def __init__(self, interval: float = 5.0):
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="task-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        from app import scheduler

        while not self._stop.is_set():
            try:
                tick()
            except Exception:
                log.exception("任务引擎本轮出错")
            try:
                ran = scheduler.run_due(SessionLocal)
                if ran:
                    log.info("定时作业已运行：%s", ran)
            except Exception:
                log.exception("定时作业调度出错")
            self._stop.wait(self.interval)
