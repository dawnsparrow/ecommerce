"""海鹰数据取数。本机走 ego-browser，Muse 将查询条件交给智能体逐页处理。

为什么走浏览器：海鹰没有可用的接口（官方 API 另收费），登录时密码在页面里加密，登录令牌两小时过期、
由页面自己续期。让页面保持登录状态、在页面里发查询，就不用碰这些。

约束（老板定的）：
- 使用强度像人一样。每查一页算一次，每天有上限（HAIYING_DAILY_PAGES），两页之间隔几秒；不做批量抓取。
- 登录令牌只在浏览器页面里使用，不传回本程序，不进日志。
- 本机仅在页面没登录时使用配置的账号密码。Muse 不接收账号密码。

查询请求：POST https://www.haiyingshuju.com/shopee/product/productList
- 请求头要带 token（和 cookie 里的 token 相同）以及 Accept: application/json，否则返回 HTML。
- 台湾站 country=5。筛选：title、notInTitle、priceStart/End、soldStart/End（月销件数）、genTimeStart（上架时间）。
- 排序 orderColumn：sold（月销件数）、historical_sold（总销件数）；写成别的字段名会返回 500。
- 返回里 sold 是月销件数，payment 是月销金额，historicalSold 是总销件数；
  跨境店的 shopLocation 是“中國大陸”。默认榜单全是一元占位商品，必须带筛选条件。
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from datetime import date, timedelta
from pathlib import Path

from app.config import DATA_DIR, get_settings
from app.muse import bridge
from app.selection.sources import MarketFilter, MarketProduct

log = logging.getLogger(__name__)

COUNTRY_CODES = {"TW": 5}
ORDER_COLUMNS = {"monthly_sales": "sold", "total_sold": "historical_sold"}
PAGE_SIZE = 20  # 页面默认的每页条数
USAGE_FILE = DATA_DIR / "haiying_usage.json"
MARK_START, MARK_END = "<<<HAIYING>>>", "<<<END>>>"
OVERSEAS_LOCATIONS = ("中國大陸", "中国大陆")


class HaiyingError(Exception):
    pass


def build_body(query: MarketFilter, page: int, today: date | None = None) -> dict:
    """一页查询的请求体（不含 token，token 由页面里的脚本补上）。"""
    if query.site not in COUNTRY_CODES:
        raise HaiyingError(f"海鹰取数还不支持站点 {query.site}")
    if query.order_by not in ORDER_COLUMNS:
        raise HaiyingError(f"order_by 只能是 {list(ORDER_COLUMNS)}")
    listed_from = ""
    if query.listed_within_days:
        listed_from = ((today or date.today()) - timedelta(days=query.listed_within_days)).isoformat()

    def num(value) -> str:
        return "" if value is None else str(value)

    body = {name: "" for name in (
        "pidOrTitle", "ratingStart", "ratingEnd", "genTimeEnd", "likedCountStart", "likedCountEnd",
        "ratingCountStart", "ratingCountEnd", "historicalSoldStart", "historicalSoldEnd", "paymentStart", "paymentEnd",
        "isShopeeVerified", "shopProductsCountStart", "shopProductsCountEnd", "viewCountStart", "viewCountEnd",
        "monthlySalesStart", "monthlySalesEnd", "shopId", "shopInfoShopLocation", "estimatedDayStart", "estimatedDayEnd",
        "skuNumberStart", "skuNumberEnd", "likedCountNew7DaysStart", "likedCountNew7DaysEnd", "likedCountNew30DaysStart",
        "likedCountNew30DaysEnd", "soldIn7GrowthStart", "soldIn7GrowthEnd", "soldIn30GrowthStart", "soldIn30GrowthEnd",
        "approvedDateEnd", "approvedDateStart", "isAd",
    )}
    body.update(
        index=page, pageSize=PAGE_SIZE, orderColumn=ORDER_COLUMNS[query.order_by], sort="DESC",
        title=query.title_contains, titleStatus=1, pid=[], pidStatus=1, merchant=[], merchantStatus=1,
        notInTitle=query.title_excludes, notInTitleStatus="1",
        priceStart=num(query.price_min), priceEnd=num(query.price_max),
        soldStart=num(query.monthly_sales_min), soldEnd=num(query.monthly_sales_max),
        genTimeStart=listed_from, cids=list(query.category_ids), globalCids=[], shippingIconType=[],
        country=COUNTRY_CODES[query.site], type=1,
    )
    return body


def to_product(row: dict, site: str) -> MarketProduct:
    def number(key):
        value = row.get(key)
        return None if value in (None, "") else float(value)

    def integer(key):
        value = number(key)
        return None if value is None else int(value)

    pid, shop_id = str(row.get("pid") or ""), str(row.get("shopId") or "")
    image = str(row.get("image") or "")
    return MarketProduct(
        platform="shopee", site=site, product_id=pid, title=str(row.get("title") or ""),
        price=number("price") or 0.0, price_min=number("minPrice"), price_max=number("maxPrice"),
        total_sold=integer("historicalSold"), monthly_sales=integer("sold"), monthly_revenue=number("payment"),
        sales_growth_7d=number("soldIn7Growth"), sales_growth_30d=number("soldIn30Growth"),
        liked_count=integer("likedCount"), rating_count=integer("ratingCount"),
        listed_on=row.get("genTime") or None, category_path=str(row.get("categoryStructure") or ""),
        sku_count=integer("skuNumber"), shop_id=shop_id, shop_name=str(row.get("shopName") or ""),
        shop_location=str(row.get("shopLocation") or ""),
        image=f"https://down-tw.img.susercontent.com/file/{image}" if image else "",
        url=f"https://shopee.tw/product/{shop_id}/{pid}" if pid and shop_id else "",
        raw=row,
    )


# ---------- 用量限制 ----------

def _usage() -> dict:
    try:
        data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return data if data.get("date") == date.today().isoformat() else {"date": date.today().isoformat(), "pages": 0}


def reserve_pages(pages: int) -> None:
    """登记今天要查的页数；超过每天的上限就拒绝。"""
    limit = get_settings().haiying_daily_pages
    usage = _usage()
    if usage["pages"] + pages > limit:
        raise HaiyingError(
            f"海鹰今天已经查了 {usage['pages']} 页，再查 {pages} 页会超过每天 {limit} 页的上限（HAIYING_DAILY_PAGES）。明天再查，或减少页数。"
        )
    usage["pages"] += pages
    USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
    USAGE_FILE.write_text(json.dumps(usage), encoding="utf-8")


# ---------- 浏览器脚本 ----------

SCRIPT = r"""
const cfg = __CFG__;
const out = (value) => console.log("__START__" + JSON.stringify(value) + "__END__");
const task = await taskSpace("haiying query " + Date.now());
const page = task.page("p1");
try {
  const loggedIn = async () => (await page.url()).includes("/haiyingshopee/");
  const settle = async (ms) => { for (let waited = 0; waited < ms && !(await loggedIn()); waited += 1000) await page.waitForTimeout(1000); };
  await page.goto("https://www.haiyingshuju.com/", { timeout: 40000 });
  await settle(10000);  // 已登录时首页会自己跳到 Shopee 数据页
  if (!(await loggedIn())) {
    if (!cfg.username) { out({ error: "need_login" }); }
    else {
      await page.fill('input[placeholder="手机号 / 企业子账号用户名"]', cfg.username);
      await page.fill('input[placeholder="密码"]', cfg.password);
      await page.click("loc=role:button[name='登录']", { label: "log in to Haiying" });
      await settle(12000);
      if (!(await loggedIn())) out({ error: "login_failed" });
    }
  }
  if (await loggedIn()) {
    const result = await page.evaluate(async ({ bodies, gap }) => {
      const cookie = document.cookie.split(";").map((c) => c.trim()).find((c) => c.startsWith("token="));
      if (!cookie) return { error: "no_token" };
      const token = decodeURIComponent(cookie.slice(6));
      const pages = [];
      for (let i = 0; i < bodies.length; i++) {
        if (i) await new Promise((r) => setTimeout(r, gap));
        const resp = await fetch("/shopee/product/productList", {
          method: "POST", credentials: "include",
          headers: { Accept: "application/json, text/plain, */*", "Content-Type": "application/json;charset=utf-8", token },
          body: JSON.stringify({ ...bodies[i], token }),
        });
        const text = await resp.text();
        let data;
        try { data = JSON.parse(text); } catch (e) { return { error: "bad_response", status: resp.status, pages }; }
        if (data.code !== 1) return { error: "query_failed", code: data.code, msg: data.msg, pages };
        pages.push({ total: data.total, rows: data.data || [] });
        if ((data.data || []).length < bodies[i].pageSize) break;  // 没有下一页了
      }
      return { pages };
    }, { bodies: cfg.bodies, gap: cfg.gap });
    out(result);
  }
} finally {
  await task.finish({ keep: [] });
}
""".replace("__START__", MARK_START).replace("__END__", MARK_END)

ERRORS = {
    "need_login": "海鹰没有登录",
    "login_failed": "海鹰登录失败：检查 .env 里的 HAIYING_USERNAME / HAIYING_PASSWORD，或在浏览器里手动登录一次",
    "no_token": "海鹰页面里没有登录令牌，请在浏览器里重新登录一次",
    "bad_response": "海鹰返回的不是数据（多半是筛选条件的写法不被接受）",
    "query_failed": "海鹰查询失败",
}


def run_script(config: dict, timeout: float = 240) -> dict:
    """把查询脚本交给 ego-browser 执行，返回脚本输出的结果。脚本经标准输入传入，不落盘。"""
    if bridge.enabled():
        raise HaiyingError("Muse 模式请通过选品任务领取海鹰查询")
    exe = shutil.which("ego-browser")
    if not exe:
        raise HaiyingError("找不到 ego-browser 命令，海鹰取数要靠它驱动浏览器")
    script = SCRIPT.replace("__CFG__", json.dumps(config, ensure_ascii=False))
    try:
        proc = subprocess.run([exe, "nodejs"], input=script.encode("utf-8"), capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise HaiyingError(f"浏览器取数超过 {timeout:.0f} 秒没有完成") from exc
    # ego-browser 把脚本的输出写到哪个流不固定，两个都看
    stdout = proc.stdout.decode("utf-8", "replace") + " " + proc.stderr.decode("utf-8", "replace")
    start, end = stdout.rfind(MARK_START), stdout.rfind(MARK_END)
    if start < 0 or end < start:
        tail = stdout.strip()[-300:]
        raise HaiyingError(f"浏览器取数没有返回结果（退出码 {proc.returncode}）：{tail}")
    return json.loads(stdout[start + len(MARK_START):end])


def search(query: MarketFilter, *, runner=run_script, cache_key: str = "") -> list[MarketProduct]:
    pages = max(1, min(int(query.pages), 5))
    bodies = [build_body(query, page) for page in range(1, pages + 1)]
    if bridge.enabled() and runner is run_script:
        result = {"pages": []}
        for body in bodies:
            params = {"bodies": [body]}
            try:
                if cache_key:
                    key = json.dumps([cache_key, body], sort_keys=True, ensure_ascii=False)
                    reply = bridge.search_page(key, body)
                else:
                    reply = bridge.request("haiying.search", params)
            except TimeoutError as exc:
                raise HaiyingError(str(exc)) from exc
            if reply["state"] != "ok":
                raise HaiyingError(reply.get("message") or f"Muse 海鹰查询未完成：{reply['state']}")
            page = reply["data"]["pages"][0]
            result["pages"].append(page)
            if len(page["rows"]) < PAGE_SIZE:
                break
    else:
        reserve_pages(pages)
        config = {"bodies": bodies, "gap": 3000}
        result = runner(config)
        if result.get("error") == "need_login":
            settings = get_settings()
            if not settings.haiying_username or not settings.haiying_password:
                raise HaiyingError("海鹰没有登录，.env 里也没有 HAIYING_USERNAME / HAIYING_PASSWORD")
            result = runner({**config, "username": settings.haiying_username, "password": settings.haiying_password})
    if result.get("error") and not result.get("pages"):
        detail = f"（{result.get('msg') or result.get('status') or ''}）" if result.get("msg") or result.get("status") else ""
        raise HaiyingError(ERRORS.get(result["error"], result["error"]) + detail)
    rows = [row for page in result.get("pages") or [] for row in page["rows"]]
    products = [to_product(row, query.site) for row in rows]
    if query.overseas_shops_only:
        products = [p for p in products if p.shop_location in OVERSEAS_LOCATIONS]
    log.info("海鹰查询：%s 页，%s 条", len(result.get("pages") or []), len(products))
    return products
