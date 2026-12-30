"""初始数据：写入一次的长期准则。"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import RoleMemory

SEED_MEMORIES = [
    ("*", "妙手店铺列表里的 gmtExpire（授权到期时间）会自动续期。看到它临近到期不代表授权要失效，不要当成风险上报。"),
    ("*", "货代导入表格按“国内快递单号 + 物流公司”的方式填写。"),
]


def seed(session: Session) -> None:
    existing = set(session.scalars(select(RoleMemory.content).where(RoleMemory.source == "seed")))
    for role_key, content in SEED_MEMORIES:
        if content not in existing:
            session.add(RoleMemory(role_key=role_key, content=content, source="seed"))
    session.flush()
