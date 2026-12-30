from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import DATA_DIR, get_settings


class Base(DeclarativeBase):
    pass


def make_engine(url: str | None = None):
    url = url or get_settings().db_url
    if url.startswith("sqlite:///") and ":memory:" not in url:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url, connect_args={"check_same_thread": False} if url.startswith("sqlite") else {})
    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _pragmas(dbapi_conn, _):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.close()

    return engine


engine = make_engine()
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def init_db(bind=None) -> None:
    from app import models  # noqa: F401  注册所有表

    bind = bind or engine
    Base.metadata.create_all(bind)
    _add_missing_columns(bind)
    _ensure_indexes(bind)


def _ensure_indexes(bind) -> None:
    """确保轻量迁移后已有表上存在必要的唯一索引。"""
    from sqlalchemy import text

    with bind.begin() as conn:
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_po_order_item "
                "ON purchase_orders (order_id, op_order_item_id) "
                "WHERE op_order_item_id IS NOT NULL"
            )
        )


def _add_missing_columns(bind) -> None:
    """轻量迁移：模型里新增的可空列，自动补到已有的表上（只加列，不改不删）。"""
    from sqlalchemy import inspect, text

    inspector = inspect(bind)
    with bind.begin() as conn:
        for table in Base.metadata.sorted_tables:
            existing = {c["name"] for c in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name not in existing:
                    if not column.nullable and column.default is None and column.server_default is None:
                        raise RuntimeError(f"{table.name}.{column.name} 是新增的非空列，需要手动迁移")
                    ddl = f"ALTER TABLE {table.name} ADD COLUMN {column.name} {column.type.compile(bind.dialect)}"
                    conn.execute(text(ddl))


@contextmanager
def session_scope():
    session: Session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
