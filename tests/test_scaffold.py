"""调度器，以及各个“骨架”模块里已经可用的部分；没实现的部分要明确报“还没有实现”。"""
from datetime import datetime, timedelta

import pytest
from openpyxl import load_workbook

from app import pricing, scheduler
from app.agents import engine
from app.channels import base as channels
from app.errors import NotImplementedYet
from app.finance import profit
from app.fulfillment import forwarder, purchasing
from app.listing import pipeline as listing
from app.models import JobState, Product, SelectionCandidate, Task
from app.operations import patrol
from app.selection import pipeline as selection
from app.selection.sources import HaiyingSource, MarketFilter
from app.tasks import service
from app.tasks.state import Status

NOW = datetime(2015, 11, 14, 12, 0, 0)


# ---------- 调度器 ----------

def make_jobs(log, fail=False):
    def work(session):
        log.append("ran")
        if fail:
            raise RuntimeError("boom")
        return {"n": len(log)}

    return {"demo": scheduler.Job("demo", 10, work)}


def test_job_runs_when_due_and_not_before(session_factory):
    log = []
    jobs = make_jobs(log)
    assert scheduler.run_due(session_factory, NOW, jobs) == ["demo"]  # 从没跑过：立刻跑
    assert scheduler.run_due(session_factory, NOW + timedelta(minutes=9), jobs) == []
    assert scheduler.run_due(session_factory, NOW + timedelta(minutes=10), jobs) == ["demo"]
    with session_factory() as s:
        state = s.get(JobState, "demo")
        assert (state.last_status, state.last_result) == ("ok", {"n": 2})


def test_missed_runs_are_caught_up_after_downtime(session_factory):
    log = []
    jobs = make_jobs(log)
    scheduler.run_due(session_factory, NOW, jobs)
    # 关机两天后开机：到期判断看的是数据库里的上次运行时间，所以马上补跑一次（只补一次）
    later = NOW + timedelta(days=2)
    assert scheduler.run_due(session_factory, later, jobs) == ["demo"]
    assert scheduler.run_due(session_factory, later + timedelta(minutes=1), jobs) == []
    assert len(log) == 2


def test_failing_job_is_recorded_and_does_not_block_others(session_factory):
    log, other = [], []
    jobs = {**make_jobs(log, fail=True), "other": scheduler.Job("other", 10, lambda s: other.append(1))}
    assert scheduler.run_due(session_factory, NOW, jobs) == ["demo", "other"]
    with session_factory() as s:
        assert s.get(JobState, "demo").last_status == "error" and "boom" in s.get(JobState, "demo").last_result["error"]
        assert s.get(JobState, "other").last_status == "ok"
    assert other == [1]


def test_zero_interval_disables_a_job(session_factory):
    log = []
    assert scheduler.run_due(session_factory, NOW, {"off": scheduler.Job("off", 0, lambda s: log.append(1))}) == []
    assert log == []


def test_real_jobs_are_registered():
    import app.jobs  # noqa: F401

    assert {"orders.sync", "ops.unconfirmed_publish", "fulfillment.tick"} <= set(scheduler.JOBS)


# ---------- 没实现的部分要说清楚 ----------

def test_purchase_task_without_order_id_fails_clearly(session, session_factory, fake_llm, notifications):
    service.create_task(session, title="试 purchase", type="purchase", assignee_role="purchaser")
    session.commit()
    engine.tick(fake_llm([]), session_factory)
    with session_factory() as s:
        task = s.query(Task).one()
        assert task.status == Status.FAILED and "order_id" in task.error


def test_unimplemented_integrations_raise():
    with pytest.raises(NotImplementedYet):
        profit.import_settlement_report("x.xlsx")


def test_platform_support_is_checked_in_one_place(session):
    channels.require_supported("shopee", "TW")
    with pytest.raises(NotImplementedYet):
        channels.require_supported("tiktok", "MY")
    with pytest.raises(ValueError):
        channels.require_supported("lazada", "SG")
    with pytest.raises(listing.ListingError) as exc:
        listing.create_listing(session, "https://detail.1688.com/offer/7000000000001.html", platform="tiktok", site="MY")
    assert "还没有实现" in str(exc.value)


# ---------- 选品：手动候选与测算 ----------

def test_candidate_estimate_flags_uncompetitive_products(session):
    cheap_market = selection.add_candidate(
        session, source_url="https://detail.1688.com/offer/7000000000001.html", title="抱枕套", goods_cny=16.9, weight_g=130, market_price=150)
    good_market = selection.add_candidate(
        session, source_url="https://detail.1688.com/offer/7000000000002.html", title="抱枕套", goods_cny=16.9, weight_g=130, market_price=300)
    no_market = selection.add_candidate(
        session, source_url="https://detail.1688.com/offer/7000000000003.html", title="抱枕套", goods_cny=16.9, weight_g=130)
    expected_price = pricing.quote(pricing.load_costs("shopee_tw"), 16.9, 130).price
    assert cheap_market.estimate["target_price"] == expected_price  # 与上架流水线的定价一致
    assert cheap_market.estimate["competitive"] is False and cheap_market.estimate["profit_at_market_price"] < 0
    assert good_market.estimate["competitive"] is True
    assert no_market.estimate["competitive"] is None


def test_approving_a_candidate_starts_a_listing(session):
    candidate = selection.add_candidate(
        session, source_url="https://detail.1688.com/offer/7000000000001.html", title="抱枕套", goods_cny=16.9, weight_g=130)
    task = selection.approve_candidate(session, candidate)
    assert task.type == "listing" and candidate.status == "selected" and candidate.listing_task_id == task.id
    assert session.query(Product).one().source_item_id == "7000000000001"
    assert session.query(SelectionCandidate).one().id == candidate.id


# ---------- 采购：从商家编码还原货源 ----------

def test_seller_sku_round_trips_to_the_source():
    ref = purchasing.parse_seller_sku("7000000000001_1#米白色_40*40cm(示例枕套130g)")
    assert (ref.source_item_id, ref.color, ref.size) == ("7000000000001", "1#米白色", "40*40cm(示例枕套130g)")
    assert ref.source_url == "https://detail.1688.com/offer/7000000000001.html"
    assert purchasing.parse_seller_sku("7000000000001").color == ""
    assert purchasing.parse_seller_sku("ABC-001") is None and purchasing.parse_seller_sku("") is None


# ---------- 货代表格 ----------

LINE = forwarder.ShipmentLine(order_sn="SN1", warehouse="测试仓", item_id="70000000014", sku_id="900123", tracking_no="YT8800112233", courier="圆通速递", spec="米白色 / 40x40")


def test_forwarder_sheet_follows_the_template(tmp_path):
    target = forwarder.write_sheet([LINE, forwarder.ShipmentLine(**{**LINE.__dict__, "order_sn": "SN2"})], tmp_path / "out.xlsx")
    sheet = load_workbook(target).active
    assert sheet["B2"].value == "包裹号" and "国内快递单号" in sheet["I2"].value  # 模板的表头原样保留
    assert [sheet[f"{c}3"].value for c in "BCDEGIJ"] == ["SN1", "测试仓", "70000000014", "900123", "米白色 / 40x40", "YT8800112233", "圆通速递"]
    assert sheet["B4"].value == "SN2" and sheet["K3"].value is None  # 其他出货方式的列留空


def test_forwarder_sheet_refuses_incomplete_rows(tmp_path):
    bad = forwarder.ShipmentLine(**{**LINE.__dict__, "tracking_no": ""})
    with pytest.raises(ValueError) as exc:
        forwarder.write_sheet([LINE, bad], tmp_path / "out.xlsx")
    assert "第 2 行" in str(exc.value) and "tracking_no" in str(exc.value)
    assert not (tmp_path / "out.xlsx").exists()


# ---------- 财务 ----------

def test_order_profit_and_effective_deduction():
    result = profit.order_profit(escrow_local=200.0, exchange_rate=5.0, goods_cny=14.0, domestic_shipping_cny=4, forwarder_fee_cny=2)
    assert (result.revenue_cny, result.cost_cny, result.profit_cny) == (40.0, 20.0, 20.0) and result.margin == 0.5
    assert profit.effective_deduction_rate(pay_amount=200, escrow_amount=150) == 0.25
    with pytest.raises(ValueError):
        profit.effective_deduction_rate(0, 10)


# ---------- 运营巡检 ----------

def test_patrol_raises_an_issue_once_per_problem(session):
    product = Product(platform="shopee", site="TW", source_item_id="1", source_url="u", source_title="抱枕套", status="publish_unconfirmed", listing={"title": "範例抱枕套"})
    session.add(product)
    session.flush()
    assert patrol.check_unconfirmed_publish(session) == {"raised": 1}
    assert patrol.check_unconfirmed_publish(session) == {"raised": 0}  # 上一个任务没结束，不重复生成
    task = session.query(Task).one()
    assert task.type == "ops.issue" and task.assignee_role == "ops_analyst" and task.requires_owner_approval
    assert task.platform == "shopee" and "範例抱枕套" in task.title
    task.status = Status.DONE.value
    session.flush()
    assert patrol.check_unconfirmed_publish(session) == {"raised": 1}  # 处理完之后问题还在，会再次提出
