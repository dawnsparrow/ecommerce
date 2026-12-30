"""定时作业调度。

作业用 @job(名称, 间隔分钟) 注册。每次运行的时间和结果存在 job_states 表里，
所以是否到期按数据库判断：关机期间漏掉的作业，开机后会立刻补跑一次。
一个作业出错不影响其他作业。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

from sqlalchemy.orm import Session

from app.models import JobState

log = logging.getLogger(__name__)

JobFn = Callable[[Session], "dict | None"]


@dataclass(frozen=True)
class Job:
    name: str
    interval_minutes: float
    fn: JobFn
    description: str = ""


JOBS: dict[str, Job] = {}


def job(name: str, interval_minutes: float, description: str = ""):
    def register(fn: JobFn) -> JobFn:
        JOBS[name] = Job(name, interval_minutes, fn, description)
        return fn

    return register


def is_due(state: JobState | None, interval_minutes: float, now: datetime) -> bool:
    return state is None or state.last_run_at is None or now - state.last_run_at >= timedelta(minutes=interval_minutes)


def run_due(session_factory, now: datetime | None = None, jobs: dict[str, Job] | None = None) -> list[str]:
    """运行所有到期的作业，返回本次运行了的作业名。"""
    ran = []
    for item in list((jobs if jobs is not None else JOBS).values()):
        if item.interval_minutes <= 0:
            continue  # 间隔设为 0 表示停用
        moment = now or datetime.now()
        with session_factory() as session:
            state = session.get(JobState, item.name)
            if not is_due(state, item.interval_minutes, moment):
                continue
            try:
                result = item.fn(session) or {}
                session.commit()
                status, detail = "ok", result
            except Exception as exc:
                session.rollback()
                log.exception("定时作业 %s 出错", item.name)
                status, detail = "error", {"error": f"{type(exc).__name__}: {exc}"[:500]}
            state = session.get(JobState, item.name) or JobState(name=item.name)
            state.last_run_at, state.last_status, state.last_result = moment, status, detail
            session.add(state)
            session.commit()
            ran.append(item.name)
    return ran
