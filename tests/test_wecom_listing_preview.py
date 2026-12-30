import asyncio
import base64
import hashlib
from types import SimpleNamespace

from PIL import Image

from app.models import Product, ProductImage
from app.notify import wecom_bot
from app.notify.wecom_approvals import ApprovalFlow
from app.tasks import service
from app.tasks.state import OWNER, Action


class Connection:
    def __init__(self):
        self.messages = []
        self.parts = []
        self.fail_image = True

    async def send_message(self, chat_id, body):
        assert chat_id == "approval-group"
        if body["msgtype"] == "image" and self.fail_image:
            return {"errcode": 42}
        self.messages.append(body)
        return {"errcode": 0}

    async def reply(self, frame, body, cmd):
        self.parts.append((cmd, body))
        result = {"upload_id": "upload-id"} if cmd.endswith("_init") else {"media_id": "image-id"}
        return {"errcode": 0, "body": result}


def test_listing_draft_and_images_are_delivered_before_card_and_resume_after_failure(
    session, session_factory, tmp_path, monkeypatch,
):
    import app.notify.wecom_bot as bot

    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    monkeypatch.setattr("app.config.DATA_DIR", tmp_path)
    main_image = tmp_path / "main.jpg"
    Image.new("RGB", (30, 30), "orange").save(main_image)
    product = Product(source_item_id="123456", source_url="https://detail.1688.com/offer/123456.html",
                      source_data={"colorMap": {"白色": {}}})
    product.images = [
        ProductImage(src_url="source", out_path=str(main_image), status="passed"),
        ProductImage(src_url="source", out_path=str(main_image), status="passed", role="color", color_name="橘色"),
        ProductImage(src_url="bad", out_path=str(tmp_path / "rejected.jpg"), status="rejected"),
    ]
    session.add(product)
    session.flush()
    task = service.create_task(session, title="上架待审", type="listing", assignee_role="designer",
                               requires_owner_approval=True, payload={"product_id": product.id})
    service.save_artifact(session, task, created_by="designer", content="旧版商品资料")
    draft = "【标题】新版商品\n【售价】NT$299\n【描述】" + "材质说明" * 360
    service.save_artifact(session, task, created_by="designer", content=draft)
    service.apply_action(session, task, Action.START, OWNER)
    service.apply_action(session, task, Action.SUBMIT, OWNER)
    session.commit()

    settings = SimpleNamespace(wecom_bot_id="bot", wecom_bot_secret="secret", wecom_bot_chat_id="approval-group",
                               wecom_bot_approver_ids="owner", public_base_url="")
    client = Connection()
    asyncio.run(wecom_bot.publish_pending(client, ApprovalFlow(settings, session_factory)))
    assert len(client.messages) >= 2
    assert {msg["msgtype"] for msg in client.messages} == {"markdown"}
    client.fail_image = False
    asyncio.run(wecom_bot.publish_pending(client, ApprovalFlow(settings, session_factory)))
    asyncio.run(wecom_bot.publish_pending(client, ApprovalFlow(settings, session_factory)))

    assert [msg["msgtype"] for msg in client.messages][-2:] == ["image", "template_card"]
    assert sum(msg["msgtype"] == "image" for msg in client.messages) == 1
    card = client.messages[-1]["template_card"]
    chunks = [msg["markdown"]["content"] for msg in client.messages[:-2]]
    assert all(card["task_id"] in part and "第 2 版" in part for part in chunks)
    combined = "".join(part.split("\n\n", 1)[1] for part in chunks)
    assert "【标题】新版商品\n\n【售价】NT$299\n\n【描述】" in combined
    assert "材质说明" * 360 in combined and "旧版商品资料" not in combined and "橘色" in combined
    assert "白色" in combined
    assert all(len(part.encode()) <= 4096 for part in chunks)
    init, chunk, finish = client.parts[-3:]
    assert init[0] == "aibot_upload_media_init" and init[1]["type"] == "image"
    image = base64.b64decode(chunk[1]["base64_data"], validate=True)
    assert init[1]["md5"] == hashlib.md5(image).hexdigest()
    assert chunk[1]["chunk_index"] == 0 and finish[1]["upload_id"] == "upload-id"


def test_wecom_preview_formats_sku_cards_legacy_table_and_line_breaks(session):
    from app import pricing
    from app.listing import assemble
    from app.notify.wecom_listing_preview import draft_parts, format_wecom_markdown

    legacy = "\n".join([
        "【属性】材质：塑料",
        "【图片】主图 3 张，颜色图 2 张。",
        "",
        "【规格与定价】（TWD）",
        "规格 | 货价(元) | 重量(克) | 售价 | 每单成本 | 其中藏价 | 平台费用 | 利润 | 利润率",
        "小號星空灰（1入） | 1.82 | 150 | 126 | 70.67 | 25.0 | 29.61 | 25.72（约 5.25 元）| 20.4%",
        "大號星空灰（1入） | 5.46 | 300 | 157 | 88.5 | 25.0 | 36.9 | 31.6（约 6.45 元）| 20.1%",
        "",
        "【描述】",
        "【商品特色】",
        "・靜電除毛刷設計",
        "・現代簡約星空灰外型",
    ])
    formatted = format_wecom_markdown(legacy)
    assert "【属性】材质：塑料\n\n【图片】主图 3 张，颜色图 2 张。" in formatted
    assert "**1. 小號星空灰（1入）**\n- 售价：**NT$126**｜利润：**25.72（约 5.25 元）**｜利润率：**20.4%**" in formatted
    assert "- 成本拆解：货价 ¥1.82｜重 150g｜每单成本 70.67（含藏价 25.0）｜平台费 29.61" in formatted
    assert "**2. 大號星空灰（1入）**\n- 售价：**NT$157**｜利润：**31.6（约 6.45 元）**｜利润率：**20.1%**" in formatted
    assert "【商品特色】\n- 靜電除毛刷設計\n- 現代簡約星空灰外型" in formatted

    # 验证新版 assemble.summary() 经 draft_parts() 输出的分段和卡片结构完整
    costs = pricing.load_costs("shopee_tw")
    sku_map = {
        ";小号;": {"originPrice": 1.82, "weight": 0.15},
        ";大号;": {"originPrice": 5.46, "weight": 0.30},
    }
    quotes = assemble.price_skus(sku_map, costs, "general")
    copy_data = {
        "title": "靜電除毛刷",
        "description": "日常清理衣物毛髮。\n・小巧便攜\n・重複使用",
        "color_names": {"小号": "小號星空灰", "大号": "大號星空灰"},
        "size_names": {},
    }
    catalog = {"category_path": "居家生活 > 清潔用品", "cid": 1001, "attribute_notes": ["材質：塑膠"]}
    draft = assemble.summary("除毛刷", copy_data, catalog, sku_map, quotes, {"main": 3, "color": 2, "dropped": 1}, "TWD")
    task = service.create_task(session, title="除毛刷上架", type="listing", assignee_role="listing_specialist", requires_owner_approval=True)
    service.save_artifact(session, task, created_by="listing_specialist", content=draft)
    parts = draft_parts(session, task, "99-0123456789abcdef")
    assert len(parts) == 1
    assert parts[0].startswith("**上架草稿 · 第 1 版 · #99-0123456789abcdef** (1/1)\n\n【货源】除毛刷")
    assert "**1. 小號星空灰**\n- 售价：**NT$" in parts[0]
    assert "**2. 大號星空灰**\n- 售价：**NT$" in parts[0]
    assert "日常清理衣物毛髮。\n- 小巧便攜\n- 重複使用" in parts[0]
