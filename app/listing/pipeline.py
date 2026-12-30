"""上架流水线的编排。

一个商品 = 一个父任务（listing，上架专员执行、上架审核员审核、老板批准后发布），带两个子任务：
    listing.copy    文案专员 → 上架审核员
    listing.images  美工 → 图片质检员
父任务先入库货源并派出子任务，等子任务都完成后再定类目属性、定价、组装草稿写入妙手。
老板批准父任务后才会发布。老板对文案或图片不满意时，退回对应的子任务重做，再打回父任务重新组装。
"""
from __future__ import annotations

import re
import time
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import pricing
from app.agents import context, engine
from app.agents.roles import get_role
from app.channels.base import require_supported
from app.channels.miaoshou.client import MiaoshouError
from app.errors import NotImplementedYet
from app.channels.miaoshou.shops import sync_shops
from app.listing import assemble, catalog, copywriting, images, ops
from app.llm.deepseek import ChatModel, LLMError, parse_json
from app.models import Product, Shop, Task
from app.storage import oss
from app.tasks import service
from app.tasks.state import Action, Status

GLOBAL_PLATFORM = {"shopee": "shopeeGlobal"}
PUBLISH_CONFIRM_SECONDS = 180
# 全球商品发到店铺后，等妙手发布记录里我们的任务到终态（success / fail / cancel）的最长时间
SHOP_PUBLISH_CONFIRM_SECONDS = 180
ACTIVE_PUBLISH_STATUSES = ("success", "processing")
FINAL_PUBLISH_STATUSES = ("success", "fail", "cancel")
DUPLICATE_PUBLISH_HINTS = ("已发布到同个站点", "请勿重复发布")
UNCONTROLLED_PRICE_HINT = (
    "店铺商品已由妙手自动发布任务创建/处理中，售价可能不受 isUseShopeeGlobalSetting=1 控制，"
    "请核查妙手自动发布开关与卖家中心售价"
)
_OFFER = re.compile(r"(?:offer/|offerId=)(\d{6,})")


class ListingError(Exception):
    pass


def parse_offer_id(url: str) -> str:
    match = _OFFER.search(url or "")
    if not match or "1688.com" not in url:
        raise ListingError("目前只支持 1688 商品链接，形如 https://detail.1688.com/offer/123456789.html")
    return match.group(1)


def site_key(product: Product) -> str:
    return f"{product.platform}_{product.site.lower()}"


def create_listing(session: Session, source_url: str, platform: str = "shopee", site: str = "TW", goods_type: str = "general") -> Task:
    try:
        require_supported(platform, site)
    except (NotImplementedYet, ValueError) as exc:
        raise ListingError(str(exc)) from None
    if goods_type not in pricing.GOODS_TYPES:
        raise ListingError(f"goods_type 只能是 {list(pricing.GOODS_TYPES)}")
    offer_id = parse_offer_id(source_url)
    existing = session.scalar(
        select(Product).where(Product.source_item_id == offer_id, Product.platform == platform, Product.site == site)
    )
    if existing:
        raise ListingError(f"这个货源已经在 {platform} {site} 建过上架任务（商品 #{existing.id}）")
    product = Product(
        platform=platform, site=site, source_item_id=offer_id,
        source_url=f"https://detail.1688.com/offer/{offer_id}.html", goods_type=goods_type,
    )
    session.add(product)
    session.flush()
    return service.create_task(
        session,
        title=f"上架：1688 货源 {offer_id} → {platform} {site}",
        description="把这个货源做成可发布的商品草稿：入库货源、文案、图片、类目属性、定价，写入妙手采集箱。老板批准后发布。",
        type="listing",
        platform=platform,
        payload={"product_id": product.id},
        assignee_role="listing_specialist",
        reviewer_role="listing_reviewer",
        requires_owner_approval=True,
    )


def ingest(session: Session, product: Product) -> None:
    """采集货源进妙手、认领成平台草稿，并保存货源资料和草稿的初始快照。"""
    common_id = ops.collect(product.source_url, product.source_item_id)
    detail = ops.common_detail(common_id)
    if not any(str(s.get("sourceItemId")) == product.source_item_id for s in detail.get("sourceList") or []):
        raise ListingError("妙手采到的商品与链接里的货源 ID 不一致，链接可能无效")
    draft_id = ops.claim_to_shopee(product.source_item_id, common_id)
    snapshot = None
    for _ in range(6):  # 认领后草稿要几秒才能读到
        try:
            snapshot = ops.site_data(draft_id, product.site)["siteDetailSimpleData"]
            break
        except MiaoshouError:
            time.sleep(3)
    if not snapshot:
        raise ListingError("认领成功，但读不到平台草稿")
    global_snapshot = ops.site_data(draft_id, ops.GLOBAL_SITE)["siteDetailSimpleData"]
    product.common_detail_id, product.platform_detail_id = common_id, draft_id
    product.source_title = detail.get("title") or ""
    product.source_data = {**detail, "site_draft": snapshot, "site_draft_global": global_snapshot}
    session.flush()


def shop_ids(session: Session, product: Product) -> tuple[int, int]:
    """返回 (本站点店铺 ID, 全球店 ID)。"""
    def find(platform, site=None):
        query = select(Shop).where(Shop.platform == platform)
        return session.scalar(query.where(Shop.site == site) if site else query)

    shop = find(product.platform, product.site)
    if shop is None:
        sync_shops(session)
        shop = find(product.platform, product.site)
    if shop is None:
        raise ListingError(f"妙手里没有已授权的 {product.platform} {product.site} 店铺")
    global_shop = find(GLOBAL_PLATFORM[product.platform])
    return shop.miaoshou_shop_id, (shop.parent_miaoshou_shop_id or (global_shop.miaoshou_shop_id if global_shop else 0))


def _children(session: Session, task: Task) -> dict[str, Task]:
    return {c.type: c for c in session.scalars(select(Task).where(Task.parent_id == task.id))}


def _spawn_children(session: Session, task: Task, product: Product) -> None:
    common = dict(platform=task.platform, parent_id=task.id, assigner="listing_specialist")
    service.create_task(
        session, title=f"文案：{product.source_title[:40]}", type="listing.copy",
        description="为这个商品写台湾站的标题、描述，并把规格名称本地化。",
        payload={"product_id": product.id, **copywriting.source_brief(product)},
        assignee_role="copywriter", reviewer_role="listing_reviewer", **common,
    )
    service.create_task(
        session, title=f"图片：{product.source_title[:40]}", type="listing.images",
        description="筛掉非商品图，去水印，把图上的简体卖点改成台湾说法，输出规定尺寸的成品图。",
        payload={"product_id": product.id}, assignee_role="designer", reviewer_role="image_qc",
        max_rounds=4, **common,
    )


def _upload_images(product: Product, max_images: int) -> tuple[list[str], dict[str, str], dict]:
    """把通过质检的图传到 OSS，返回 (主图链接, 颜色名→链接, 统计)。"""
    def url_for(image) -> str:
        key = f"products/{product.id}/{image.id}_{image.out_path.replace(chr(92), '/').rsplit('/', 1)[-1]}"
        if image.oss_key != key:
            oss.put_file(key, image.out_path)
            image.oss_key = key
        return oss.signed_url(key)

    mains, colors = assemble.listing_images(product, max_images)
    if not mains:
        raise ListingError("没有通过质检的主图")
    main_urls = [url_for(i) for i in mains]
    color_urls = {name: main_urls[0] if image is mains[0] else url_for(image) for name, image in colors.items()}
    stats = {
        "qc": "全部通过图片质检（无水印、无简体字、文字逐字核对、商品与原图一致、800×800）",
        "main": len(main_urls),
        "color": sum(1 for i in product.images if i.role == "color" and i.status == "passed" and i.out_path),
        "dropped": sum(1 for i in product.images if i.status == "dropped"),
        "draft_image_ids": {"main": [image.id for image in mains], "color": {name: image.id for name, image in colors.items()}},
    }
    return main_urls, color_urls, stats


def _rejection_hints(task: Task) -> str:
    """打回意见里，老板的话排在最后（离提问最近），并且不会被审核人的长篇意见挤掉。"""
    rejections = [m for m in task.messages if m.kind == "review" and "打回" in m.content]
    reviewer = "\n".join(m.content for m in rejections if m.author != "owner")[-800:]
    owner = "\n".join(f"老板：{m.content}" for m in rejections if m.author == "owner")[-800:]
    return (reviewer + "\n" + owner).strip()


def _save_new_draft(product: Product, site: str, md5: str, data: dict) -> None:
    if site_key(product) == "shopee_tw":
        data.update(isPreOrder=0, daysToShip=1, preOrderType="spu")
        for sku in data["skuMap"].values():
            sku["daysToShip"] = None  # 妙手按整件商品出货时，规格不单设天数
    ops.save_site_data(product.platform_detail_id, site, md5, data)


def ensure_ingested_and_spawned(session: Session, task: Task, product: Product) -> dict[str, Task]:
    """确保货源已入库妙手并已派生文案、图片两个子任务。"""
    if not product.platform_detail_id:
        ingest(session, product)
        service.add_message(session, task, "listing_specialist", f"货源已入库：{product.source_title}（妙手草稿 {product.platform_detail_id}）", "system")
        session.flush()
    children = _children(session, task)
    if not children:
        _spawn_children(session, task, product)
        service.add_message(session, task, "listing_specialist", "已派出文案和图片两个子任务，等它们完成后组装草稿。", "system")
        session.flush()
        children = _children(session, task)
    return children


def assemble_and_submit(
    session: Session,
    task: Task,
    product: Product,
    resolved: dict,
    copy_data: dict,
    shop_id: int,
    note: str = "",
) -> dict:
    """组装台湾站和全球站草稿、上传图片、写入妙手并提交审核。"""
    site_cfg = pricing.load_site(site_key(product))
    costs = pricing.load_costs(site_key(product))

    snapshot = product.source_data["site_draft"]
    sku_map = assemble.pricing_skus(snapshot)  # 单规格商品 skuMap 为空，按整件商品定价
    quotes = assemble.price_skus(sku_map, costs, product.goods_type)
    main_urls, color_urls, image_stats = _upload_images(product, int(site_cfg.get("max_images", 9)))
    current = ops.site_data(product.platform_detail_id, product.site)
    data = assemble.build_site_data(
        snapshot, current["logisticOptions"], copy_data=copy_data, catalog=resolved,
        main_image_urls=main_urls, color_image_urls=color_urls, quotes=quotes,
        logistics_channel_ids=list(site_cfg.get("logistics_channel_ids") or []),
    )
    _save_new_draft(product, product.site, current["ossMd5"], data)

    # 跨境店要先发布成全球商品再发布到店铺，所以全球站点（SHOPEEGLOBAL）的数据也要填好。
    # 店铺里的售价不取草稿里站点的价格，而是发到店铺时从全球价（人民币）生成，所以全球价要反推。
    # 由谁生成有两条路（说明见 config/business.toml 开头）：
    if pricing.use_miaoshou_setting(site_key(product)):
        # 妙手的公式定价：折前价 = 全球价 × 倍数；买家支付 折前价 × 折扣 = 目标售价
        formula = pricing.load_miaoshou_formula(site_key(product))
        global_quotes = {k: SimpleNamespace(price=formula.global_price_for(q.price)) for k, q in quotes.items()}
    else:
        # Shopee 卖家中心的换算公式
        platform = pricing.load_platform_price(site_key(product))
        global_quotes = {
            k: SimpleNamespace(price=pricing.global_price_for(
                costs, platform, q.price, float(sku_map[k].get("weight") or 0) * 1000, product.goods_type))
            for k, q in quotes.items()
        }
    global_current = ops.site_data(product.platform_detail_id, ops.GLOBAL_SITE)
    global_data = assemble.build_site_data(
        product.source_data["site_draft_global"], global_current["logisticOptions"], copy_data=copy_data, catalog=resolved,
        main_image_urls=main_urls, color_image_urls=color_urls, quotes=global_quotes, logistics_channel_ids=[],
    )
    _save_new_draft(product, ops.GLOBAL_SITE, global_current["ossMd5"], global_data)

    shipping_lines = []
    if site_key(product) == "shopee_tw":
        for site, label in ((product.site, "台湾草稿"), (ops.GLOBAL_SITE, "全球草稿")):
            saved = ops.site_data(product.platform_detail_id, site)["siteDetailSimpleData"]
            shipping_lines.extend(assemble.shipping_summary(label, saved))

    product.status = "drafted"
    product.listing = {
        "title": copy_data["title"], "cid": resolved["cid"], "category_path": resolved["category_path"],
        "attributes": resolved["attribute_notes"], "shop_id": shop_id,
        "price_min": min(q.price for q in quotes.values()), "price_max": max(q.price for q in quotes.values()),
        "profit_min": min(q.profit_local for q in quotes.values()), "images": image_stats,
        "global_price_min": min(q.price for q in global_quotes.values()), "global_price_max": max(q.price for q in global_quotes.values()),
    }
    text = assemble.summary(product.source_title, copy_data, resolved, sku_map, quotes, image_stats, site_cfg.get("currency", ""))
    if shipping_lines:
        text = "\n".join(["【出货设置（妙手保存后回读）】", *shipping_lines, "", text])
    service.save_artifact(session, task, created_by="listing_specialist", content=text, data=product.listing)
    service.apply_action(session, task, Action.SUBMIT, "listing_specialist", note or "草稿已写入妙手采集箱（未发布）。")
    return product.listing


@engine.executor("listing")
def execute_listing(session: Session, task: Task, llm: ChatModel):
    product = session.get(Product, task.payload.get("product_id"))
    if product is None:
        raise ListingError(f"任务 #{task.id} 没有关联商品")
    had_children = bool(_children(session, task))
    children = ensure_ingested_and_spawned(session, task, product)
    if not had_children:
        return True
    if any(c.status != Status.DONE.value for c in children.values()):
        return False  # 等子任务

    copy_data = service.latest_artifact(session, children["listing.copy"]).data
    shop_id, global_shop_id = shop_ids(session, product)
    resolved = catalog.resolve(llm, product.site, global_shop_id, copywriting.source_brief(product), _rejection_hints(task))
    assemble_and_submit(session, task, product, resolved, copy_data, shop_id)


REVIEW_SCOPE = """现在轮到你审核上架专员组装的草稿。只输出一个 json 对象：{"verdict": "pass 或 reject", "comments": "审核意见"}

你这次的审核范围只有上架专员自己负责的部分：
1. 类目是否贴切（不应落在“其他”，除非确实没有更具体的类目）。
2. 属性的值是否与货源资料相符。属性只能从平台给出的选项里选；颜色、尺寸体现在规格里，不是属性，不要要求填写平台没有的属性。
3. 每个规格的定价：售价是否覆盖成本和费用、利润是否为正。
4. 规格是否齐全、名称是否与文案一致。

不在这次范围内的：标题、描述、规格名称（已由文案审核通过），图片（已由图片质检通过，质检结论见“图片”一行）。
不要因为范围外的内容打回。如果你认为范围外的内容有需要老板留意的地方，verdict 仍按范围内的结果给，并在 comments 里用“建议老板关注：”开头写明。
系统无法提供截图，一切以交付物里的文字为准，不要索要截图或附件。"""


@engine.reviewer("listing")
def review_listing(session: Session, task: Task, llm: ChatModel) -> None:
    role = get_role(task.reviewer_role)
    messages = [
        {"role": "system", "content": context.system_prompt(session, role)},
        {"role": "user", "content": context.dossier(session, task) + "\n\n## 你现在要做的\n" + REVIEW_SCOPE},
    ]
    reply = parse_json(llm.chat(messages, json_mode=True))
    verdict, comments = str(reply.get("verdict") or "").strip().lower(), str(reply.get("comments") or "").strip()
    if verdict not in ("pass", "reject") or (verdict == "reject" and not comments):
        raise LLMError(f"审核人的结论无法识别或打回时没写原因：{reply}")
    service.apply_action(session, task, Action.REVIEW_PASS if verdict == "pass" else Action.REVIEW_REJECT, role.key, comments)


engine.executor("listing.copy")(copywriting.execute_copy)
engine.executor("listing.images")(images.execute_images)
engine.reviewer("listing.images")(images.review_images)


def _resign(value):
    """把草稿里我们 OSS 的图片链接换成新签名的（旧链接 7 天过期）。"""
    if isinstance(value, str):
        key = oss.key_from_url(value)
        return oss.signed_url(key) if key else value
    if isinstance(value, list):
        return [_resign(v) for v in value]
    return value


def _refresh_image_links(product: Product, site: str) -> None:
    current = ops.site_data(product.platform_detail_id, site)
    data = current["siteDetailSimpleData"]
    data["imgUrls"] = _resign(data.get("imgUrls") or [])
    for color in (data.get("colorMap") or {}).values():
        color["imgUrl"], color["imgUrls"] = _resign(color.get("imgUrl")), _resign(color.get("imgUrls"))
    ops.save_site_data(product.platform_detail_id, site, current["ossMd5"], data)


def _wait_for(check, seconds: int):
    deadline = time.time() + seconds
    while True:
        found = check()
        if found or time.time() >= deadline:
            return found
        time.sleep(15)


@engine.after_done("listing")
def publish_listing(session: Session, task: Task) -> None:
    """老板批准后发布。跨境店分两步：草稿 → 全球商品 → 具体店铺。"""
    product = session.get(Product, task.payload.get("product_id"))
    title = product.listing.get("title") or task.title
    shop_id, global_shop_id = shop_ids(session, product)
    if not global_shop_id:
        raise ListingError("找不到全球店，无法发布")
    for site in (product.site, ops.GLOBAL_SITE):
        _refresh_image_links(product, site)

    # 第一步：发布成全球商品（买家此时还看不到）
    item = ops.find_global_item(global_shop_id, title)
    if item is None:
        before_ids = {
            str(r.get("moveCollectTaskDetailId"))
            for r in ops.publish_records(product.source_item_id)
            if r.get("moveCollectTaskDetailId") is not None
        }
        ops.publish(product.platform_detail_id, global_shop_id)

        def check_global():
            found = ops.find_global_item(global_shop_id, title)
            if found is not None:
                return ("ok", found)
            failed_rows = _new_global_publish_failures(product, global_shop_id, before_ids)
            if failed_rows:
                return ("fail", failed_rows)
            return None

        outcome = _wait_for(check_global, PUBLISH_CONFIRM_SECONDS)
        if outcome and outcome[0] == "ok":
            item = outcome[1]
        elif outcome and outcome[0] == "fail":
            failed_rows = outcome[1]
            detail = "；".join(
                f"妙手任务 {r.get('moveCollectTaskDetailId')} {r.get('status')}：{r.get('reason') or '无原因'}"
                for r in failed_rows
            )
            product.status = "publish_failed"
            product.listing = {**product.listing, "global_publish_failures": [_task_brief(r) for r in failed_rows]}
            session.commit()
            raise ListingError(f"发布成全球商品失败：{detail}。")
    if item is None:
        product.status = "publish_unconfirmed"
        service.add_message(
            session, task, "system",
            f"已提交发布成全球商品，但 {PUBLISH_CONFIRM_SECONDS // 60} 分钟后全球店里仍查不到，"
            "且发布记录里尚未返回明确失败原因，很可能失败了。请到妙手发布记录核查。", "system",
        )
        service.notify(task, f"[发布未确认] 任务 #{task.id}：{title}\n全球商品没有创建成功，请到妙手的发布记录查看原因。")
        return

    # 第二步：把全球商品发布到店铺
    # 店铺售价在这一步生成；由谁来算取决于这个开关，说明见 config/business.toml 开头
    global_item_id = str(item["platformItemId"])
    product.listing = {**product.listing, "global_item_id": global_item_id}

    # 预检：妙手可能已经自己把这个全球商品发到了店铺
    conflicts = [
        r for r in _shop_publish_rows(product, global_item_id, shop_id, global_shop_id)
        if r.get("status") in ACTIVE_PUBLISH_STATUSES
    ]
    if conflicts:
        found = "；".join(
            f"妙手任务 {r.get('moveCollectTaskDetailId')}（{r.get('status')}，店铺商品 {r.get('platformItemId') or '无'}）" for r in conflicts
        )
        product.status = "publish_blocked"
        product.listing = {**product.listing, "conflicting_shop_tasks": [_task_brief(r) for r in conflicts]}
        session.commit()
        raise ListingError(
            f"未提交发到店铺 {shop_id}：发现不是本系统发起的同店铺发布任务：{found}。{UNCONTROLLED_PRICE_HINT}。"
        )

    use_miaoshou = pricing.use_miaoshou_setting(site_key(product))
    task_ids = ops.publish_global_to_shop(global_item_id, shop_id, use_miaoshou)
    product.listing = {**product.listing, "shop_publish_task_ids": task_ids}
    if not task_ids:
        product.status = "publish_failed"
        session.commit()
        raise ListingError(f"发到店铺 {shop_id} 时妙手没有返回发布任务 ID，无法确认结果，请到妙手发布记录核查。")

    # 查回执：等我们的任务在妙手发布记录里到终态
    receipts = _wait_for(lambda: _final_receipts(product, task_ids), SHOP_PUBLISH_CONFIRM_SECONDS)
    if not receipts:
        product.status = "publish_unconfirmed"
        service.add_message(
            session, task, "system",
            f"全球商品已创建（{global_item_id}），已提交发到店铺 {shop_id}（妙手任务 {task_ids}），"
            f"但 {SHOP_PUBLISH_CONFIRM_SECONDS // 60} 分钟内发布记录里没有等到成功或失败的结果。请到妙手发布记录和卖家中心核对商品与售价。", "system",
        )
        service.notify(task, f"[发布未确认] 任务 #{task.id}：{title}\n已提交发到店铺（妙手任务 {task_ids}），但没等到回执，请到妙手发布记录确认。")
        return
    failed = [r for r in receipts if r.get("status") != "success"]
    if failed:
        duplicate = any(hint in str(r.get("reason") or "") for r in failed for hint in DUPLICATE_PUBLISH_HINTS)
        detail = "；".join(f"妙手任务 {r.get('moveCollectTaskDetailId')} {r.get('status')}：{r.get('reason') or '无原因'}" for r in failed)
        product.status = "publish_failed"
        product.listing = {**product.listing, "shop_publish_failures": [_task_brief(r) for r in failed]}
        session.commit()
        hint = f"疑似被妙手自动发布任务抢跑：{UNCONTROLLED_PRICE_HINT}。" if duplicate else "请到妙手发布记录查看原因后处理。"
        raise ListingError(f"发到店铺 {shop_id} 失败（全球商品 {global_item_id}）：{detail}。{hint}")

    shop_item_ids = [r.get("platformItemId") for r in receipts]
    product.status = "publish_submitted"
    product.listing = {**product.listing, "shop_item_ids": shop_item_ids}
    service.add_message(
        session, task, "system",
        f"全球商品已创建（{global_item_id}，全球价 {item.get('salePrice')} 元），已发布到店铺 {shop_id}："
        f"妙手任务 {task_ids} 回执成功，店铺商品 {shop_item_ids}。最终售价本系统读不到，请到卖家中心确认。", "system",
    )
    service.notify(task, f"[已上架] 任务 #{task.id}：{title}\n妙手回执确认已发布到店铺（商品 {shop_item_ids}）。请到卖家中心确认售价。")


def _task_brief(row: dict) -> dict:
    return {k: row.get(k) for k in ("moveCollectTaskDetailId", "status", "reason", "platformItemId", "gmtCreate")}


def _new_global_publish_failures(product: Product, global_shop_id: int, before_ids: set[str]) -> list[dict]:
    """本次发布成全球商品之后新出现的 fail/cancel 记录。"""
    rows = ops.publish_records(product.source_item_id)
    out = []
    for r in rows:
        task_id = str(r.get("moveCollectTaskDetailId") or "")
        if not task_id or task_id in before_ids:
            continue
        if str(r.get("shopId") or "") != str(global_shop_id):
            continue
        detail_id = r.get("collectBoxDetailId")
        if detail_id and str(detail_id) != str(product.platform_detail_id or ""):
            continue
        if r.get("status") in ("fail", "cancel"):
            out.append(r)
    return out


def _shop_publish_rows(product: Product, global_item_id: str, shop_id: int, global_shop_id: int) -> list[dict]:
    """这个全球商品创建之后，发往目标店铺的发布记录。

    按货源 ID 查，再用“发到全球店得到这个全球商品”那条记录的时间做起点，排除同货源历史上的旧发布。
    找不到起点时不过滤（宁可多拦，也不让售价不受控的商品漏过去）。
    """
    rows = ops.publish_records(product.source_item_id)
    starts = [
        str(r.get("gmtCreate")) for r in rows
        if str(r.get("platformItemId") or "") == global_item_id and str(r.get("shopId") or "") == str(global_shop_id) and r.get("gmtCreate")
    ]
    since = min(starts) if starts else ""
    return [r for r in rows if str(r.get("shopId") or "") == str(shop_id) and str(r.get("gmtCreate") or "") >= since]


def _final_receipts(product: Product, task_ids: list) -> list[dict] | None:
    """我们提交的每个妙手任务都到终态时返回它们的记录，否则返回 None。"""
    wanted = [str(t) for t in task_ids]
    rows = {str(r.get("moveCollectTaskDetailId")): r for r in ops.publish_records(product.source_item_id)}
    if all(t in rows and rows[t].get("status") in FINAL_PUBLISH_STATUSES for t in wanted):
        return [rows[t] for t in wanted]
    return None
