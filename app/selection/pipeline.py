"""选品流程。

任务类型 selection：选品分析师执行 → 选品审核员审核 → 老板过目。
    1. 市场侧找候选：按关键词和价格、销量条件查海鹰（sources.MarketDataSource），结果存在任务上，重做时不再重复查。
    2. 模型按 config/selection.toml 的标准从中筛出候选，写明理由、风险、1688 搜索词、估计重量。
    3. 候选存进 selection_candidates（状态 new），出一份选品报告交审核。
之后由老板给看中的候选补上 1688 货源链接（attach_source）：系统经妙手读出货价和重量，做利润测算
（状态 sourced）；再选中（approve_candidate）就进上架流水线。

1688 找同款没有自动化：1688 反爬严，老板定的规矩是不自动登录、不批量抓取。系统只给出搜索词和搜索链接。
"""
from __future__ import annotations

import tomllib
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import pricing
from app.agents import context, engine
from app.agents.roles import get_role
from app.config import ROOT
from app.llm.deepseek import ChatModel, LLMError, parse_json
from app.models import SelectionCandidate, Task
from app.muse import bridge
from app.selection import haiying
from app.selection.sources import HaiyingSource, MarketDataSource, MarketFilter, MarketProduct
from app.tasks import service
from app.tasks.state import Action

SELECTION_FILE = ROOT / "config" / "selection.toml"
if not SELECTION_FILE.exists():
    SELECTION_FILE = ROOT / "config" / "selection.example.toml"
SOURCE: MarketDataSource = HaiyingSource()  # 测试里会换成假的
FILTER_FIELDS = ("price_min", "price_max", "monthly_sales_min", "monthly_sales_max", "listed_within_days", "overseas_shops_only")


class SelectionError(Exception):
    pass


def load_config(site_key: str, path: Path = SELECTION_FILE) -> dict:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    if site_key not in data:
        raise SelectionError(f"{path.name} 里没有 [{site_key}] 这一节")
    return data[site_key]


def create_selection(session: Session, *, platform: str = "shopee", site: str = "TW", keywords: list[str] | None = None,
                     note: str = "", **filters) -> Task:
    """建一个选品任务。keywords 和筛选条件不填就用 config/selection.toml 的默认值。"""
    site_key = f"{platform}_{site.lower()}"
    load_config(site_key)  # 站点没配置就在这里报错
    unknown = set(filters) - set(FILTER_FIELDS) - {"pages_per_keyword"}
    if unknown:
        raise SelectionError(f"不认识的筛选条件：{sorted(unknown)}")
    payload = {"site": site, "keywords": [k.strip() for k in keywords or [] if k.strip()],
               "filters": {k: v for k, v in filters.items() if v is not None}}
    words = "、".join(payload["keywords"]) or "默认关键词"
    return service.create_task(
        session,
        title=f"选品：{platform} {site}（{words}）",
        description="从市场数据里找出适合本店做的候选商品，写明理由、风险和 1688 搜索词。" + (f"\n老板的要求：{note}" if note else ""),
        type="selection", platform=platform, payload=payload,
        assignee_role="selection_analyst", reviewer_role="selection_reviewer", requires_owner_approval=True,
    )


def build_queries(payload: dict, cfg: dict) -> list[MarketFilter]:
    merged = {k: cfg[k] for k in FILTER_FIELDS if k in cfg}
    merged.update(payload.get("filters") or {})
    pages = int(merged.pop("pages_per_keyword", cfg.get("pages_per_keyword", 1)))
    if not merged.get("listed_within_days"):
        merged["listed_within_days"] = None
    keywords = (payload.get("keywords") or cfg.get("keywords") or [""])[: int(cfg.get("max_keywords", 8))]
    return [MarketFilter(site=payload.get("site", "TW"), title_contains=k, pages=pages, **merged) for k in keywords]


def compact(product: MarketProduct, keyword: str) -> dict:
    """存在任务上、也给模型看的精简市场数据。"""
    return {
        "id": product.product_id, "title": product.title[:80], "price": product.price,
        "price_range": [product.price_min, product.price_max], "monthly_sales": product.monthly_sales,
        "monthly_revenue": product.monthly_revenue, "growth_30d": product.sales_growth_30d,
        "total_sold": product.total_sold, "listed_on": product.listed_on, "category": product.category_path,
        "shop_location": product.shop_location, "shop_name": product.shop_name, "sku_count": product.sku_count,
        "keyword": keyword, "url": product.url, "image": product.image,
    }


def fetch_market(payload: dict, cfg: dict, *, cache_key: str = "") -> list[dict]:
    seen, rows = set(), []
    for query in build_queries(payload, cfg):
        products = haiying.search(query, cache_key=cache_key) if bridge.enabled() else SOURCE.search(query)
        for product in products:
            if product.product_id and product.product_id not in seen:
                seen.add(product.product_id)
                rows.append(compact(product, query.title_contains))
    return rows


def search_url_1688(keywords: str) -> str:
    """1688 的关键词搜索链接（1688 的搜索参数用 GBK 编码）。"""
    return "https://s.1688.com/selloffer/offer_search.htm?keywords=" + quote(keywords.encode("gbk", "ignore"))


SCREEN_PROMPT = """下面是从市场数据里查到的在售商品（{site} 站，共 {count} 个）。请从中选出最适合本店做的候选，最多 {limit} 个；宁缺毋滥，没有合适的可以一个都不选。

筛选标准：
{rules}

商品列表（每行：编号｜标题｜售价｜月销件数｜近30天销量变化｜上架日期｜类目｜店铺所在地）：
{rows}
{feedback}
只输出一个 json 对象：
{{"picks": [{{"id": "商品编号", "reason": "为什么选它（引用上面的数据）", "risks": "主要风险，没有就写无",
"keywords_1688": "在 1688 搜同款用的简体中文关键词", "est_weight_g": 估计单件含包装的克数,
"bundle": "组合装或定制的建议，没有就写空字符串"}}], "summary": "整体判断：这批数据里哪些方向值得做、哪些不值得，两三句话"}}"""


def _row(item: dict) -> str:
    growth = "" if item.get("growth_30d") is None else f"{item['growth_30d']:+.0f}"
    return "｜".join(str(v) for v in (
        item["id"], item["title"], item["price"], item.get("monthly_sales"), growth,
        item.get("listed_on") or "", item.get("category") or "", item.get("shop_location") or "",
    ))


def screen(session: Session, task: Task, llm: ChatModel, market: list[dict], cfg: dict) -> dict:
    role = get_role(task.assignee_role)
    recent = [m for m in task.messages if m.kind in ("review", "comment")][-4:]
    feedback = ""
    if recent:
        feedback = "\n之前的审核意见和老板的要求（必须逐条回应）：\n" + "\n".join(f"- {m.content}" for m in recent) + "\n"
    prompt = SCREEN_PROMPT.format(
        site=task.payload.get("site", "TW"), count=len(market), limit=int(cfg.get("max_candidates", 10)),
        rules=str(cfg.get("rules", "")).strip(), rows="\n".join(_row(i) for i in market), feedback=feedback,
    )
    messages = [
        {"role": "system", "content": context.system_prompt(session, role) + "\n\n" + task.description},
        {"role": "user", "content": prompt},
    ]
    return parse_json(llm.chat(messages, json_mode=True))


def _known_product_ids(session: Session, task: Task) -> set[str]:
    """别的任务已经选过的市场商品，不再重复推荐。"""
    rows = session.scalars(
        select(SelectionCandidate.market_product_id).where(
            SelectionCandidate.market_product_id.is_not(None), SelectionCandidate.task_id.is_not(task.id)
        )
    )
    return {r for r in rows if r}


def report(market_count: int, picks: list[tuple[dict, dict]], summary: str) -> str:
    lines = [f"# 选品报告", "", f"市场数据 {market_count} 个商品，选出 {len(picks)} 个候选。", "", summary, ""]
    for index, (item, pick) in enumerate(picks, 1):
        lines += [
            f"## {index}. {item['title']}",
            f"- 市场：售价 NT${item['price']:g}，月销 {item.get('monthly_sales')} 件，上架 {item.get('listed_on') or '未知'}，"
            f"店铺所在地 {item.get('shop_location') or '未知'}，类目 {item.get('category') or '未知'}",
            f"- 链接：{item.get('url') or '无'}",
            f"- 理由：{pick['reason']}",
            f"- 风险：{pick['risks']}",
            f"- 估计重量：{pick['est_weight_g']:g} 克；1688 搜索词：{pick['keywords_1688']}",
        ]
        if pick.get("bundle"):
            lines.append(f"- 组合建议：{pick['bundle']}")
        lines.append("")
    lines.append("以上候选都还没有货源和利润测算：需要老板在 1688 找到同款后把链接填给候选，系统再测算。")
    return "\n".join(lines)


def ensure_market_fetched(session: Session, task: Task, cfg: dict) -> tuple[list[dict], list[dict]]:
    """拉取并缓存市场数据，返回 (全部市场商品, 未出现过的新商品)。"""
    market = task.payload.get("market")
    if market is None:
        market = fetch_market(task.payload, cfg, cache_key=f"{task.id}/{task.created_at.replace(tzinfo=None).isoformat()}")
        task.payload = {**task.payload, "market": market}
        session.commit()  # 查到的数据先落库：后面出错重试时不用再查一遍，海鹰每天有页数上限
    known = _known_product_ids(session, task)
    fresh = [item for item in market if item["id"] not in known]
    return market, fresh


def submit_selection(
    session: Session,
    task: Task,
    market: list[dict],
    fresh: list[dict],
    cfg: dict,
    reply: dict,
    note: str = "",
) -> tuple[list[SelectionCandidate], str]:
    """校验筛选结果、重建本任务的 new 候选、保存报告并提交审核。"""
    platform = task.platform or "shopee"
    by_id = {item["id"]: item for item in fresh}
    picks: list[tuple[dict, dict]] = []
    for raw in reply.get("picks") or []:
        item = by_id.get(str(raw.get("id") or "").strip())
        if not item or any(item is chosen for chosen, _ in picks):
            continue  # 模型编造或重复的编号，丢掉
        try:
            weight = float(raw.get("est_weight_g") or 0)
        except (TypeError, ValueError):
            weight = 0.0
        picks.append((item, {
            "reason": str(raw.get("reason") or "").strip(), "risks": str(raw.get("risks") or "").strip() or "无",
            "keywords_1688": str(raw.get("keywords_1688") or "").strip(), "est_weight_g": weight,
            "bundle": str(raw.get("bundle") or "").strip(),
        }))
    picks = picks[: int(cfg.get("max_candidates", 10))]
    summary = str(reply.get("summary") or "").strip()
    if not picks and not summary:
        raise LLMError("选品分析师既没有选出候选，也没有说明原因")

    # 重做时，这个任务上一轮选出、还没人动过的候选先清掉
    for old in session.scalars(select(SelectionCandidate).where(SelectionCandidate.task_id == task.id, SelectionCandidate.status == "new")):
        session.delete(old)
    session.flush()
    created: list[SelectionCandidate] = []
    for item, pick in picks:
        candidate = SelectionCandidate(
            platform=platform, site=task.payload.get("site", "TW"), title=item["title"], market_price=item["price"],
            market_product_id=item["id"], task_id=task.id, note=pick["reason"],
            market_data={**item, **pick, "search_url_1688": search_url_1688(pick["keywords_1688"]) if pick["keywords_1688"] else ""},
        )
        session.add(candidate)
        created.append(candidate)
    service.save_artifact(session, task, created_by=task.assignee_role, content=report(len(market), picks, summary))
    service.apply_action(session, task, Action.SUBMIT, task.assignee_role, note or f"查到 {len(market)} 个商品，选出 {len(picks)} 个候选。")
    return created, summary


@engine.executor("selection")
def execute_selection(session: Session, task: Task, llm: ChatModel):
    platform = task.platform or "shopee"
    cfg = load_config(f"{platform}_{task.payload.get('site', 'TW').lower()}")
    try:
        market, fresh = ensure_market_fetched(session, task, cfg)
    except bridge.Pending:
        return False
    if not fresh:
        raise SelectionError("按这些条件没有查到新的商品（查到的都已经是候选了）。换关键词或放宽条件再试。")

    reply = screen(session, task, llm, fresh, cfg)
    submit_selection(session, task, market, fresh, cfg, reply)


def estimate(site_key: str, goods_cny: float, weight_g: float, market_price: float | None = None, goods_type: str = "general") -> dict:
    """候选的利润测算：按配置算出目标售价，并与市场上同类商品的售价比较。"""
    costs = pricing.load_costs(site_key)
    quote_ = pricing.quote(costs, goods_cny, weight_g, goods_type)
    result = {
        "target_price": quote_.price,
        "profit_local": quote_.profit_local,
        "profit_cny": quote_.profit_cny,
        "margin": quote_.margin,
        "market_price": market_price,
        "competitive": None,
    }
    if market_price:
        at_market = pricing.evaluate(costs, goods_cny, weight_g, market_price, goods_type)
        # 按市场价卖还有利润，才算有竞争力
        result.update(competitive=at_market.profit_local > 0, profit_at_market_price=at_market.profit_local, margin_at_market_price=at_market.margin)
    return result


def add_candidate(
    session: Session,
    *,
    source_url: str,
    title: str,
    goods_cny: float,
    weight_g: float,
    platform: str = "shopee",
    site: str = "TW",
    market_price: float | None = None,
    market_data: dict | None = None,
    note: str = "",
) -> SelectionCandidate:
    """手动记录一个已经有货源的候选。"""
    candidate = SelectionCandidate(
        platform=platform, site=site, source_url=source_url, title=title, goods_cny=goods_cny, weight_g=weight_g,
        market_price=market_price, market_data=market_data or {}, note=note, status="sourced",
        estimate=estimate(f"{platform}_{site.lower()}", goods_cny, weight_g, market_price),
    )
    session.add(candidate)
    session.flush()
    return candidate


def attach_source(session: Session, candidate: SelectionCandidate, source_url: str) -> SelectionCandidate:
    """给候选补上 1688 货源链接：经妙手读出货价和重量，做利润测算。"""
    from app.listing import ops
    from app.listing.pipeline import parse_offer_id

    if candidate.status in ("selected", "rejected"):
        raise SelectionError(f"这个候选的状态是 {candidate.status}，不能再改货源")
    offer_id = parse_offer_id(source_url)
    detail = ops.common_detail(ops.collect(source_url, offer_id))
    if not any(str(s.get("sourceItemId")) == offer_id for s in detail.get("sourceList") or []):
        raise SelectionError("妙手采到的商品与链接里的货源 ID 不一致，链接可能无效")
    skus = list((detail.get("skuMap") or {}).values())
    prices = [float(s["price"]) for s in skus if s.get("price")] or ([float(detail["price"])] if detail.get("price") else [])
    if not prices:
        raise SelectionError("货源里读不到价格")
    weights = [float(s["weight"]) for s in skus if s.get("weight")] or ([float(detail["weight"])] if detail.get("weight") else [])
    weight_g, weight_from = (max(weights) * 1000, "货源") if weights else (float(candidate.market_data.get("est_weight_g") or 0), "估计")
    if weight_g <= 0:
        raise SelectionError("货源没有填重量，候选上也没有估计重量，无法测算")
    # 按最贵、最重的规格测算，偏保守
    candidate.source_url = f"https://detail.1688.com/offer/{offer_id}.html"
    candidate.goods_cny, candidate.weight_g = max(prices), weight_g
    candidate.estimate = {
        **estimate(f"{candidate.platform}_{candidate.site.lower()}", max(prices), weight_g, candidate.market_price),
        "goods_cny_min": min(prices), "goods_cny_max": max(prices), "sku_count": len(skus),
        "weight_from": weight_from, "source_title": detail.get("title") or "",
    }
    candidate.status = "sourced"
    session.flush()
    return candidate


def approve_candidate(session: Session, candidate: SelectionCandidate) -> Task:
    """老板选中一个候选：建上架任务。"""
    from app.listing.pipeline import create_listing

    if not candidate.source_url:
        raise SelectionError("这个候选还没有货源链接，先补上 1688 链接")
    task = create_listing(session, candidate.source_url, candidate.platform, candidate.site)
    candidate.status, candidate.listing_task_id = "selected", task.id
    session.flush()
    return task
