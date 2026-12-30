from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from app import scheduler
from app.api.routes import get_session
from app.main import app
from app.models import Task
from app.operations import delist
from app.tasks.state import Action, Status, TransitionError
from app.web import auth


def request_delist(session):
    return delist.request_delist(
        session, shop_item_id="80000000408", title="網紗肩帶", reason="已核对完整的观察期数据",
    )


@pytest.fixture
def seller(monkeypatch):
    monkeypatch.setattr(delist, "seller_label", lambda: "台湾虾皮 / test-shop")


def test_delist_requires_approval_and_records_confirmation(session, seller):
    task = request_delist(session)
    browser_calls = []

    def browser(item_id, shop, title):
        browser_calls.append((item_id, shop, title))
        return delist.BrowserResult("confirmed", "卖家中心显示未上架")

    assert task.status == Status.AWAITING_APPROVAL
    assert request_delist(session).id == task.id
    assert delist.run_approved(session, browser=browser)["attempted"] == 0
    assert browser_calls == []
    delist.apply_decision(session, task, Action.OWNER_APPROVE, "owner", "")
    session.commit()
    assert delist.run_approved(session, browser=browser)["confirmed"] == 1
    session.refresh(task)
    assert task.payload["execution"]["state"] == "confirmed"
    assert browser_calls == [("80000000408", "台湾虾皮 / test-shop", "網紗肩帶")]
    assert delist.run_approved(session, browser=browser)["attempted"] == 0


def test_delist_waits_for_login_and_retries_without_new_approval(session, seller):
    task = request_delist(session)
    delist.apply_decision(session, task, Action.OWNER_APPROVE, "owner", "")
    session.commit()
    now = delist.utcnow()
    outcomes = iter([
        delist.BrowserResult("waiting_login", "请登录 Shopee 卖家中心"),
        delist.BrowserResult("confirmed", "商品已处于未上架状态"),
    ])
    browser = lambda *_: next(outcomes)
    delist.run_approved(session, browser=browser, now=now)
    session.refresh(task)
    assert task.payload["execution"]["state"] == "waiting_login"
    assert task.status == Status.DONE
    assert delist.run_approved(session, browser=browser, now=now)["attempted"] == 0
    # waiting_login 延后一整个轮询周期，周期内不再占队头
    assert task.payload["execution"]["run_after"] == pytest.approx((now + timedelta(seconds=delist.poll_seconds())).timestamp())
    assert delist.run_approved(session, browser=browser, now=now + timedelta(minutes=6))["attempted"] == 0
    later = now + timedelta(seconds=delist.poll_seconds() + 1)
    assert delist.run_approved(session, browser=browser, now=later)["confirmed"] == 1


def test_delist_rejected_request_never_runs(session, seller):
    task = request_delist(session)
    delist.apply_decision(session, task, Action.OWNER_REJECT, "owner", "先保留这款")
    session.commit()
    assert task.status == Status.CANCELLED
    assert delist.run_approved(session, browser=lambda *_: pytest.fail("下架未获批准"))["attempted"] == 0


def test_concurrent_delist_decisions_cannot_overwrite_first_decision(session_factory, seller):
    with session_factory() as first, session_factory() as second:
        task = request_delist(first)
        first.commit()
        stale = second.get(Task, task.id)
        delist.apply_decision(first, task, Action.OWNER_APPROVE, "owner", "")
        first.commit()
        with pytest.raises(TransitionError):
            delist.apply_decision(second, stale, Action.OWNER_REJECT, "owner", "")
        second.rollback()
        assert second.get(Task, task.id).payload["approval_recorded"] is True


def test_delist_mobile_approval_uses_dedicated_task_and_route(session_factory, seller, monkeypatch):
    def isolated_session():
        with session_factory() as session:
            yield session
            session.commit()

    app.dependency_overrides[get_session] = isolated_session
    monkeypatch.setattr(auth, "token_ok", lambda candidate: candidate == "test-delisting-owner")
    try:
        client = TestClient(app, client=("127.0.0.1", 1234))
        body = {"shop_item_id": "80000000408", "title": "肩帶", "reason": "旧品复核"}
        response = client.post("/api/delists", json=body)
        assert response.status_code == 201, response.text
        task_id = response.json()["id"]
        assert any(task["id"] == task_id for task in client.get("/api/approvals").json())
        assert client.post("/api/tasks", json={
            "type": "ops.delist", "assignee_role": "owner", "title": "伪造任务",
        }).status_code == 422
        action = f"/api/tasks/{task_id}/actions"
        assert client.post(action, json={"action": "owner_approve"}).status_code == 401
        client.cookies.set(auth.COOKIE, "test-delisting-owner")
        assert client.post(action, json={"action": "owner_approve"}).status_code == 200
        with session_factory() as session:
            saved = session.get(Task, task_id)
            assert saved.status == Status.DONE and saved.payload.get("approval_recorded") is True
    finally:
        app.dependency_overrides.pop(get_session, None)


def test_approved_delist_job_interval_is_configurable(monkeypatch):
    from app.config import Settings, get_settings
    assert Settings().approved_delist_minutes == 60.0
    assert Settings().approved_delist_batch_limit == 10
    assert scheduler.JOBS["ops.approved_delist"].interval_minutes == get_settings().approved_delist_minutes
    monkeypatch.setattr(delist, "get_settings", lambda: Settings(approved_delist_minutes=15))
    assert delist.poll_seconds() == 15 * 60
    monkeypatch.setattr(delist, "get_settings", lambda: Settings(approved_delist_minutes=0))
    assert delist.poll_seconds() == 60 * 60


def test_run_approved_batches_up_to_limit_and_stops_on_waiting_login(session, seller):
    items = [
        ("80000000401", "耳環 A"),
        ("80000000402", "耳環 B"),
        ("80000000403", "耳環 C"),
    ]
    tasks = []
    for item_id, title in items:
        t = delist.request_delist(session, shop_item_id=item_id, title=title, reason="测试批量")
        delist.apply_decision(session, t, Action.OWNER_APPROVE, "owner", "")
        tasks.append(t)
    session.commit()

    seen = []

    def browser(item_id, shop, title):
        seen.append(item_id)
        if item_id == "80000000402":
            return delist.BrowserResult("waiting_login", "登录已失效")
        return delist.BrowserResult("confirmed", "未上架")

    res = delist.run_approved(session, browser=browser, limit=5)
    assert res["attempted"] == 2
    assert res["confirmed"] == 1
    assert res["waiting_login"] == 1
    assert seen == ["80000000401", "80000000402"]
    session.refresh(tasks[2])
    assert tasks[2].payload["execution"]["state"] == "queued"


def test_run_approved_respects_batch_limit(session, seller):
    for i in range(3):
        t = delist.request_delist(session, shop_item_id=f"8000000050{i}", title=f"商品 {i}", reason="测试上限")
        delist.apply_decision(session, t, Action.OWNER_APPROVE, "owner", "")
    session.commit()
    res = delist.run_approved(
        session,
        browser=lambda *_: delist.BrowserResult("confirmed", "未上架"),
        limit=2,
    )
    assert res["attempted"] == 2
    assert res["confirmed"] == 2


def test_run_delists_api_endpoint(session_factory, seller, monkeypatch):
    def isolated_session():
        with session_factory() as session:
            yield session
            session.commit()

    calls = []
    monkeypatch.setattr(
        delist,
        "run_approved",
        lambda session, limit=None: (calls.append(limit), {"attempted": 0, "confirmed": 0, "limit": limit})[1],
    )
    app.dependency_overrides[get_session] = isolated_session
    try:
        client = TestClient(app, client=("127.0.0.1", 1234))
        r1 = client.post("/api/delists/run")
        assert r1.status_code == 200 and r1.json()["limit"] is None
        r2 = client.post("/api/delists/run", json={"limit": 3})
        assert r2.status_code == 200 and r2.json()["limit"] == 3
        assert calls == [None, 3]
    finally:
        app.dependency_overrides.pop(get_session, None)


def test_run_browser_injects_configured_profile(monkeypatch):
    captured = {}

    class FakeProc:
        returncode = 0
        stdout = b'<<<DELIST>>>{"state":"confirmed","message":"ok"}<<<END>>>\n'
        stderr = b""

    monkeypatch.setattr(delist.shutil, "which", lambda name: "ego-browser.exe")
    monkeypatch.setattr(delist, "browser_profile", lambda: "Profile 1")

    def fake_run(cmd, *, input, capture_output, timeout):
        captured["input"] = input.decode("utf-8")
        return FakeProc()

    monkeypatch.setattr(delist.subprocess, "run", fake_run)
    res = delist.run_browser("70000000013", "台湾虾皮 / test", "耳環")
    assert res == delist.BrowserResult("confirmed", "ok")
    assert '"profileId": "Profile 1"' in captured["input"]


def approve_items(session, count, prefix="8000000060"):
    tasks = []
    for i in range(count):
        t = delist.request_delist(session, shop_item_id=f"{prefix}{i}", title=f"商品 {i}", reason="测试批量")
        delist.apply_decision(session, t, Action.OWNER_APPROVE, "owner", "")
        tasks.append(t)
    session.commit()
    return tasks


def set_execution(session, task, **execution):
    session.execute(update(Task).where(Task.id == task.id).values(
        payload={**task.payload, "execution": execution}).execution_options(synchronize_session=False))
    session.commit()
    session.refresh(task)


def test_run_approved_default_batch_limit_comes_from_settings(session, seller, monkeypatch):
    from app.config import Settings
    monkeypatch.setattr(delist, "get_settings", lambda: Settings(approved_delist_batch_limit=3))
    approve_items(session, 5)
    res = delist.run_approved(session, browser=lambda *_: delist.BrowserResult("confirmed", "未上架"))
    assert res["attempted"] == 3 and res["confirmed"] == 3


def test_run_approved_skips_terminal_and_continues_after_retry_and_blocked(session, seller):
    tasks = approve_items(session, 5)
    set_execution(session, tasks[0], state="blocked", detail="三次重试未生效", errors=3)
    set_execution(session, tasks[1], state="confirmed", detail="已下架", errors=0)
    outcomes = {
        tasks[2].payload["shop_item_id"]: delist.BrowserResult("retry", "[no_dialog] 未出现确认框"),
        tasks[3].payload["shop_item_id"]: delist.BrowserResult("blocked", "[wrong_title@lookup_before] 名称不符"),
        tasks[4].payload["shop_item_id"]: delist.BrowserResult("confirmed", "未上架"),
    }
    seen = []

    def browser(item_id, shop, title):
        seen.append(item_id)
        return outcomes[item_id]

    res = delist.run_approved(session, browser=browser, limit=10)
    assert seen == [t.payload["shop_item_id"] for t in tasks[2:]]
    assert res == {"attempted": 3, "confirmed": 1, "blocked": 1, "waiting_login": 0, "retry": 1}
    session.refresh(tasks[0])
    assert tasks[0].payload["execution"]["state"] == "blocked"  # 终态保持不变
    session.refresh(tasks[2])
    assert tasks[2].payload["execution"]["detail"].startswith("[no_dialog]")


def test_waiting_login_stops_round_and_defers_one_poll_period(session, seller):
    tasks = approve_items(session, 4)
    now = delist.utcnow()
    seen = []

    def browser(item_id, shop, title):
        seen.append(item_id)
        return delist.BrowserResult("waiting_login", "[login_required@lookup_before] 请重新登录")

    res = delist.run_approved(session, browser=browser, now=now, limit=10)
    assert res["attempted"] == 1 and res["waiting_login"] == 1
    assert seen == [tasks[0].payload["shop_item_id"]]
    session.refresh(tasks[0])
    execution = tasks[0].payload["execution"]
    assert execution["state"] == "waiting_login" and execution["errors"] == 0
    assert execution["run_after"] == pytest.approx(now.timestamp() + delist.poll_seconds())
    for t in tasks[1:]:
        session.refresh(t)
        assert t.payload["execution"]["state"] == "queued"
    # 下一轮（未到周期）：队头被跳过，后面的任务能执行
    nxt = delist.run_approved(session, browser=lambda *_: delist.BrowserResult("confirmed", "未上架"),
                              now=now + timedelta(minutes=1), limit=10)
    assert nxt["attempted"] == 3 and nxt["confirmed"] == 3


def test_run_approved_is_mutually_exclusive(session, seller):
    approve_items(session, 1)
    assert delist.RUN_LOCK.acquire(blocking=False)
    try:
        res = delist.run_approved(session, browser=lambda *_: pytest.fail("已有一轮在执行"))
        assert res == {"attempted": 0, "busy": True}
    finally:
        delist.RUN_LOCK.release()
    assert delist.run_approved(session, browser=lambda *_: delist.BrowserResult("confirmed", "未上架"))["confirmed"] == 1


def test_run_delists_api_runs_real_round_and_rejects_concurrent(session_factory, seller):
    with session_factory() as s:
        approve_items(s, 2, prefix="8000000070")

    def isolated_session():
        with session_factory() as session:
            yield session
            session.commit()

    app.dependency_overrides[get_session] = isolated_session
    try:
        client = TestClient(app, client=("127.0.0.1", 1234))
        with patch.object(delist, "run_browser", lambda *_a, **_k: pytest.fail("不应调用真实浏览器")), \
                patch.object(delist.run_approved, "__kwdefaults__",
                             {**delist.run_approved.__kwdefaults__,
                              "browser": lambda *_: delist.BrowserResult("confirmed", "未上架")}):
            response = client.post("/api/delists/run", json={"limit": 1})
            assert response.status_code == 200, response.text
            assert response.json()["attempted"] == 1 and response.json()["confirmed"] == 1
            assert delist.RUN_LOCK.acquire(blocking=False)
            try:
                busy = client.post("/api/delists/run")
                assert busy.status_code == 409
            finally:
                delist.RUN_LOCK.release()
        assert client.post("/api/delists/run", json={"limit": 0}).status_code == 422
    finally:
        app.dependency_overrides.pop(get_session, None)


def test_run_delists_api_requires_token_from_outside(monkeypatch):
    monkeypatch.setattr(delist, "run_approved", lambda *a, **k: pytest.fail("外部未授权访问不应触发"))
    client = TestClient(app, client=("10.0.0.8", 1234))
    assert client.post("/api/delists/run").status_code in (401, 403)


def test_browser_profile_priority(monkeypatch):
    from app.config import Settings
    monkeypatch.setattr(delist.pricing, "load_site", lambda site: {"seller_center_browser_profile": "Profile 3"})
    monkeypatch.setattr(delist, "get_settings", lambda: Settings(shopee_delist_browser_profile="Profile 7"))
    assert delist.browser_profile() == "Profile 7"
    monkeypatch.setattr(delist, "get_settings", lambda: Settings())
    assert delist.browser_profile() == "Profile 3"
    monkeypatch.setattr(delist.pricing, "load_site", lambda site: {})
    assert delist.browser_profile() == "Profile 1"


def test_run_browser_parses_stage_code_and_defaults_profile(monkeypatch):
    captured = {}

    class FakeProc:
        returncode = 0
        stdout = ('noise\n<<<DELIST>>>{"state":"retry","message":"[still_listed_after_click] 回查仍为上架",'
                  '"code":"still_listed_after_click","stage":"lookup_after","profileId":"Profile 1"}<<<END>>>\n').encode()
        stderr = b""

    monkeypatch.setattr(delist.shutil, "which", lambda name: "ego-browser.exe")
    monkeypatch.setattr(delist, "browser_profile", lambda: "")

    def fake_run(cmd, *, input, capture_output, timeout):
        captured["input"] = input.decode("utf-8")
        return FakeProc()

    monkeypatch.setattr(delist.subprocess, "run", fake_run)
    res = delist.run_browser("70000000013", "台湾虾皮 / test", "耳環")
    assert res == delist.BrowserResult("retry", "[still_listed_after_click] 回查仍为上架")
    assert '"profileId": "Profile 1"' in captured["input"]
