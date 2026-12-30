"""选品：海鹰请求体、用量上限、选品任务全流程（市场数据和模型都是假的）。"""
from datetime import date

import pytest

from app import pricing
from app.agents import engine
from app.listing import ops
from app.models import SelectionCandidate, Task
from app.selection import haiying, pipeline
from app.selection.sources import MarketFilter, MarketProduct
from app.tasks.state import Status


# ---------- 海鹰 ----------

def test_build_body_maps_filters():
    query = MarketFilter(title_contains="枕套", title_excludes="直播", price_min=250, price_max=600,
                         monthly_sales_min=30, listed_within_days=90)
    body = haiying.build_body(query, 2, today=date(2015, 11, 15))
    assert (body["country"], body["index"], body["pageSize"], body["orderColumn"]) == (5, 2, 20, "sold")
    assert (body["title"], body["notInTitle"]) == ("枕套", "直播")
    assert (body["priceStart"], body["priceEnd"], body["soldStart"], body["soldEnd"]) == ("250", "600", "30", "")
    assert body["genTimeStart"] == "2015-08-17"
    assert (body["pid"], body["merchant"]) == ([], [])  # 海鹰批量筛选改为数组，传空字符串会 400
    assert "token" not in body  # 令牌只在浏览器页面里补上


def test_build_body_rejects_unknown_site_and_order():
    with pytest.raises(haiying.HaiyingError):
        haiying.build_body(MarketFilter(site="MY"), 1)
    with pytest.raises(haiying.HaiyingError):
        haiying.build_body(MarketFilter(order_by="price"), 1)


ROW = {"pid": "111", "shopId": "9", "title": "純棉枕套 2入", "price": 349.0, "minPrice": 299.0, "maxPrice": 399.0,
       "sold": 120, "payment": 41880.0, "historicalSold": 800, "soldIn30Growth": 15, "genTime": "2015-09-01",
       "categoryStructure": "居家生活 > 寢具 > 枕頭套", "shopLocation": "中國大陸", "shopName": "某店", "image": "tw-abc", "skuNumber": 4}


def test_to_product_maps_fields():
    product = haiying.to_product(ROW, "TW")
    assert (product.product_id, product.monthly_sales, product.total_sold, product.monthly_revenue) == ("111", 120, 800, 41880.0)
    assert product.url == "https://shopee.tw/product/9/111" and product.image.endswith("/tw-abc")


@pytest.fixture
def usage(tmp_path, monkeypatch):
    monkeypatch.setattr(haiying, "USAGE_FILE", tmp_path / "usage.json")


def test_search_logs_in_only_when_needed_and_filters_overseas(usage, monkeypatch):
    calls = []

    def runner(config):
        calls.append(config)
        if "username" not in config:
            return {"error": "need_login"}
        return {"pages": [{"total": 2, "rows": [ROW, {**ROW, "pid": "222", "shopLocation": "桃園市"}]}]}

    monkeypatch.setattr(haiying, "get_settings", lambda: type("S", (), {"haiying_username": "u", "haiying_password": "p", "haiying_daily_pages": 30})())
    products = haiying.search(MarketFilter(title_contains="枕套", overseas_shops_only=True, pages=2), runner=runner)
    assert [p.product_id for p in products] == ["111"]
    assert "username" not in calls[0] and calls[1]["username"] == "u" and len(calls[1]["bodies"]) == 2


def test_daily_page_limit(usage, monkeypatch):
    monkeypatch.setattr(haiying, "get_settings", lambda: type("S", (), {"haiying_daily_pages": 3})())
    haiying.reserve_pages(2)
    with pytest.raises(haiying.HaiyingError, match="上限"):
        haiying.reserve_pages(2)
    haiying.reserve_pages(1)


def test_query_error_is_reported(usage):
    with pytest.raises(haiying.HaiyingError, match="筛选条件"):
        haiying.search(MarketFilter(), runner=lambda config: {"error": "bad_response", "status": 500, "pages": []})


# ---------- 选品任务 ----------

class FakeSource:
    name = "fake"

    def __init__(self):
        self.queries = []

    def search(self, query):
        self.queries.append(query)
        return [
            MarketProduct("shopee", "TW", f"{query.title_contains}-1", f"{query.title_contains} 素色 2入", 349.0, monthly_sales=120,
                          shop_location="中國大陸", url="https://shopee.tw/product/1/1", listed_on="2015-09-01"),
            MarketProduct("shopee", "TW", f"{query.title_contains}-2", f"{query.title_contains} 卡通聯名款", 299.0, monthly_sales=300),
        ]


@pytest.fixture
def source(monkeypatch):
    fake = FakeSource()
    monkeypatch.setattr(pipeline, "SOURCE", fake)
    return fake


PICK = {"id": "枕套-1", "reason": "月销 120 件，跨境店在卖", "risks": "尺寸客诉", "keywords_1688": "纯棉枕套 一对",
        "est_weight_g": 220, "bundle": "2 入组"}


def run(llm, session_factory):
    for _ in range(10):
        if engine.tick(llm, session_factory) == 0:
            break


def test_selection_task_end_to_end(session, session_factory, fake_llm, source, notifications):
    task = pipeline.create_selection(session, keywords=["枕套", "吸管"], price_min=300, note="先看寝具")
    session.commit()
    llm = fake_llm([
        {"picks": [PICK, {"id": "不存在", "reason": "编的"}, PICK], "summary": "寝具小件可做"},
        {"verdict": "pass", "comments": "依据充分"},
    ])
    run(llm, session_factory)

    assert [q.title_contains for q in source.queries] == ["枕套", "吸管"]
    assert source.queries[0].price_min == 300 and source.queries[0].price_max == 700  # 覆盖了一项，其余用默认
    prompt = llm.calls[0][1]["content"]
    assert "枕套-1｜枕套 素色 2入｜349.0｜120" in prompt and "不能选的" in prompt
    assert "先看寝具" in llm.calls[0][0]["content"]

    with session_factory() as s:
        task = s.get(Task, task.id)
        assert task.status == Status.AWAITING_APPROVAL and len(task.payload["market"]) == 4
        candidate = s.query(SelectionCandidate).one()  # 编造的和重复的编号被丢掉
        assert (candidate.status, candidate.task_id, candidate.market_product_id, candidate.market_price) == ("new", task.id, "枕套-1", 349.0)
        assert candidate.market_data["est_weight_g"] == 220 and "s.1688.com" in candidate.market_data["search_url_1688"]
        artifact = task.artifacts[-1].content
        assert "选出 1 个候选" in artifact and "纯棉枕套 一对" in artifact and "寝具小件可做" in artifact


def test_rework_reuses_market_data_and_replaces_candidates(session, session_factory, fake_llm, source):
    task = pipeline.create_selection(session, keywords=["枕套"])
    session.commit()
    llm = fake_llm([
        {"picks": [PICK], "summary": "一"},
        {"verdict": "reject", "comments": "卡通款有侵权风险，另一个也要说明重量依据"},
        {"picks": [], "summary": "复核后没有合适的"},
        {"verdict": "pass", "comments": "同意"},
    ])
    run(llm, session_factory)
    assert len(source.queries) == 1  # 重做时没有再查市场数据
    assert "卡通款有侵权风险" in llm.calls[2][1]["content"]
    with session_factory() as s:
        assert s.query(SelectionCandidate).count() == 0
        assert s.get(Task, task.id).status == Status.AWAITING_APPROVAL


def test_products_already_chosen_elsewhere_are_not_offered_again(session, session_factory, fake_llm, source):
    session.add(SelectionCandidate(title="旧", market_product_id="枕套-1", task_id=999))
    task = pipeline.create_selection(session, keywords=["枕套"])
    session.commit()
    llm = fake_llm([{"picks": [], "summary": "没有"}, {"verdict": "pass", "comments": "好"}])
    run(llm, session_factory)
    assert "枕套-1｜" not in llm.calls[0][1]["content"] and "枕套-2｜" in llm.calls[0][1]["content"]


def test_source_failure_fails_the_task(session, session_factory, fake_llm, monkeypatch, notifications):
    class Broken:
        def search(self, query):
            raise haiying.HaiyingError("海鹰没有登录")

    monkeypatch.setattr(pipeline, "SOURCE", Broken())
    task = pipeline.create_selection(session, keywords=["枕套"])
    session.commit()
    run(fake_llm([]), session_factory)
    with session_factory() as s:
        task = s.get(Task, task.id)
        assert task.status == Status.FAILED and "海鹰没有登录" in task.error


# ---------- 给候选补货源 ----------

def test_attach_source_estimates_from_supplier_data(session, monkeypatch):
    detail = {
        "title": "纯棉枕套", "sourceList": [{"sourceItemId": "7000000000001"}],
        "skuMap": {"a": {"price": 14.9, "weight": 0.1}, "b": {"price": 16.9, "weight": 0.13}},
    }
    monkeypatch.setattr(ops, "collect", lambda url, offer_id: 77)
    monkeypatch.setattr(ops, "common_detail", lambda common_id: detail)
    candidate = SelectionCandidate(title="枕套", market_price=349.0, market_data={"est_weight_g": 220})
    session.add(candidate)
    session.flush()
    with pytest.raises(pipeline.SelectionError, match="还没有货源"):
        pipeline.approve_candidate(session, candidate)

    pipeline.attach_source(session, candidate, "https://detail.1688.com/offer/7000000000001.html?spm=x")
    assert candidate.status == "sourced" and candidate.source_url == "https://detail.1688.com/offer/7000000000001.html"
    assert (candidate.goods_cny, candidate.weight_g) == (16.9, 130.0)  # 按最贵最重的规格
    expected_price = pricing.quote(pricing.load_costs("shopee_tw"), 16.9, 130).price
    assert candidate.estimate["target_price"] == expected_price and candidate.estimate["competitive"] is True
    assert candidate.estimate["weight_from"] == "货源" and candidate.estimate["goods_cny_min"] == 14.9

    task = pipeline.approve_candidate(session, candidate)
    assert task.type == "listing" and candidate.status == "selected"
    with pytest.raises(pipeline.SelectionError):
        pipeline.attach_source(session, candidate, "https://detail.1688.com/offer/7000000000001.html")


def test_attach_source_rejects_mismatched_offer_and_falls_back_to_estimated_weight(session, monkeypatch):
    monkeypatch.setattr(ops, "collect", lambda url, offer_id: 77)
    monkeypatch.setattr(ops, "common_detail", lambda common_id: {"sourceList": [{"sourceItemId": "999"}], "price": 10})
    candidate = SelectionCandidate(title="吸管", market_data={"est_weight_g": 80})
    session.add(candidate)
    session.flush()
    with pytest.raises(pipeline.SelectionError, match="不一致"):
        pipeline.attach_source(session, candidate, "https://detail.1688.com/offer/7000000000001.html")
    monkeypatch.setattr(ops, "common_detail", lambda common_id: {"sourceList": [{"sourceItemId": "7000000000001"}], "price": 10})
    pipeline.attach_source(session, candidate, "https://detail.1688.com/offer/7000000000001.html")
    assert candidate.weight_g == 80 and candidate.estimate["weight_from"] == "估计"


def test_search_url_uses_gbk():
    assert pipeline.search_url_1688("枕套").endswith("keywords=%D5%ED%CC%D7")
