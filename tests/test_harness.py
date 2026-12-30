"""/api/harness 外部 harness 原生执行工作流端到端测试。"""
from __future__ import annotations

import io
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.agents import engine
from app.api import routes as api_routes
from app.harness import routes as harness_routes, service as harness_service
from app.listing import images, ops, overlay, pipeline
from app.llm.router import Router
from app.models import Product, ProductImage, SelectionCandidate, Shop, Task
from app.selection import pipeline as selection
from app.selection.sources import MarketProduct
from app.storage import oss
from app.tasks import service as task_service
from app.tasks.state import Action, Status

GOOD_COPY = {
    "title": "範例抱枕套 純色沙發靠墊套",
    "description": "材質為亞麻混紡，觸感自然透氣。本商品僅含抱枕套，不含枕芯。顏色因螢幕不同略有色差。",
    "color_names": {"1#米白色": "亞麻原色"},
    "size_names": {"40*40cm(示例枕套130g)": "40x40cm（不含枕芯）"},
    "note": "首版文案",
}

SNAPSHOT = {
    "title": "旧标题", "cid": None, "price": "55.50", "notes": "旧", "richTextDesc": "<img src='x'>",
    "brand": {"brandId": None, "brandName": None}, "attributeMaps": {}, "logisticList": [],
    "imgUrls": ["http://img/main1.jpg"], "colorPropName": "颜色", "sizePropName": "规格",
    "packageLength": 0.5, "packageWidth": 40, "packageHeight": 40,
    "colorMap": {"1#米白色": {"name": "1#米白色", "imgUrl": "http://img/main1.jpg", "imgUrls": ["http://img/main1.jpg"]}},
    "sizeMap": {"40*40cm(示例枕套130g)": {"name": "40*40cm(示例枕套130g)"}},
    "skuMap": {";1#米白色;40*40cm(示例枕套130g);": {
        "itemNum": "7000000000001_1#米白色_40*40cm", "price": 60.25, "originPrice": 18.0, "stock": 100, "weight": 0.13,
        "packageHeight": 0.5, "packageLength": 40, "packageWidth": 40,
    }},
}
LOGISTICS = {str(i): {"label": f"渠道{i}", "value": str(i)} for i in (38010, 38011, 38012, 38018, 38020)}
TREE = {
    "1": {
        "cid": "1", "name": "家居生活", "isLastLevel": "0",
        "children": {
            "11": {
                "cid": "11", "name": "寢具", "isLastLevel": "0",
                "children": {"111": {"cid": "111", "name": "抱枕套", "isLastLevel": "1", "children": {}}},
            }
        },
    },
    "2": {"cid": "2", "name": "女包", "isLastLevel": "1", "children": {}},
}
ATTRS = [
    {
        "attributeId": 100134, "originalAttributeName": "Material", "displayAttributeName": "材质",
        "isMandatory": True, "inputType": "MULTIPLE_SELECT_COMBO_BOX", "maxInputValueNumber": 5,
        "mandatoryRegion": ["TW"],
        "attributeValueList": [
            {"valueId": 1257, "originalValueName": "Others", "displayValueName": "其他"},
            {"valueId": 1823, "originalValueName": "Linen", "displayValueName": "亚麻"},
        ],
    },
    {
        "attributeId": 100942, "originalAttributeName": "Dimension (L x W x H)", "displayAttributeName": "尺寸（长 x 宽 x 高）",
        "isMandatory": True, "inputType": "TEXT_FILED", "maxInputValueNumber": 1,
        "mandatoryRegion": ["ID"], "attributeUnit": [], "attributeValueList": [],
    },
    {
        "attributeId": 100162, "originalAttributeName": "Pattern", "displayAttributeName": "图案",
        "isMandatory": False, "inputType": "MULTIPLE_SELECT_COMBO_BOX", "maxInputValueNumber": 2,
        "mandatoryRegion": [],
        "attributeValueList": [{"valueId": 501, "originalValueName": "Plain", "displayValueName": "纯色"}],
    },
]


def _png_bytes(color):
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def env(monkeypatch, tmp_path, session_factory):
    cfg = tmp_path / "models.toml"
    cfg.write_text(
        '[default]\nbackend = "external"\n\n'
        '[roles.listing_reviewer]\nbackend = "agent"\nprovider = "codex"\nmodel = "gpt-6.1-sol"\n\n'
        '[roles.image_qc]\nbackend = "agent"\nprovider = "codex"\nmodel = "gpt-6.1-sol"\n\n'
        '[roles.selection_reviewer]\nbackend = "agent"\nprovider = "codex"\nmodel = "gpt-6.1-sol"\n',
        encoding="utf-8",
    )
    ext_router = Router(cfg)
    monkeypatch.setattr(harness_service, "router", ext_router)
    monkeypatch.setattr(engine, "router", ext_router)

    source_data = {
        "title": "示例抱枕套",
        "cateList": ["家纺家饰"],
        "sourceAttrs": [{"name": "材质", "value": "亚麻"}],
        "imgUrls": ["http://img/main1.jpg", "http://img/main2.jpg", "http://img/main3.jpg", "http://img/main4.jpg"],
        "colorMap": {"1#米白色": {"name": "1#米白色", "imgUrl": "http://img/main1.jpg", "imgUrls": ["http://img/main1.jpg"]}},
        "sizeMap": {"40*40cm(示例枕套130g)": {"name": "40*40cm(示例枕套130g)"}},
        "sourceList": [{"sourceItemId": "7000000000001"}],
    }
    state = {"saved": [], "saved_global": [], "edits": [], "source_searches": 0, "overlay_calls": 0}

    monkeypatch.setattr(ops, "collect", lambda url, item_id: 1)
    monkeypatch.setattr(ops, "common_detail", lambda common_id: dict(source_data))
    monkeypatch.setattr(ops, "claim_to_shopee", lambda item_id, common_id: 2)

    def site_data(detail_id, site):
        history = state["saved"] if site == "TW" else state["saved_global"]
        current = history[-1] if history else SNAPSHOT
        options = LOGISTICS if site == "TW" else {}
        return {"siteDetailSimpleData": json.loads(json.dumps(current)), "logisticOptions": options, "ossMd5": "md5"}

    monkeypatch.setattr(ops, "site_data", site_data)
    monkeypatch.setattr(
        ops, "save_site_data",
        lambda detail_id, site, md5, data: state["saved" if site == "TW" else "saved_global"].append(data) or "md5-2",
    )
    monkeypatch.setattr(ops, "category_tree", lambda site: TREE)
    monkeypatch.setattr(ops, "category_attributes", lambda cid, shop: ATTRS)
    monkeypatch.setattr(oss, "put_file", lambda key, path: key)
    monkeypatch.setattr(oss, "signed_url", lambda key, expires_in=0: f"https://oss.test/{key}")
    monkeypatch.setattr(images, "DATA_DIR", tmp_path)
    monkeypatch.setattr("app.config.DATA_DIR", tmp_path)
    monkeypatch.setattr(images, "text_mode", lambda product: "overlay")
    colors = {"main1": "red", "main2": "green", "main3": "blue", "main4": "yellow"}
    monkeypatch.setattr(images, "download", lambda url: _png_bytes(colors[url.rsplit("/", 1)[1].split(".")[0]]))

    class FakeComfy:
        def edit_image(self, prompt, src_paths, *, resolution=1024, out_dir):
            out_dir.mkdir(parents=True, exist_ok=True)
            path = out_dir / f"edit_{len(state['edits'])}.png"
            Image.new("RGB", (resolution, resolution), "white").save(path)
            state["edits"].append((prompt, src_paths[0]))
            return [path]

    monkeypatch.setattr(images, "comfy", lambda: FakeComfy())

    def fake_replace_text(base, boxes, colors, texts, reference=None):
        state["overlay_calls"] += 1
        if state["overlay_calls"] == 2:
            raise overlay.OverlayError("底色太花，抹不干净")
        return base

    monkeypatch.setattr(overlay, "replace_text", fake_replace_text)

    class FakeSource:
        name = "fake"

        def search(self, query):
            state["source_searches"] += 1
            return [
                MarketProduct("shopee", "TW", "mk-1", "純棉枕套 2入", 349.0, monthly_sales=120,
                              shop_location="中國大陸", url="https://shopee.tw/product/1/1", listed_on="2015-09-01"),
                MarketProduct("shopee", "TW", "mk-2", "卡通聯名款", 299.0, monthly_sales=300),
            ]

    monkeypatch.setattr(selection, "SOURCE", FakeSource())

    with session_factory() as s:
        s.add(Shop(miaoshou_shop_id=101, parent_miaoshou_shop_id=202, platform="shopee", site="TW", name="台湾店", status="valid"))
        s.commit()

    app = FastAPI()
    app.include_router(api_routes.router)
    app.include_router(harness_routes.router)

    def override_session():
        s = session_factory()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    app.dependency_overrides[api_routes.get_session] = override_session
    monkeypatch.setattr(harness_routes, "SessionLocal", session_factory)

    return TestClient(app), session_factory, state


def test_queue_filters_external_tasks_and_reports_stage(env):
    client, sf, _ = env
    with sf() as s:
        t_copy = task_service.create_task(s, title="待办文案", type="listing.copy", assignee_role="copywriter", reviewer_role="listing_reviewer")
        t_purchase = task_service.create_task(s, title="确定性采购", type="purchase", assignee_role="purchaser")
        t_review = task_service.create_task(s, title="审核中", type="general", assignee_role="ops_analyst", reviewer_role="listing_reviewer")
        task_service.apply_action(s, t_review, Action.START, "ops_analyst")
        task_service.apply_action(s, t_review, Action.SUBMIT, "ops_analyst")
        t_failed = task_service.create_task(s, title="失败任务", type="listing.copy", assignee_role="copywriter")
        task_service.apply_action(s, t_failed, Action.START, "copywriter")
        task_service.apply_action(s, t_failed, Action.FAIL, "system", "boom")
        s.commit()
        ids = (t_copy.id, t_purchase.id, t_review.id, t_failed.id)

    q = client.get("/api/harness/queue").json()
    assert [i["id"] for i in q] == [ids[0]]
    assert q[0]["stage"] == "ready"

    q_failed = client.get("/api/harness/queue?include_failed=true").json()
    assert [i["id"] for i in q_failed] == [ids[0], ids[3]]
    assert q_failed[1]["stage"] == "failed"


def test_listing_end_to_end_via_harness_with_codex_reviews(env, fake_llm):
    client, sf, state = env

    # 1. 建上架父任务并 prepare（自动入库 + 派生子任务）
    resp = client.post("/api/listings", json={"source_url": "https://detail.1688.com/offer/7000000000001.html"})
    assert resp.status_code == 201
    parent_id = resp.json()["id"]

    prep = client.post(f"/api/harness/tasks/{parent_id}/prepare")
    assert prep.status_code == 200
    body = prep.json()
    assert body["stage"] == "waiting_children"
    copy_id = body["children"]["listing.copy"]["id"]
    images_id = body["children"]["listing.images"]["id"]

    # 队列应准确显示父任务 waiting_children
    queue_map = {item["id"]: item["stage"] for item in client.get("/api/harness/queue").json()}
    assert queue_map[parent_id] == "waiting_children"
    assert queue_map[copy_id] == "ready" and queue_map[images_id] == "ready"

    # 2. 文案：prepare → 非法提交 422 → 合法提交 → 审核通过
    cp = client.post(f"/api/harness/tasks/{copy_id}/prepare").json()
    assert cp["title_max"] == 60 and cp["option_name_max"] == 20
    bad_copy = client.post(f"/api/harness/tasks/{copy_id}/submit", json={**GOOD_COPY, "title": "字" * 65})
    assert bad_copy.status_code == 422 and bad_copy.json()["detail"]["problems"]

    ok_copy = client.post(f"/api/harness/tasks/{copy_id}/submit", json=GOOD_COPY)
    assert ok_copy.status_code == 200 and ok_copy.json()["status"] == "in_review"
    with sf() as s:
        assert engine.step(s, s.get(Task, copy_id), fake_llm([{"verdict": "pass", "comments": "文案合格"}])) is True
    assert client.get(f"/api/harness/tasks/{copy_id}/wait?timeout=0.1").json()["status"] == "done"

    # 3. 图片：prepare 生成 800x800 preview_path
    ip = client.post(f"/api/harness/tasks/{images_id}/prepare").json()
    leaders = ip["leaders"]
    assert len(leaders) == 4  # colorMap 复用 main1
    for lead in leaders:
        assert Image.open(lead["preview_path"]).size == (800, 800)

    # 3a. 提交时 2 张走 overlay（第 2 张触发 OverlayError 自动退回 remove）、1 张 keep、1 张 drop
    decisions = {
        "images": [
            {
                "id": leaders[0]["id"],
                "screen": {"is_product": True, "kind": "卖点图", "has_watermark": True, "watermarks": ["店名"], "captions": ["隐形拉链"]},
                "captions": {"隐形拉链": "隱形拉鍊"},
                "lines": [{"text": "隐形拉链", "box": [0.1, 0.7, 0.9, 0.85], "color": "#FFFFFF"}],
                "mode": "overlay",
            },
            {
                "id": leaders[1]["id"],
                "screen": {"is_product": True, "kind": "卖点图", "has_watermark": False, "watermarks": [], "captions": ["亲肤透气"]},
                "captions": {"亲肤透气": "親膚透氣"},
                "lines": [{"text": "亲肤透气", "box": [0.1, 0.7, 0.9, 0.85], "color": "#FFFFFF"}],
                "mode": "overlay",
            },
            {
                "id": leaders[2]["id"],
                "screen": {"is_product": True, "kind": "场景图", "has_watermark": False, "watermarks": [], "captions": []},
                "action": "keep",
            },
            {
                "id": leaders[3]["id"],
                "screen": {"is_product": False, "kind": "工厂图", "has_watermark": False, "watermarks": [], "captions": []},
            },
        ]
    }
    sub_img = client.post(f"/api/harness/tasks/{images_id}/submit", json=decisions)
    assert sub_img.status_code == 200 and sub_img.json()["status"] == "in_review"
    with sf() as s:
        img0 = s.get(ProductImage, leaders[0]["id"])
        img1 = s.get(ProductImage, leaders[1]["id"])
        assert img0.plan["mode"] == "overlay" and img0.plan["overlay_error"] is None
        assert img1.plan["mode"] == "remove" and img1.plan["overlay_error"]

    # 3b. 质检打回第 1 张（leaders[0]），其余通过
    qc_replies = [
        {"texts": []}, {"same_product": False, "watermark_left": False, "is_product": True, "issues": "边缘变形"},
        {"texts": []}, {"same_product": True, "watermark_left": False, "is_product": True, "issues": ""},
        {"texts": []}, {"same_product": True, "watermark_left": False, "is_product": True, "issues": ""},
    ]
    with sf() as s:
        assert engine.step(s, s.get(Task, images_id), fake_llm(qc_replies)) is True

    waited = client.get(f"/api/harness/tasks/{images_id}/wait?timeout=0.1").json()
    assert waited["done_waiting"] is True and waited["status"] == "in_progress"
    assert [r["id"] for r in waited["rejected_images"]] == [leaders[0]["id"]]

    # 3c. 仅修正被打回的那一张，切到 remove，不重跑其它已通过图
    edits_before = len(state["edits"])
    resub = client.post(f"/api/harness/tasks/{images_id}/submit", json={"images": [{"id": leaders[0]["id"], "mode": "remove"}]})
    assert resub.status_code == 200 and resub.json()["processed"] == 1 and len(state["edits"]) == edits_before + 1

    qc_pass = [{"texts": []}, {"same_product": True, "watermark_left": False, "is_product": True, "issues": ""}]
    with sf() as s:
        assert engine.step(s, s.get(Task, images_id), fake_llm(qc_pass)) is True
    assert client.get(f"/api/harness/tasks/{images_id}/wait?timeout=0.1").json()["status"] == "done"

    # 4. 父任务组装：prepare → categories → attributes → submit → review pass → awaiting_approval
    pp = client.post(f"/api/harness/tasks/{parent_id}/prepare").json()
    assert pp["stage"] == "ready_to_assemble"
    assert pp["top_categories"][0]["cid"] == 1
    assert len(pp["passed_images"]) == 3
    assert all(img["src_path"] and img["out_path"] for img in pp["passed_images"])

    leaves = client.get(f"/api/harness/listings/{parent_id}/categories?top_cids=1").json()["leaves"]
    assert leaves == [{"cid": 111, "path": "家居生活 > 寢具 > 抱枕套"}]

    attrs = client.get(f"/api/harness/listings/{parent_id}/attributes?cid=111").json()["attributes"]
    assert [a["attributeId"] for a in attrs] == [100134, 100942, 100162]
    assert attrs[1]["必填"] is False and attrs[1]["全球必填"] is True and attrs[1]["可自填"] is True

    sub_parent = client.post(
        f"/api/harness/tasks/{parent_id}/submit",
        json={
            "cid": 111,
            "attributes": {
                "100134": {"valueIds": [1823]},
                "100942": {"text": "23 x 9 x 24 cm"},
                "100162": {"valueIds": [501]},
            },
        },
    )
    assert sub_parent.status_code == 200 and sub_parent.json()["status"] == "in_review"
    assert len(state["saved"]) == 1 and len(state["saved_global"]) == 1
    for draft in (state["saved"][0], state["saved_global"][0]):
        assert draft["attributeMaps"]["100942"]["valueList"][0]["valueName"] == "23 x 9 x 24 cm"

    with sf() as s:
        assert engine.step(s, s.get(Task, parent_id), fake_llm([{"verdict": "pass", "comments": "草稿无误"}])) is True
        task = s.get(Task, parent_id)
        product = s.get(Product, task.payload["product_id"])
        assert task.status == Status.AWAITING_APPROVAL.value
        assert product.status == "drafted" and product.listing["cid"] == 111


def test_images_batch_limit_and_reject_all_mains(env):
    client, _, state = env
    parent_id = client.post("/api/listings", json={"source_url": "https://detail.1688.com/offer/7000000000001.html"}).json()["id"]
    images_id = client.post(f"/api/harness/tasks/{parent_id}/prepare").json()["children"]["listing.images"]["id"]
    leaders = client.post(f"/api/harness/tasks/{images_id}/prepare").json()["leaders"]

    # 全部主图 drop 应在调 ComfyUI 前返回 422
    drop_all = [
        {"id": l["id"], "screen": {"is_product": False, "kind": "工厂图"}, "action": "drop"}
        for l in leaders
    ]
    r_bad = client.post(f"/api/harness/tasks/{images_id}/submit", json={"images": drop_all})
    assert r_bad.status_code == 422 and len(state["edits"]) == 0

    # batch_limit=1 逐张推进，不会重复调 ComfyUI
    payload = {
        "images": [
            {"id": leaders[0]["id"], "screen": {"is_product": True, "has_watermark": True, "watermarks": ["a"], "captions": []}, "action": "edit"},
            {"id": leaders[1]["id"], "screen": {"is_product": True, "has_watermark": True, "watermarks": ["b"], "captions": []}, "action": "edit"},
            {"id": leaders[2]["id"], "screen": {"is_product": True, "has_watermark": False, "captions": []}, "action": "keep"},
            {"id": leaders[3]["id"], "screen": {"is_product": False}, "action": "drop"},
        ],
        "batch_limit": 1,
    }
    r1 = client.post(f"/api/harness/tasks/{images_id}/submit", json=payload).json()
    assert r1["submitted"] is False and r1["processed"] == 1 and len(r1["remaining_ids"]) == 2
    assert len(state["edits"]) == 1

    r2 = client.post(f"/api/harness/tasks/{images_id}/submit", json={"images": [], "batch_limit": 1}).json()
    assert r2["submitted"] is False and r2["processed"] == 1 and len(r2["remaining_ids"]) == 1
    assert len(state["edits"]) == 2

    r3 = client.post(f"/api/harness/tasks/{images_id}/submit", json={"images": [], "batch_limit": 1}).json()
    assert r3["submitted"] is True and r3["status"] == "in_review" and r3["processed"] == 1
    assert len(state["edits"]) == 2  # 第 3 张是 keep，不调 ComfyUI


def test_selection_general_and_wait_timeout(env, fake_llm):
    client, sf, state = env

    # 选品：两次 prepare 只调用一次海鹰
    sel_id = client.post("/api/selections", json={"keywords": ["枕套"]}).json()["id"]
    p1 = client.post(f"/api/harness/tasks/{sel_id}/prepare").json()
    p2 = client.post(f"/api/harness/tasks/{sel_id}/prepare").json()
    assert state["source_searches"] == 1 and p1["fresh_count"] == 2 and p2["fresh_count"] == 2

    sub_sel = client.post(
        f"/api/harness/tasks/{sel_id}/submit",
        json={
            "picks": [
                {"id": "mk-1", "reason": "月销 120", "risks": "无", "keywords_1688": "纯棉枕套", "est_weight_g": 200},
                {"id": "fake-id", "reason": "应被过滤"},
            ],
            "summary": "推荐素色款",
        },
    ).json()
    assert sub_sel["submitted"] is True and sub_sel["candidate_count"] == 1
    with sf() as s:
        assert len(s.query(SelectionCandidate).all()) == 1
        assert engine.step(s, s.get(Task, sel_id), fake_llm([{"verdict": "pass", "comments": "ok"}])) is True
        assert s.get(Task, sel_id).status == Status.AWAITING_APPROVAL.value

    # 通用任务 + wait 超时
    with sf() as s:
        gt = task_service.create_task(s, title="巡检", type="general", assignee_role="ops_analyst", reviewer_role="listing_reviewer")
        s.commit()
        gid = gt.id

    assert client.post(f"/api/harness/tasks/{gid}/prepare").json()["stage"] == "ready"
    assert client.post(f"/api/harness/tasks/{gid}/submit", json={"deliverable": "报告正文"}).json()["status"] == "in_review"
    waited = client.get(f"/api/harness/tasks/{gid}/wait?timeout=0.15&poll_interval=0.05").json()
    assert waited["done_waiting"] is False and waited["status"] == "in_review"


@pytest.fixture
def cloud_images(env, monkeypatch, tmp_path):
    from app import config
    settings = config.Settings(browser_backend="muse", app_access_token="image-test")
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr("app.web.auth.get_settings", lambda: settings)
    monkeypatch.setattr(api_routes, "DATA_DIR", tmp_path)
    client, sf, state = env
    parent = client.post("/api/listings", json={"source_url": "https://detail.1688.com/offer/7000000000001.html"}).json()
    task_id = client.post(f"/api/harness/tasks/{parent['id']}/prepare").json()["children"]["listing.images"]["id"]
    url = f"/api/harness/tasks/{task_id}"
    preview = client.post(url + "/prepare").json()
    ids = [lead["id"] for lead in preview["leaders"]]
    decisions = [
        {"id": i, "screen": {"is_product": True, "has_watermark": True, "captions": ["柔软"]},
         "mode": "overlay", "captions": {"柔软": "柔軟"},
         "lines": [{"text": "柔软", "box": [0.1, 0.7, 0.9, 0.85], "color": "#FFFFFF"}]}
        for i in ids[:2]
    ] + [{"id": ids[2], "screen": {"is_product": True}}, {"id": ids[3], "screen": {"is_product": False}}]
    client.headers["x-access-token"] = "image-test"
    return client, sf, state, url, preview, ids, {"images": decisions}


def _square(size=(1024, 1024)):
    buf = io.BytesIO()
    Image.new("RGB", size, "white").save(buf, "PNG")
    return buf.getvalue()


def _return_image(client, url, job, data=None):
    return client.post(f"{url}/images/{job['image_id']}/result",
                       headers={"X-Image-Lease": job["lease"], "X-Image-Version": job["version"]},
                       content=_square() if data is None else data)


def test_cloud_edit_overlay_fallback_and_qc(cloud_images, fake_llm):
    client, sf, state, url, prep, ids, body = cloud_images
    assert prep["image_backend"] == "external"
    assert Image.open(io.BytesIO(client.get(prep["leaders"][0]["preview_url"]).content)).size == (800, 800)
    resp = client.post(url + "/submit", json=body).json()
    assert resp["remaining_ids"] == ids[:2] and not state["edits"]
    assert client.post(url + "/prepare").json()["stage"] == "waiting_images"
    claim = url + "/images/claim?provider=codex"
    first = client.post(claim).json()
    assert first["image_id"] == ids[0] and first["mode"] == "overlay"
    assert client.post(url + "/submit", json=body).json()["remaining_ids"] == ids[:2]
    assert client.post(claim).json() is None
    result = _return_image(client, url, first).json()
    assert result["remaining_ids"] == ids[1:2]
    assert _return_image(client, url, first).status_code == 409
    second = client.post(claim).json()
    assert second["image_id"] == ids[1]
    assert not _return_image(client, url, second).json()["submitted"]
    # 上次提交可能因网络重试而重放，不能把自动去字任务改回失败的叠字计划。
    assert client.post(url + "/submit", json=body).json()["remaining_ids"] == ids[1:2]
    retry = client.post(url + "/images/claim?provider=agy").json()
    assert retry["mode"] == "remove" and retry["version"] != second["version"]
    assert "Remove all overlaid" in retry["prompt"]
    assert _return_image(client, url, second).status_code == 409
    assert _return_image(client, url, retry).json()["status"] == "in_review"
    assert _return_image(client, url, retry).status_code == 409 and not state["edits"]
    with sf() as s:
        a, b, keep, drop = [s.get(ProductImage, i) for i in ids]
        assert a.status == b.status == "ready" and a.action == b.action == "edit"
        assert a.plan["expected"] == ["柔軟"] and b.plan["expected"] == []
        assert b.plan["provider"] == "agy" and b.plan["overlay_error"]
        assert Image.open(a.out_path).size == (800, 800) and a.out_path != a.src_path
        assert s.get(ProductImage, prep["leaders"][0]["duplicate_ids"][0]).out_path == a.out_path
        assert keep.status == "passed" and drop.status == "dropped"
        assert engine.step(s, s.get(Task, prep["task_id"]), fake_llm([
            {"texts": []}, {"same_product": False, "issues": "变形"},
            {"texts": []}, {"same_product": True}]))
    assert client.post(url + "/submit", json={"images": [{"id": ids[0], "action": "keep"}]}).status_code == 422
    after = client.post(url + "/submit", json={"images": [{"id": ids[0], "mode": "remove"}]}).json()
    assert after["remaining_ids"] == ids[:1]
    job = client.post(claim).json()
    assert _return_image(client, url, first).status_code == 409
    assert _return_image(client, url, job).json()["status"] == "in_review"
    with sf() as s:
        task = s.get(Task, prep["task_id"])
        assert engine.step(s, task, fake_llm([{"texts": []}, {"same_product": True}]))
        assert task.status == "done"


def test_cloud_upload_checks_identity_size_and_retry(cloud_images, monkeypatch):
    client, sf, state, url, prep, ids, body = cloud_images
    client.post(url + "/submit", json=body)
    claim = url + "/images/claim?provider=agy"
    assert client.post(claim, headers={"x-access-token": ""}).status_code == 401
    job = client.post(claim).json()
    assert _return_image(client, url, {**job, "image_id": ids[1]}).status_code == 409
    assert _return_image(client, url, {**job, "lease": "wrong"}).status_code == 409
    assert _return_image(client, url, {**job, "version": "old"}).status_code == 409
    assert _return_image(client, url, job, b"not an image").status_code == 422
    assert _return_image(client, url, job, _square((799, 799))).status_code == 422
    assert _return_image(client, url, job, _square((800, 801))).status_code == 422
    assert _return_image(client, url, job, b"X" * (16 * 1024**2 + 1)).status_code == 413
    assert client.post(claim).json() is None
    monkeypatch.setattr("time.time", lambda: job["deadline"] + 1)
    assert _return_image(client, url, job).status_code == 409
    again = client.post(claim).json()
    assert again["lease"] != job["lease"]
    assert client.post(f"{url}/images/{ids[0]}/release", headers={
        "X-Image-Lease": again["lease"], "X-Image-Version": again["version"]}).is_success
    assert _return_image(client, url, again).status_code == 409
    assert client.post(claim).json()["image_id"] == ids[0] and not state["edits"]


def test_cloud_keep_cannot_bypass_review(cloud_images):
    client, sf, state, url, prep, ids, body = cloud_images
    body["images"][0]["action"] = "keep"
    assert client.post(url + "/submit", json=body).status_code == 422
    assert not state["edits"]


def test_cloud_pending_cannot_skip_delivery_or_qc(cloud_images):
    client, sf, state, url, prep, ids, body = cloud_images
    assert client.post(url + "/submit", json=body).is_success
    action = f"/api/tasks/{prep['task_id']}/actions"
    assert client.post(action, json={"action": "submit"}).status_code == 409
    for _ in ids[:3]:
        job = client.post(url + "/images/claim?provider=codex").json()
        result = _return_image(client, url, job).json()
    assert result["submitted"]
    assert client.post(action, json={"action": "review_pass"}).status_code == 409


def test_cloud_change_plan_revokes_old_job(cloud_images):
    client, sf, state, url, prep, ids, body = cloud_images
    assert client.post(url + "/submit", json=body).is_success
    claim = url + "/images/claim?provider=codex"
    original = client.post(claim).json()
    assert client.post(url + "/submit", json={"images": [{"id": ids[0], "mode": "remove"}]}).is_success
    assert _return_image(client, url, original).status_code == 409
    assert not state["edits"]


def test_cloud_dropping_then_restoring_edit_does_not_make_it_clean(cloud_images):
    client, sf, state, url, prep, ids, body = cloud_images
    assert client.post(url + "/submit", json=body).is_success
    assert client.post(url + "/submit", json={"images": [{"id": ids[0], "action": "drop"}]}).is_success
    keep = {"id": ids[0], "screen": {"is_product": True}, "action": "keep"}
    assert client.post(url + "/submit", json={"images": [keep]}).status_code == 422


def test_cloud_keep_drop_only(cloud_images):
    client, sf, state, url, prep, ids, body = cloud_images
    for item in body["images"][:2]:
        item["action"] = "drop"
    assert client.post(url + "/submit", json=body).json()["status"] == "in_review"
    assert not state["edits"]


def test_cloud_pending_jobs_require_image_reviewer(cloud_images):
    client, sf, state, url, prep, ids, body = cloud_images
    with sf() as s:
        task = s.get(Task, prep["task_id"])
        task.reviewer_role = None
        s.commit()
    assert client.post(url + "/submit", json=body).status_code == 409


def test_cloud_internal_designer_waits_for_file(cloud_images, fake_llm):
    client, sf, state, url, prep, ids, body = cloud_images
    screens = [{"is_product": True, "has_watermark": True}] + [{"is_product": True}] * 3
    with sf() as s:
        task = s.get(Task, prep["task_id"])
        assert images.execute_images(s, task, fake_llm(screens)) is False
        assert images.execute_images(s, task, fake_llm([])) is False
        assert task.status == "in_progress" and not state["edits"]
    job = client.post(url + "/images/claim?provider=agy").json()
    assert _return_image(client, url, job).json()["status"] == "in_review"
