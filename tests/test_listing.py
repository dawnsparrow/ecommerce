"""上架流水线：纯函数单测 + 用假模型、假妙手、假出图跑通整条编排。"""
import io
import json

import pytest
from PIL import Image

from app import pricing
from app.agents import engine
from app.listing import assemble, catalog, copywriting, images, ops, pipeline
from app.listing.textcheck import check_texts
from app.models import Product, Shop, Task
from app.storage import oss
from app.tasks import service
from app.tasks.state import Action, Status


# ---------- 图上文字核对 ----------

def test_wrong_character_is_caught():
    # 实测案例：模型把“隱形”画成了近似“隱影”的字
    problems = check_texts(["側邊雙車線工藝", "質感隱影拉鍊"], ["側邊雙車線工藝", "質感隱形拉鍊"], [])
    assert len(problems) == 1 and "質感隱形拉鍊" in problems[0]


def test_exact_text_passes_ignoring_spaces_and_punctuation():
    assert check_texts(["側邊 雙車線工藝，", "質感隱形拉鍊"], ["側邊雙車線工藝", "質感隱形拉鍊"], ["海宁布泉谷家纺有限公司"]) == []


def test_leftover_watermark_and_unplanned_text_are_caught():
    assert "残留" in check_texts(["海宁布泉谷家纺有限公司"], [], ["海宁布泉谷家纺有限公司"])[0]
    assert "计划之外" in check_texts(["限時特價"], [], [])[0]


def test_text_on_the_product_itself_is_allowed():
    assert check_texts(["HOME"], [], [], allowed=["HOME"]) == []
    assert check_texts([], [], ["水印"]) == []


# ---------- 链接解析 ----------

def test_offer_id_parsing():
    assert pipeline.parse_offer_id("https://detail.1688.com/offer/7000000000001.html?spm=a") == "7000000000001"
    for bad in ("https://detail.1688.com/", "https://item.taobao.com/offer/123456789.html", ""):
        with pytest.raises(pipeline.ListingError):
            pipeline.parse_offer_id(bad)


# ---------- 文案校验 ----------

def make_product(**kw):
    source = {
        "title": "示例抱枕套",
        "cateList": ["家纺家饰"],
        "sourceAttrs": [{"name": "材质", "value": "亚麻"}],
        "imgUrls": ["http://img/main1.jpg", "http://img/main2.jpg", "http://img/main3.jpg"],
        "colorMap": {"1#米白色": {"name": "1#米白色", "imgUrl": "http://img/main1.jpg", "imgUrls": ["http://img/main1.jpg"]}},
        "sizeMap": {"40*40cm(示例枕套130g)": {"name": "40*40cm(示例枕套130g)"}},
        "sourceList": [{"sourceItemId": "7000000000001"}],
    }
    return Product(platform="shopee", site="TW", source_item_id="7000000000001", source_title="示例抱枕套",
                   source_url="https://detail.1688.com/offer/7000000000001.html", source_data=source, **kw)


GOOD_COPY = {
    "title": "範例抱枕套 純色沙發靠墊套",
    "description": "材質為亞麻混紡，觸感自然透氣。本商品僅含抱枕套，不含枕芯。顏色因螢幕不同略有色差。",
    "color_names": {"1#米白色": "亞麻原色"},
    "size_names": {"40*40cm(示例枕套130g)": "40x40cm（不含枕芯）"},
}


def test_copy_validation():
    product = make_product()
    assert copywriting.validate(GOOD_COPY, product) == []
    assert any("超过上限" in p for p in copywriting.validate({**GOOD_COPY, "title": "字" * 61}, product))
    assert any("缺少" in p for p in copywriting.validate({**GOOD_COPY, "color_names": {}}, product))
    assert any("超过" in p for p in copywriting.validate({**GOOD_COPY, "size_names": {"40*40cm(示例枕套130g)": "字" * 21}}, product))
    assert any("description" in p for p in copywriting.validate({**GOOD_COPY, "description": "短"}, product))


# ---------- 组装草稿 ----------

SNAPSHOT = {
    "title": "旧标题", "cid": None, "price": "55.50", "notes": "旧", "richTextDesc": "<img src='x'>",
    "brand": {"brandId": None, "brandName": None}, "attributeMaps": {}, "logisticList": [],
    "imgUrls": ["http://img/main1.jpg"], "colorPropName": "颜色", "sizePropName": "规格",
    "packageLength": 0.5, "packageWidth": 40, "packageHeight": 40,
    "colorMap": {"1#米白色": {"name": "1#米白色", "imgUrl": "http://img/main1.jpg", "imgUrls": ["http://img/main1.jpg"]}},
    "sizeMap": {"40*40cm(示例枕套130g)": {"name": "40*40cm(示例枕套130g)"}},
    "skuMap": {";1#米白色;40*40cm(示例枕套130g);": {
        "itemNum": "7000000000001_1#米白色_40*40cm", "price": 60.25, "originPrice": 18.0, "stock": 100, "weight": 0.13,
        "packageHeight": 0.5, "packageLength": 40, "packageWidth": 40}},
}
LOGISTICS = {str(i): {"label": f"渠道{i}", "value": str(i)} for i in (38010, 38011, 38012, 38018, 38020, 38066)}
CATALOG = {"cid": 101148, "category_path": "家居生活 > 寢具 > 抱枕套", "attribute_maps": {"100134": {"attributeId": 100134}}, "attribute_notes": ["材质：其他"]}


def build(**kw):
    costs = pricing.load_costs("shopee_tw")
    quotes = assemble.price_skus(SNAPSHOT["skuMap"], costs, "general")
    args = dict(copy_data=GOOD_COPY, catalog=CATALOG, main_image_urls=["https://oss/a.jpg", "https://oss/b.jpg"],
                color_image_urls={"1#米白色": "https://oss/a.jpg"}, quotes=quotes, logistics_channel_ids=[38010, 38011])
    return assemble.build_site_data(SNAPSHOT, LOGISTICS, **{**args, **kw}), quotes


def test_build_site_data_localizes_names_and_fixes_required_fields():
    data, quotes = build()
    key = ";亞麻原色;40x40cm（不含枕芯）;"
    assert list(data["skuMap"]) == [key]
    sku = data["skuMap"][key]
    assert sku["price"] == quotes[";1#米白色;40*40cm(示例枕套130g);"].price == data["price"]
    assert sku["itemNum"] == "7000000000001_1#米白色_40*40cm"  # 商家编码保留货源规格，采购时要用
    assert (sku["packageHeight"], data["packageLength"]) == (1, 1)  # 0.5 厘米向上取整
    assert list(data["colorMap"]) == ["亞麻原色"] and data["colorMap"]["亞麻原色"]["imgUrl"] == "https://oss/a.jpg"
    assert list(data["sizeMap"]) == ["40x40cm（不含枕芯）"]
    assert data["title"] == GOOD_COPY["title"] and data["cid"] == 101148 and data["brand"]["brandId"] == 0
    assert [l["logisticId"] for l in data["logisticList"]] == [38010, 38011]
    assert "<img" not in data["richTextDesc"] and data["imgUrls"] == ["https://oss/a.jpg", "https://oss/b.jpg"]
    assert SNAPSHOT["skuMap"][";1#米白色;40*40cm(示例枕套130g);"]["price"] == 60.25  # 不改动快照


def test_build_rejects_unavailable_logistics_and_unpriceable_sku():
    with pytest.raises(ValueError):
        build(logistics_channel_ids=[99999])
    with pytest.raises(pricing.PricingError):
        assemble.price_skus({"k": {"originPrice": 10, "weight": 0}}, pricing.load_costs("shopee_tw"), "general")


# 单规格商品：妙手草稿 skuMap 为空，货价和重量在草稿顶层
SINGLE_SNAPSHOT = {
    **{k: v for k, v in SNAPSHOT.items() if k not in ("colorMap", "sizeMap", "skuMap")},
    "colorPropName": "颜色", "sizePropName": "尺码", "colorMap": {}, "sizeMap": {}, "skuMap": {},
    "price": "32.21", "originPrice": "5.2", "weight": 0.3, "stock": "100", "itemNum": "",
    "packageLength": None, "packageWidth": None, "packageHeight": None,
}


def test_single_sku_draft_is_priced_from_top_level_fields():
    costs = pricing.load_costs("shopee_tw")
    sku_map = assemble.pricing_skus(SINGLE_SNAPSHOT)
    assert list(sku_map) == [assemble.SINGLE_SKU_KEY]
    assert assemble.pricing_skus(SNAPSHOT) is SNAPSHOT["skuMap"]  # 多规格不受影响
    quotes = assemble.price_skus(sku_map, costs, "general")
    assert quotes[assemble.SINGLE_SKU_KEY] == pricing.quote(costs, 5.2, 300, "general")
    data = assemble.build_site_data(
        SINGLE_SNAPSHOT, LOGISTICS, copy_data={**GOOD_COPY, "color_names": {}, "size_names": {}}, catalog=CATALOG,
        main_image_urls=["https://oss/a.jpg"], color_image_urls={}, quotes=quotes, logistics_channel_ids=[38010],
    )
    assert data["skuMap"] == {} and data["colorMap"] == {} and data["sizeMap"] == {}
    assert data["price"] == quotes[assemble.SINGLE_SKU_KEY].price != SINGLE_SNAPSHOT["price"]
    assert (data["colorPropName"], data["sizePropName"]) == ("颜色", "尺码")
    assert (data["packageLength"], data["packageWidth"], data["packageHeight"]) == (1, 1, 1)
    text = assemble.summary("货源", GOOD_COPY, CATALOG, sku_map, quotes, {"main": 1, "color": 0, "dropped": 0}, "TWD")
    assert "**1. 单规格**" in text
    assert f"售价：**NT${quotes[assemble.SINGLE_SKU_KEY].price}**" in text
    assert "货价 ¥5.2｜重 300g" in text
    assert "利润率" in text


def test_single_sku_without_top_level_price_is_reported():
    with pytest.raises(pricing.PricingError):
        assemble.price_skus(assemble.pricing_skus({**SINGLE_SNAPSHOT, "originPrice": None}), pricing.load_costs("shopee_tw"), "general")
    with pytest.raises(ValueError):
        assemble.build_site_data(
            SINGLE_SNAPSHOT, LOGISTICS, copy_data={**GOOD_COPY, "color_names": {}, "size_names": {}}, catalog=CATALOG,
            main_image_urls=["https://oss/a.jpg"], color_image_urls={}, quotes={}, logistics_channel_ids=[38010],
        )


# ---------- 类目与属性 ----------

TREE = {"1": {"cid": "1", "name": "家居生活", "isLastLevel": "0", "children": {
    "11": {"cid": "11", "name": "寢具", "isLastLevel": "0", "children": {
        "111": {"cid": "111", "name": "抱枕套", "isLastLevel": "1", "children": {}}}}}},
    "2": {"cid": "2", "name": "女包", "isLastLevel": "1", "children": {}}}
ATTRS = [
    {"attributeId": 100134, "originalAttributeName": "Material", "displayAttributeName": "材质", "isMandatory": True,
     "inputType": "MULTIPLE_SELECT_COMBO_BOX", "maxInputValueNumber": 5, "mandatoryRegion": ["TW", "ID"],
     "attributeValueList": [{"valueId": 1257, "originalValueName": "Others", "displayValueName": "其他"},
                            {"valueId": 1823, "originalValueName": "Linen", "displayValueName": "亚麻"}]},
    {"attributeId": 100391, "originalAttributeName": "Bundle Set", "displayAttributeName": "套装", "isMandatory": True,
     "inputType": "DROP_DOWN", "maxInputValueNumber": 1, "mandatoryRegion": ["TH"], "attributeValueList": []},
    {"attributeId": 100162, "originalAttributeName": "Pattern", "displayAttributeName": "图案", "isMandatory": False,
     "inputType": "MULTIPLE_SELECT_COMBO_BOX", "maxInputValueNumber": 2, "mandatoryRegion": [],
     "attributeValueList": [{"valueId": 501, "originalValueName": "Plain", "displayValueName": "纯色"}]},
]


def test_category_is_chosen_from_full_paths_under_shortlisted_tops(fake_llm):
    llm = fake_llm([{"cids": ["1"]}, {"cid": "111"}])
    assert catalog.choose_category(llm, TREE, {}) == (111, "家居生活 > 寢具 > 抱枕套")
    assert "111: 家居生活 > 寢具 > 抱枕套" in llm.calls[1][1]["content"] and "女包" not in llm.calls[1][1]["content"].split("编号")[-1]
    with pytest.raises(Exception):
        catalog.choose_category(fake_llm([{"cids": ["1"]}, {"cid": "2"}]), TREE, {})  # 不在圈定大类下的类目
    with pytest.raises(Exception):
        catalog.choose_category(fake_llm([{"cids": ["999"]}]), TREE, {})


def test_only_attributes_mandatory_for_the_site_are_filled(fake_llm):
    assert [a["attributeId"] for a in catalog.mandatory_attributes(ATTRS, "TW")] == [100134]
    maps, notes = catalog.fill_attributes(fake_llm([{"100134": {"valueIds": [1823, 424242], "text": ""}}]), ATTRS, "TW", {})
    assert list(maps) == ["100134"] and [v["valueId"] for v in maps["100134"]["valueList"]] == [1823]
    assert notes == ["材质（必填）：亚麻"]
    # 模型没给出有效值时：必填属性退回“其他”，选填属性不填
    maps, _ = catalog.fill_attributes(fake_llm([{}]), ATTRS, "TW", {})
    assert list(maps) == ["100134"] and maps["100134"]["valueList"][0]["valueId"] == 1257
    # 有依据的选填属性会填上；选填属性不接受自填文字
    reply = {"100134": {"valueIds": [1823]}, "100162": {"valueIds": [501]}}
    maps, notes = catalog.fill_attributes(fake_llm([reply]), ATTRS, "TW", {})
    assert maps["100162"]["isRequire"] is False and "图案：纯色" in notes and "材质（必填）：亚麻" in notes
    maps, _ = catalog.fill_attributes(fake_llm([{"100134": {"valueIds": [1823]}, "100162": {"text": "自编"}}]), ATTRS, "TW", {})
    assert "100162" not in maps


def test_global_mandatory_text_attributes_are_exposed_and_optional_to_leave_blank():
    attrs = [
        {
            "attributeId": 100942,
            "originalAttributeName": "Dimension (L x W x H)",
            "displayAttributeName": "尺寸（长 x 宽 x 高）",
            "isMandatory": True,
            "inputType": "TEXT_FILED",
            "maxInputValueNumber": 1,
            "mandatoryRegion": ["ID"],
            "attributeUnit": [],
            "attributeValueList": [],
        },
        {
            "attributeId": 101197,
            "originalAttributeName": "Registration ID",
            "displayAttributeName": "Registration ID",
            "isMandatory": True,
            "inputType": "TEXT_FILED",
            "maxInputValueNumber": 1,
            "mandatoryRegion": ["BR"],
            "attributeUnit": [],
            "attributeValueList": [],
        },
    ]
    assert catalog.mandatory_attributes(attrs, "TW") == []
    assert [a["attributeId"] for a in catalog.global_mandatory_attributes(attrs, "TW")] == [100942, 101197]
    specs = {s["attributeId"]: s for s in catalog.attribute_specs(attrs, "TW")}
    assert 100942 in specs and specs[100942]["必填"] is False and specs[100942]["全球必填"] is True and specs[100942]["可自填"] is True
    assert 101197 in specs and specs[101197]["全球必填"] is True and specs[101197]["必填站点"] == ["BR"]

    maps, notes = catalog.build_attribute_maps(attrs, "TW", {"100942": {"text": "23 x 9 x 24 cm"}})
    assert list(maps) == ["100942"]
    assert maps["100942"]["isRequire"] is True
    assert maps["100942"]["valueList"] == [
        {"valueId": 0, "valueName": "23 x 9 x 24 cm", "valueUnit": "", "originalValueName": "23 x 9 x 24 cm"}
    ]
    assert notes == ["尺寸（长 x 宽 x 高）（全球必填）：23 x 9 x 24 cm"]


# ---------- 整条流水线 ----------

def png(color):
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buffer, "PNG")
    return buffer.getvalue()


class RouterLLM:
    """按提示词内容返回对应的回复，模拟各个角色。"""

    def __init__(self):
        self.screened = 0
        self.transcribed = 0

    def chat(self, messages, *, json_mode=False):
        content = messages[-1]["content"]
        text = content if isinstance(content, str) else content[0]["text"]
        if "写上架文案" in text:
            return json.dumps({**GOOD_COPY, "note": ""}, ensure_ascii=False)
        if "审核最新一版交付物" in text:
            return json.dumps({"verdict": "pass", "comments": "可以"}, ensure_ascii=False)
        if "筛图规则检查" in text:
            self.screened += 1
            reply = [
                {"is_product": True, "kind": "卖点图", "has_watermark": True, "watermarks": ["某某家纺有限公司"], "captions": ["高品质隐形拉链"]},
                {"is_product": True, "kind": "场景图", "has_watermark": False, "watermarks": [], "captions": []},
                {"is_product": False, "kind": "工厂图", "has_watermark": False, "watermarks": [], "captions": []},
            ][self.screened - 1]
            return json.dumps(reply, ensure_ascii=False)
        if "改写成台湾买家习惯" in text:
            return json.dumps({"高品质隐形拉链": "質感隱形拉鍊"}, ensure_ascii=False)
        if "逐字抄录" in text:
            self.transcribed += 1  # 第一次出图有错字，第二次正确
            return json.dumps({"texts": ["質感隱影拉鍊" if self.transcribed == 1 else "質感隱形拉鍊"]}, ensure_ascii=False)
        if "第一张是供应商原图" in text:
            return json.dumps({"same_product": True, "watermark_left": False, "is_product": True, "issues": ""})
        if "圈定 Shopee 的一级类目" in text:
            return json.dumps({"cids": ["1"]})
        if "选择 Shopee 的末级类目" in text:
            return json.dumps({"cid": "111"})
        if "审核上架专员组装的草稿" in text:
            return json.dumps({"verdict": "pass", "comments": "范围内无问题"}, ensure_ascii=False)
        if "填写类目属性" in text:
            return json.dumps({"100134": {"valueIds": [1823], "text": ""}})
        raise AssertionError(f"没有预设回复的提示词：{text[:80]}")


@pytest.fixture
def world(monkeypatch, tmp_path, session_factory):
    """把妙手、OSS、出图、下载都换成假的，记录对外的写操作。"""
    calls = {"saved": [], "published": [], "edits": []}
    product_source = make_product().source_data
    monkeypatch.setattr(ops, "collect", lambda url, item_id: 1)
    monkeypatch.setattr(ops, "common_detail", lambda common_id: dict(product_source))
    monkeypatch.setattr(ops, "claim_to_shopee", lambda item_id, common_id: 2)
    calls.update(saved_global=[], global_published=[], shop_tasks=[])

    def site_data(detail_id, site):  # 像真的妙手一样：按站点返回，保存过就返回保存后的内容
        history = calls["saved"] if site == "TW" else calls["saved_global"]
        current = history[-1] if history else SNAPSHOT
        options = LOGISTICS if site == "TW" else {}
        return {"siteDetailSimpleData": json.loads(json.dumps(current)), "logisticOptions": options, "ossMd5": "md5"}

    monkeypatch.setattr(ops, "site_data", site_data)

    def find_global_item(shop_id, title):
        return {"platformItemId": "70000000014", "salePrice": "42.00", "title": title} if calls["confirm"] and calls["published"] else None

    monkeypatch.setattr(ops, "find_global_item", find_global_item)
    calls["records"] = []  # 妙手发布记录（search_move_collect_list）
    calls["shop_receipt"] = {"status": "success", "reason": None}  # 我们发到店铺的任务最终的结果

    def publish_global_to_shop(item_id, shop_id, use_miaoshou=False):
        calls["shop_tasks"].append((item_id, shop_id))
        receipt = calls["shop_receipt"]
        calls["records"].append({
            "moveCollectTaskDetailId": "8909", "shopId": str(shop_id), "site": "TW", "status": receipt["status"], "reason": receipt["reason"],
            "gmtCreate": "2015-12-20 10:00:56", "platformItemId": "70000000011" if receipt["status"] == "success" else None,
        })
        return [8909]

    monkeypatch.setattr(ops, "publish_global_to_shop", publish_global_to_shop)
    monkeypatch.setattr(ops, "publish_records", lambda source_item_id: [dict(r) for r in calls["records"]])
    monkeypatch.setattr(ops, "save_site_data", lambda detail_id, site, md5, data: calls["saved" if site == "TW" else "saved_global"].append(data) or "md5-2")
    monkeypatch.setattr(ops, "category_tree", lambda site: TREE)
    monkeypatch.setattr(ops, "category_attributes", lambda cid, shop: ATTRS)
    monkeypatch.setattr(ops, "publish", lambda detail_id, shop_id: calls["published"].append((detail_id, shop_id)) or {})
    calls["confirm"] = True
    monkeypatch.setattr(pipeline, "PUBLISH_CONFIRM_SECONDS", 0)
    monkeypatch.setattr(pipeline, "SHOP_PUBLISH_CONFIRM_SECONDS", 0)
    monkeypatch.setattr(oss, "put_file", lambda key, path: key)
    monkeypatch.setattr(oss, "signed_url", lambda key, expires_in=0: f"https://oss.test/{key}?sig={len(calls['saved'])}")
    monkeypatch.setattr(oss, "key_from_url", lambda url: url.split("oss.test/")[1].split("?")[0] if "oss.test/" in url else None)
    monkeypatch.setattr(images, "DATA_DIR", tmp_path)
    monkeypatch.setattr("app.config.DATA_DIR", tmp_path)
    monkeypatch.setattr(images, "text_mode", lambda product: "localize")
    colors = {"main1": "red", "main2": "green", "main3": "blue"}
    monkeypatch.setattr(images, "download", lambda url: png(colors[url.rsplit("/", 1)[1].split(".")[0]]))

    class FakeComfy:
        def edit_image(self, prompt, paths, *, resolution, out_dir):
            calls["edits"].append(prompt)
            out_dir.mkdir(parents=True, exist_ok=True)
            target = out_dir / f"edit{len(calls['edits'])}.png"
            Image.new("RGB", (1024, 1024), "white").save(target)
            return [target]

    monkeypatch.setattr(images, "comfy", lambda: FakeComfy())
    with session_factory() as s:
        s.add(Shop(miaoshou_shop_id=8800001, parent_miaoshou_shop_id=8800000, platform="shopee", site="TW", name="店"))
        s.commit()
    return calls


def run_until_idle(llm, session_factory, limit=40):
    for _ in range(limit):
        if engine.tick(llm, session_factory) == 0:
            return
    raise AssertionError("引擎没有停下来")


def test_full_listing_pipeline(world, session_factory):
    with session_factory() as s:
        parent_id = pipeline.create_listing(s, "https://detail.1688.com/offer/7000000000001.html").id
        s.commit()
    llm = RouterLLM()
    run_until_idle(llm, session_factory)

    with session_factory() as s:
        parent = s.get(Task, parent_id)
        children = {c.type: c for c in s.query(Task).filter(Task.parent_id == parent_id)}
        product = s.get(Product, parent.payload["product_id"])
        assert parent.status == Status.AWAITING_APPROVAL, parent.error
        assert {c.status for c in children.values()} == {Status.DONE}
        assert children["listing.images"].rounds_used == 1  # 第一次出图有错字，被质检打回一次

        by_url = {i.src_url: i for i in product.images if i.role == "main"}
        edited, kept, dropped = (by_url[f"http://img/main{n}.jpg"] for n in (1, 2, 3))
        assert (edited.action, edited.status, edited.plan["attempts"]) == ("edit", "passed", 2)
        assert (kept.action, kept.status, dropped.status) == ("keep", "passed", "dropped")
        assert Image.open(edited.out_path).size == Image.open(kept.out_path).size == (800, 800)
        color_image = next(i for i in product.images if i.role == "color")
        assert color_image.out_path == edited.out_path  # 与主图内容相同，共用处理结果
        assert product.status == "drafted" and product.listing["category_path"] == "家居生活 > 寢具 > 抱枕套"
        summary_text = service.latest_artifact(s, parent).content

    assert len(world["edits"]) == 2 and "質感隱形拉鍊" in world["edits"][0] and "某某家纺有限公司" in world["edits"][0]
    assert len(world["saved"]) == 1 and world["published"] == []  # 批准前不发布
    draft = world["saved"][0]
    assert len(draft["imgUrls"]) == 2 and all(u.startswith("https://oss.test/") for u in draft["imgUrls"])
    assert list(draft["skuMap"]) == [";亞麻原色;40x40cm（不含枕芯）;"]
    assert draft["attributeMaps"]["100134"]["valueList"][0]["valueId"] == 1823
    assert "利润率" in summary_text and "亞麻原色 / 40x40cm（不含枕芯）" in summary_text

    with session_factory() as s:
        service.apply_action(s, s.get(Task, parent_id), Action.OWNER_APPROVE, "owner", "发布")
        s.commit()
    run_until_idle(llm, session_factory)
    assert world["published"] == [(2, 8800000)]  # 第一步发到全球店
    assert world["shop_tasks"] == [("70000000014", 8800001)]  # 第二步用平台的全球商品 ID 发到台湾店
    assert len(world["saved"]) == 2 and "sig=1" in world["saved"][1]["imgUrls"][0]  # 发布前重新签名并保存
    assert len(world["saved_global"]) == 2
    run_until_idle(llm, session_factory)
    assert world["published"] == [(2, 8800000)] and len(world["shop_tasks"]) == 1  # 不会重复发布
    with session_factory() as s:
        product = s.get(Product, 1)
        assert product.status == "publish_submitted" and product.listing["global_item_id"] == "70000000014"
        assert product.listing["shop_publish_task_ids"] == [8909] and product.listing["shop_item_ids"] == ["70000000011"]
        assert "回执成功" in s.get(Task, parent_id).messages[-1].content


GLOBAL_RECORD = {
    "moveCollectTaskDetailId": "7000000019", "shopId": "8800000", "site": "SHOPEEGLOBAL", "status": "success", "reason": None,
    "gmtCreate": "2015-12-20 10:00:38", "platformItemId": "70000000014",
}


def approve_and_publish(session_factory):
    with session_factory() as s:
        parent_id = pipeline.create_listing(s, "https://detail.1688.com/offer/7000000000001.html").id
        s.commit()
    llm = RouterLLM()
    run_until_idle(llm, session_factory)
    with session_factory() as s:
        service.apply_action(s, s.get(Task, parent_id), Action.OWNER_APPROVE, "owner")
        s.commit()
    run_until_idle(llm, session_factory)
    return parent_id


def test_publish_stops_when_miaoshou_already_auto_published_to_the_shop(world, session_factory, notifications):
    world["records"] += [
        dict(GLOBAL_RECORD),
        # 同货源历史上的旧发布（早于这次全球商品），不算冲突
        {"moveCollectTaskDetailId": "7000000017", "shopId": "8800001", "site": "TW", "status": "success", "gmtCreate": "2015-09-12 01:00:00", "platformItemId": "70000000007"},
        # 妙手自己生成的发台湾店任务
        {"moveCollectTaskDetailId": "7000000020", "shopId": "8800001", "site": "TW", "status": "success", "gmtCreate": "2015-12-20 10:00:52", "platformItemId": "70000000011"},
    ]
    parent_id = approve_and_publish(session_factory)
    assert world["published"] == [(2, 8800000)]
    assert world["shop_tasks"] == []  # 不再调用 publish_global_to_shop
    with session_factory() as s:
        product, task = s.get(Product, 1), s.get(Task, parent_id)
        assert product.status == "publish_blocked"
        assert [t["moveCollectTaskDetailId"] for t in product.listing["conflicting_shop_tasks"]] == ["7000000020"]
        assert task.payload["after_done"].startswith("error: ListingError")
        text = task.messages[-1].content
        assert "7000000020" in text and "isUseShopeeGlobalSetting=1" in text and "7000000017" not in text
    assert any("7000000020" in text for _, text in notifications)


def test_failed_auto_publish_task_does_not_block(world, session_factory):
    # 12/16 #5 的情况：妙手自己的任务失败了，我们照常发布
    world["records"] += [
        dict(GLOBAL_RECORD),
        {"moveCollectTaskDetailId": "7000000018", "shopId": "8800001", "site": "TW", "status": "fail", "gmtCreate": "2015-12-20 10:00:50", "reason": "无法上架"},
    ]
    approve_and_publish(session_factory)
    assert len(world["shop_tasks"]) == 1
    with session_factory() as s:
        assert s.get(Product, 1).status == "publish_submitted"


def test_duplicate_publish_receipt_is_reported_as_preempted(world, session_factory, notifications):
    world["shop_receipt"] = {"status": "fail", "reason": "该全球商品已发布到同个站点，CNSC店铺ID为7000000004，商品ID为70000000011，如需上新请删除后再试"}
    parent_id = approve_and_publish(session_factory)
    assert len(world["shop_tasks"]) == 1
    with session_factory() as s:
        product, task = s.get(Product, 1), s.get(Task, parent_id)
        assert product.status == "publish_failed"
        assert product.listing["shop_publish_failures"][0]["moveCollectTaskDetailId"] == "8909"
        text = task.messages[-1].content
        assert "8909" in text and "已发布到同个站点" in text and "抢跑" in text and "isUseShopeeGlobalSetting=1" in text
    assert any("抢跑" in text for _, text in notifications)


def test_other_failed_receipt_is_reported_as_failed(world, session_factory):
    world["shop_receipt"] = {"status": "fail", "reason": "类目属性缺失"}
    parent_id = approve_and_publish(session_factory)
    with session_factory() as s:
        product, task = s.get(Product, 1), s.get(Task, parent_id)
        assert product.status == "publish_failed"
        text = task.messages[-1].content
        assert "8909" in text and "类目属性缺失" in text and "抢跑" not in text


def test_receipt_that_never_finishes_is_unconfirmed_not_submitted(world, session_factory):
    world["shop_receipt"] = {"status": "processing", "reason": None}
    approve_and_publish(session_factory)
    with session_factory() as s:
        assert s.get(Product, 1).status == "publish_unconfirmed"


def test_global_site_draft_price_is_backed_out_of_the_platform_formula(world, session_factory):
    with session_factory() as s:
        pipeline.create_listing(s, "https://detail.1688.com/offer/7000000000001.html")
        s.commit()
    run_until_idle(RouterLLM(), session_factory)
    local, global_ = world["saved"][0], world["saved_global"][0]
    # 全球价是反推出来的：妙手按公式算出折前价，打完折买家支付的正好是目标售价（向上取整的误差不到 1 元）
    formula = pricing.load_miaoshou_formula("shopee_tw")
    list_price = formula.list_price(global_["price"])
    assert list_price == formula.list_price_for(local["price"])
    assert formula.discounted_price(list_price) == local["price"]
    assert global_["title"] == local["title"] and list(global_["skuMap"]) == list(local["skuMap"])
    assert global_["logisticList"] == [] and global_["imgUrls"] == local["imgUrls"]


def test_tw_listing_resets_inherited_shipping_and_reviews_both_saved_drafts(world, session_factory, monkeypatch):
    original_read = ops.site_data

    def read_draft(detail_id, site):
        response = original_read(detail_id, site)
        data = response["siteDetailSimpleData"]
        history = world["saved"] if site == "TW" else world["saved_global"]
        if not history:
            data.update(isPreOrder=1, daysToShip=5, preOrderType="sku")
            for sku in data["skuMap"].values():
                sku["daysToShip"] = 5
        elif site == ops.GLOBAL_SITE:
            # 模拟妙手回读与提交的值不同，审批人必须看到回读值。
            data.update(isPreOrder=1, daysToShip=4, preOrderType="sku")
            for sku in data["skuMap"].values():
                sku["daysToShip"] = 7
        return response

    monkeypatch.setattr(ops, "site_data", read_draft)
    with session_factory() as s:
        parent_id = pipeline.create_listing(s, "https://detail.1688.com/offer/7000000000001.html").id
        s.commit()
    run_until_idle(RouterLLM(), session_factory)
    for draft in (world["saved"][0], world["saved_global"][0]):
        assert (draft["isPreOrder"], draft["daysToShip"], draft["preOrderType"]) == (0, 1, "spu")
        assert all(sku["daysToShip"] is None for sku in draft["skuMap"].values())
    with session_factory() as s:
        task = s.get(Task, parent_id)
        assert task.status == Status.AWAITING_APPROVAL
        summary = service.latest_artifact(s, task).content
        assert "台湾草稿：非预售，1 天出货，按商品设置" in summary
        assert "全球草稿：预售，4 天出货，按规格设置" in summary
        assert "亞麻原色 / 40x40cm（不含枕芯）：7 天" in summary


def test_global_publish_failure_receipt_is_reported_immediately(world, session_factory, monkeypatch, notifications):
    world["confirm"] = False
    world["records"].append({
        "moveCollectTaskDetailId": "9000000001", "shopId": "8800000", "collectBoxDetailId": "2",
        "site": "SHOPEEGLOBAL", "status": "fail", "reason": "历史旧失败", "gmtCreate": "2015-12-20 10:00:00",
    })

    def fail_publish(detail_id, shop_id):
        world["published"].append((detail_id, shop_id))
        world["records"].append({
            "moveCollectTaskDetailId": "7000000021", "shopId": str(shop_id), "collectBoxDetailId": str(detail_id),
            "site": "SHOPEEGLOBAL", "status": "fail",
            "reason": "属性【Assembled Product Dimension (L x W x H)】必填", "gmtCreate": "2015-12-24 10:30:00",
        })
        return {}

    monkeypatch.setattr(ops, "publish", fail_publish)
    parent_id = approve_and_publish(session_factory)
    assert world["shop_tasks"] == []
    with session_factory() as s:
        product, task = s.get(Product, 1), s.get(Task, parent_id)
        assert product.status == "publish_failed"
        assert [r["moveCollectTaskDetailId"] for r in product.listing["global_publish_failures"]] == ["7000000021"]
        assert "Assembled Product Dimension (L x W x H)" in task.messages[-1].content
    assert any("Assembled Product Dimension (L x W x H)" in text for _, text in notifications)


def test_publish_that_never_shows_up_is_reported_as_unconfirmed(world, session_factory, notifications):
    world["confirm"] = False
    with session_factory() as s:
        parent_id = pipeline.create_listing(s, "https://detail.1688.com/offer/7000000000001.html").id
        s.commit()
    llm = RouterLLM()
    run_until_idle(llm, session_factory)
    with session_factory() as s:
        service.apply_action(s, s.get(Task, parent_id), Action.OWNER_APPROVE, "owner")
        s.commit()
    run_until_idle(llm, session_factory)
    with session_factory() as s:
        assert s.get(Product, 1).status == "publish_unconfirmed"
        assert "很可能失败" in s.get(Task, parent_id).messages[-1].content
    assert world["shop_tasks"] == []  # 全球商品没建成，不会去发店铺
    assert any("发布未确认" in text for _, text in notifications)


def test_default_text_mode_removes_captions_instead_of_redrawing_them(world, session_factory, monkeypatch):
    monkeypatch.setattr(images, "text_mode", lambda product: "remove")

    class NoTextLLM(RouterLLM):
        def chat(self, messages, *, json_mode=False):
            content = messages[-1]["content"]
            text = content if isinstance(content, str) else content[0]["text"]
            if "逐字抄录" in text:
                return json.dumps({"texts": []})
            return super().chat(messages, json_mode=json_mode)

    with session_factory() as s:
        parent_id = pipeline.create_listing(s, "https://detail.1688.com/offer/7000000000001.html").id
        s.commit()
    run_until_idle(NoTextLLM(), session_factory)
    with session_factory() as s:
        assert s.get(Task, parent_id).status == Status.AWAITING_APPROVAL
        edited = next(i for i in s.get(Product, 1).images if i.action == "edit")
        assert (edited.plan["mode"], edited.plan["expected"], edited.plan["attempts"]) == ("remove", [], 1)
    assert len(world["edits"]) == 1 and "Remove all overlaid caption" in world["edits"][0] and "質感" not in world["edits"][0]


def test_single_sku_listing_assembles_draft(world, session_factory, monkeypatch):
    """回归：单规格商品组装草稿时报 min() iterable argument is empty。"""
    source = {**make_product().source_data, "colorMap": {}, "sizeMap": {}, "skuMap": []}
    monkeypatch.setattr(ops, "common_detail", lambda common_id: dict(source))
    monkeypatch.setitem(globals(), "SNAPSHOT", SINGLE_SNAPSHOT)
    with session_factory() as s:
        parent_id = pipeline.create_listing(s, "https://detail.1688.com/offer/7000000000001.html").id
        s.commit()
    run_until_idle(RouterLLM(), session_factory)
    with session_factory() as s:
        parent = s.get(Task, parent_id)
        assert parent.status == Status.AWAITING_APPROVAL, parent.error
        listing = s.get(Product, parent.payload["product_id"]).listing
        summary_text = service.latest_artifact(s, parent).content
    local, global_ = world["saved"][0], world["saved_global"][0]
    assert local["skuMap"] == {} and global_["skuMap"] == {} and world["published"] == []
    assert listing["price_min"] == listing["price_max"] == local["price"]
    assert listing["global_price_min"] == listing["global_price_max"] == global_["price"]
    formula = pricing.load_miaoshou_formula("shopee_tw")
    assert formula.discounted_price(formula.list_price(global_["price"])) == local["price"]
    assert "**1. 单规格**" in summary_text and "货价 ¥5.2｜重 300g" in summary_text


def test_same_source_cannot_be_listed_twice(world, session_factory):
    with session_factory() as s:
        pipeline.create_listing(s, "https://detail.1688.com/offer/7000000000001.html")
        s.commit()
        with pytest.raises(pipeline.ListingError):
            pipeline.create_listing(s, "https://detail.1688.com/offer/7000000000001.html?x=1")


def test_reopened_child_makes_parent_wait_and_reassemble(world, session_factory):
    with session_factory() as s:
        parent_id = pipeline.create_listing(s, "https://detail.1688.com/offer/7000000000001.html").id
        s.commit()
    llm = RouterLLM()
    run_until_idle(llm, session_factory)
    with session_factory() as s:
        copy_task = s.query(Task).filter(Task.parent_id == parent_id, Task.type == "listing.copy").one()
        service.apply_action(s, copy_task, Action.REOPEN, "owner", "标题要突出亚麻材质")
        service.apply_action(s, s.get(Task, parent_id), Action.OWNER_REJECT, "owner", "文案重做后再给我")
        s.commit()
    run_until_idle(llm, session_factory)
    with session_factory() as s:
        assert s.get(Task, parent_id).status == Status.AWAITING_APPROVAL
        assert len(s.query(Task).filter(Task.parent_id == parent_id).all()) == 2  # 没有重复派子任务
    assert len(world["saved"]) == 2 and world["published"] == []
