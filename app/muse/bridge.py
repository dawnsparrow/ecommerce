"""同一服务账号下的本地浏览器队列。与业务库分开，不需要开放操作浏览器的网络端口。"""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import sqlite3
import time
from uuid import uuid4

from app.config import DATA_DIR, get_settings
from app.muse.results import validate

DB = DATA_DIR / "muse-browser.db"
WRITES = {"miaoshou.order", "miaoshou.push", "shopee.delist"}
READS = {"haiying.search", "miaoshou.keep_alive", "miaoshou.check_session",
         "miaoshou.sync_purchase_status", "miaoshou.preview", "miaoshou.forwarder", "shopee.inspect"}


def enabled() -> bool:
    return get_settings().browser_backend == "muse"


def read_only() -> bool:
    return enabled() and not get_settings().muse_allow_writes


class Pending(Exception):
    """外部智能体需要先返回浏览器结果，再继续 prepare。"""


@contextmanager
def _transaction():
    if not enabled():
        raise ValueError("当前未启用 Muse 浏览器")
    DB.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(DB, timeout=5)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, action TEXT NOT NULL, payload TEXT NOT NULL,
            deadline REAL NOT NULL, lease TEXT, result TEXT, cache_key TEXT UNIQUE,
            heartbeat REAL, verified INTEGER NOT NULL DEFAULT 0)""")
        db.execute("DELETE FROM jobs WHERE deadline <= ? OR heartbeat < ?", (time.time(), time.time() - 10))
        yield db


def queue_id() -> str:
    """确保同机命令指向服务实际使用的持久化队列。"""
    with _transaction() as db:
        db.execute("CREATE TABLE IF NOT EXISTS identity (id TEXT PRIMARY KEY)")
        row = db.execute("SELECT id FROM identity").fetchone()
        if row:
            return row["id"]
        value = uuid4().hex
        db.execute("INSERT INTO identity VALUES(?)", (value,))
        return value


def _insert(db, action, payload, seconds, cache_key=None):
    if action not in READS | WRITES or (action in WRITES and read_only()):
        raise ValueError("不允许执行该浏览器动作")
    job_id = uuid4().hex
    now = time.time()
    db.execute("INSERT INTO jobs(id,action,payload,deadline,cache_key,heartbeat) VALUES(?,?,?,?,?,?)",
               (job_id, action, json.dumps(payload, ensure_ascii=False, allow_nan=False),
                now + seconds, cache_key, None if cache_key else now))
    return job_id


def search_page(cache_key: str, body: dict) -> dict:
    """按选品任务和筛选条件建任务。已查页面保留一天，避免重复扣页数。"""
    with _transaction() as db:
        row = db.execute("SELECT result FROM jobs WHERE cache_key=?", (cache_key,)).fetchone()
        if not row:
            _insert(db, "haiying.search", {"bodies": [body]}, 900, cache_key)
        elif row["result"]:
            result = json.loads(row["result"])
            if result["state"] != "ok":
                db.execute("DELETE FROM jobs WHERE cache_key=?", (cache_key,))
            return result
    raise Pending


def probe(item_id: str | None = None) -> dict:
    """供同一智能体轮流提交只读检查、执行浏览器操作、取回结果。"""
    key, action, target = "probe", "miaoshou.keep_alive", {}
    if item_id is not None:
        from app.operations.delist import ITEM_ID, seller_label

        shop = seller_label()
        if not ITEM_ID.fullmatch(item_id) or not shop:
            raise ValueError("需要有效的 Shopee 商品 ID 和已配置的店铺")
        key, action = f"probe:{shop}:{item_id}", "shopee.inspect"
        target = {"shop": shop, "itemId": item_id}
    with _transaction() as db:
        row = db.execute("SELECT result FROM jobs WHERE cache_key=?", (key,)).fetchone()
        if not row:
            _insert(db, action, target, 300, key)
        elif row["result"]:
            db.execute("DELETE FROM jobs WHERE cache_key=?", (key,))
            result = json.loads(row["result"])
            if result["state"] == "ok" and not target.items() <= result["data"].items():
                return {"state": "blocked", "message": "店铺或商品 ID 不匹配"}
            return result
    return {"state": "waiting_browser"}


def request(action: str, payload: dict) -> dict:
    """有同步调用方的单次交接。退出或超时不重新分配已领取的操作。"""
    timeout = get_settings().muse_timeout_seconds
    with _transaction() as db:
        job_id = _insert(db, action, payload, timeout)
    end = time.monotonic() + timeout
    heartbeat = time.monotonic()
    try:
        with closing(sqlite3.connect(DB)) as db:
            while time.monotonic() < end:
                row = db.execute("SELECT result FROM jobs WHERE id=?", (job_id,)).fetchone()
                if not row:
                    break
                if row[0]:
                    return json.loads(row[0])
                if time.monotonic() - heartbeat >= 2:
                    with db:
                        db.execute("UPDATE jobs SET heartbeat=? WHERE id=?", (time.time(), job_id))
                    heartbeat = time.monotonic()
                time.sleep(0.15)
    finally:
        with _transaction() as db:
            db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
    raise TimeoutError("Muse 浏览器任务超时")


def _claim():
    with _transaction() as db:
        if db.execute("SELECT 1 FROM jobs WHERE lease IS NOT NULL AND result IS NULL").fetchone():
            return None
        row = db.execute("SELECT * FROM jobs WHERE result IS NULL ORDER BY rowid LIMIT 1").fetchone()
        if not row:
            return None
        action = row["action"]
        if action not in READS | WRITES or (action in WRITES and read_only()):
            raise ValueError("当前执行端禁止领取此动作")
        payload = json.loads(row["payload"])
        if action == "haiying.search":
            from app.selection.haiying import HaiyingError, reserve_pages

            try:
                reserve_pages(len(payload["bodies"]))
            except HaiyingError as exc:
                db.execute("UPDATE jobs SET result=? WHERE id=?",
                           (json.dumps({"state": "blocked", "message": str(exc)}), row["id"]))
                return None
        lease = uuid4().hex
        db.execute("UPDATE jobs SET lease=? WHERE id=?", (lease, row["id"]))
        return {"id": row["id"], "lease": lease, "action": action, "mutating": action in WRITES,
                "deadline": row["deadline"], "payload": payload}


def claim(wait: float = 0) -> dict | None:
    end = time.monotonic() + wait
    while True:
        result = _claim()
        if result or time.monotonic() >= end:
            return result
        time.sleep(0.15 if wait <= 2 else 0.5)


def verify(job_id: str, lease: str) -> dict:
    """点击提交前复核领取凭证、时限及调用方心跳。一次动作只允许核验一次。"""
    with _transaction() as db:
        row = db.execute("SELECT * FROM jobs WHERE id=? AND lease=? AND result IS NULL AND verified=0",
                         (job_id, lease)).fetchone()
        if not row or row["action"] not in WRITES or read_only() or row["deadline"] <= time.time() + 5:
            raise ValueError("写操作已核验、即将超时或不允许执行，请停止操作")
        db.execute("UPDATE jobs SET verified=1 WHERE id=?", (job_id,))
        return {"action": row["action"], "payload": json.loads(row["payload"]), "deadline": row["deadline"]}


def finish(job_id: str, lease: str, result: dict) -> None:
    with _transaction() as db:
        row = db.execute("SELECT * FROM jobs WHERE id=? AND lease=? AND result IS NULL", (job_id, lease)).fetchone()
        if not row:
            raise ValueError("任务已过期、已提交或领取凭证不匹配")
        checked = validate(row["action"], json.loads(row["payload"]), result)
        if row["action"] in WRITES and checked["state"] in {"ordered", "confirmed"} and not row["verified"]:
            raise ValueError("未在执行前核验写操作，如已操作请报 needs_check")
        deadline = row["deadline"]
        if row["action"] == "haiying.search" and row["cache_key"] and checked["state"] == "ok":
            deadline = time.time() + 86400
        db.execute("UPDATE jobs SET result=?,deadline=? WHERE id=?",
                   (json.dumps(checked, allow_nan=False), deadline, job_id))
