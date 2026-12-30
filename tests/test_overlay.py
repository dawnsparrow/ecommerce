"""代码写字：用合成图验证定位、抹字、写字，以及不可靠时拒绝处理。"""
import json
import random

import pytest
from PIL import Image, ImageDraw, ImageFont

from app.listing import images, overlay, pipeline
from app.models import Product, Task
from app.tasks.state import Status
from tests.test_listing import RouterLLM, run_until_idle, world  # noqa: F401  复用整条流水线的假环境

try:
    FONT = overlay.font_path()
except overlay.OverlayError:
    pytest.skip("本机没有繁体中文字体", allow_module_level=True)

WHITE = (255, 255, 255)
BANNER = (150, 148, 142)


def banner_image(noisy_banner=False):
    """800×800：上半是偏白的场景，底部一条灰色底条，上面两行白色简体字。返回 (图, 两行文字的真实边界)。"""
    image = Image.new("RGB", (800, 800), (236, 233, 226))
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 680, 800, 800], fill=BANNER)
    if noisy_banner:
        rng = random.Random(1)
        for _ in range(60000):
            x, y = rng.randrange(800), rng.randrange(680, 800)
            draw.point((x, y), fill=tuple(rng.randrange(256) for _ in range(3)))
    font = ImageFont.truetype(FONT, 34)
    truth = []
    for text, y in (("侧面双道手工压线", 696), ("高品质隐形拉链", 742)):
        draw.text((170, y), text, font=font, fill=WHITE)
        truth.append(draw.textbbox((170, y), text, font=font))
    return image, truth


# 看图模型给的位置：横向起点大致对，纵向整体偏上半行，宽度偏短
ROUGH = [(0.21, 0.845, 0.45, 0.885), (0.21, 0.90, 0.44, 0.94)]


def test_lines_are_located_despite_rough_boxes_and_bright_background_above():
    image, truth = banner_image()
    lines = overlay.locate_lines(image, ROUGH, [WHITE, WHITE])
    for line, (left, top, right, bottom) in zip(lines, truth):
        assert abs(line.left - left) <= 3 and abs(line.top - top) <= 3
        assert abs(line.bottom - bottom) <= 3 and abs(line.right - right) <= 4  # 右边界不受模型给的宽度限制


def test_old_text_is_erased_and_new_text_is_drawn_in_place():
    image, truth = banner_image()
    result = overlay.replace_text(image, ROUGH, [WHITE, WHITE], ["側邊雙車線工藝", ""])
    pixels = result.load()

    def white_count(box):
        return sum(1 for x in range(box[0], box[2]) for y in range(box[1], box[3]) if sum(pixels[x, y]) > 700)

    first, second = truth
    assert white_count(first) > 300  # 第一行写上了新字
    assert white_count(second) == 0  # 第二行目标为空：只抹掉，不写
    x, y = second[0] + 40, (second[1] + second[3]) // 2
    assert all(abs(a - b) <= 6 for a, b in zip(pixels[x, y], BANNER))  # 抹掉的地方是底条的颜色
    assert result.getpixel((400, 300)) == image.getpixel((400, 300))  # 其他地方不动


def test_position_comes_from_the_original_when_the_model_already_erased_a_line():
    reference, truth = banner_image()
    base = reference.copy()
    ImageDraw.Draw(base).rectangle([0, truth[1][1] - 4, 800, truth[1][3] + 4], fill=BANNER)  # 模型顺手擦掉了第二行
    result = overlay.replace_text(base, ROUGH, [WHITE, WHITE], ["側邊雙車線工藝", "質感隱形拉鍊"], reference=reference)
    pixels = result.load()
    second = truth[1]
    drawn = sum(1 for x in range(second[0], second[2]) for y in range(second[1], second[3]) if sum(pixels[x, y]) > 700)
    assert drawn > 300  # 第二行照样写在原来的位置
    with pytest.raises(overlay.OverlayError):
        overlay.replace_text(base.resize((400, 400)), ROUGH, [WHITE, WHITE], ["甲", "乙"], reference=reference)


def test_refuses_when_background_is_too_busy_or_text_cannot_be_found():
    noisy, _ = banner_image(noisy_banner=True)
    with pytest.raises(overlay.OverlayError):
        overlay.replace_text(noisy, ROUGH, [WHITE, WHITE], ["甲", "乙"])
    blank = Image.new("RGB", (800, 800), BANNER)
    with pytest.raises(overlay.OverlayError):
        overlay.locate_lines(blank, ROUGH, [WHITE, WHITE])
    with pytest.raises(overlay.OverlayError):
        overlay.parse_color("white")


class OverlayLLM(RouterLLM):
    def chat(self, messages, *, json_mode=False):
        content = messages[-1]["content"]
        text = content if isinstance(content, str) else content[0]["text"]
        if "每一行文字在图上的位置" in text:
            return json.dumps({"lines": [{"text": "高品质隐形拉链", "box": [0.21, 0.9, 0.5, 0.94], "color": "#ffffff"}]}, ensure_ascii=False)
        if "逐字抄录" in text:
            return json.dumps({"texts": []})
        return super().chat(messages, json_mode=json_mode)


def test_pipeline_falls_back_to_no_text_when_overlay_fails(world, session_factory, monkeypatch):  # noqa: F811
    monkeypatch.setattr(images, "text_mode", lambda product: "overlay")
    with session_factory() as s:
        parent_id = pipeline.create_listing(s, "https://detail.1688.com/offer/7000000000001.html").id
        s.commit()
    run_until_idle(OverlayLLM(), session_factory)  # 假出图返回纯白图，上面找不到文字，代码写字必然失败
    with session_factory() as s:
        assert s.get(Task, parent_id).status == Status.AWAITING_APPROVAL
        edited = next(i for i in s.get(Product, 1).images if i.action == "edit")
        assert edited.status == "passed" and edited.plan["mode"] == "remove" and edited.plan["expected"] == []
        assert "行文字" in edited.plan["overlay_error"]
    assert len(world["edits"]) == 2
    assert "Keep the caption text" in world["edits"][0] and "Remove all overlaid caption" in world["edits"][1]


def test_pipeline_draws_text_when_overlay_succeeds(world, session_factory, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(images, "text_mode", lambda product: "overlay")
    base, _ = banner_image()

    class BannerComfy:
        def edit_image(self, prompt, paths, *, resolution, out_dir):
            out_dir.mkdir(parents=True, exist_ok=True)
            base.save(out_dir / "base.png")
            return [out_dir / "base.png"]

    monkeypatch.setattr(images, "comfy", lambda: BannerComfy())

    def banner_bytes(url):
        import io

        buffer = io.BytesIO()
        (base if url.endswith("main1.jpg") else Image.new("RGB", (64, 64), "green" if "main2" in url else "blue")).save(buffer, "PNG")
        return buffer.getvalue()

    monkeypatch.setattr(images, "download", banner_bytes)

    class TwoLineLLM(OverlayLLM):
        def chat(self, messages, *, json_mode=False):
            content = messages[-1]["content"]
            text = content if isinstance(content, str) else content[0]["text"]
            if "每一行文字在图上的位置" in text:
                return json.dumps({"lines": [{"text": "高品质隐形拉链", "box": list(ROUGH[1]), "color": "#ffffff"}]}, ensure_ascii=False)
            if "逐字抄录" in text:  # 即使看图模型把写上去的字读错，也不应打回（字是代码写的）
                return json.dumps({"texts": ["質感隱影拉鍊"]}, ensure_ascii=False)
            return super().chat(messages, json_mode=json_mode)

    with session_factory() as s:
        parent_id = pipeline.create_listing(s, "https://detail.1688.com/offer/7000000000001.html").id
        s.commit()
    run_until_idle(TwoLineLLM(), session_factory)
    with session_factory() as s:
        assert s.get(Task, parent_id).status == Status.AWAITING_APPROVAL
        edited = next(i for i in s.get(Product, 1).images if i.action == "edit")
        assert (edited.plan["mode"], edited.plan["expected"], edited.plan["attempts"]) == ("overlay", ["質感隱形拉鍊"], 1)
        assert Image.open(edited.out_path).size == (800, 800)
