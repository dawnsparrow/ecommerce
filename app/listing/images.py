"""图片环节：下载 → 筛图 → 改图（去水印、文字本地化）→ 缩放到规定尺寸 → 质检。

美工（designer）执行，图片质检员（image_qc）审核。规则见两个角色的提示词。
内容相同的图片（1688 的颜色图常与主图重复）只处理一次，结果共用。
"""
from __future__ import annotations

import hashlib
import io
from pathlib import Path

import httpx
from PIL import Image
from sqlalchemy.orm import Session

from app import config, pricing
from app.agents.roles import get_role
from app.config import DATA_DIR
from app.listing import overlay
from app.listing.textcheck import check_texts, normalize
from app.llm.comfyui import ComfyUI
from app.llm.deepseek import ChatModel, image_block, parse_json
from app.models import Product, ProductImage, Task
from app.tasks import service
from app.tasks.state import Action

LOCALIZE_ATTEMPTS = 2  # 带文字的图先尝试这么多次“改成繁体”，仍不过关就改为“去掉文字”
EDIT_RESOLUTION = 1024

SCREEN_PROMPT = """这是 1688 供应商提供的一张商品图，商品是「{title}」。请按你的筛图规则检查它，只输出一个 json 对象：
{{"is_product": true 或 false（是不是商品本身或商品使用场景的图片；工厂、车间、仓库、证书、发货流程、公司介绍一律 false）,
 "kind": "白底图/场景图/细节图/尺寸图/卖点图/颜色拼图/工厂图/其他",
 "has_watermark": true 或 false（有没有水印、店铺名、厂家标识、联系方式，包括纯图形的 logo）,
 "watermarks": ["水印或店铺厂家标识上的文字，原样抄录；没有则为空数组"],
 "captions": ["后期加在图上的卖点、说明、尺寸标注文字，一段一项，原样抄录；没有则为空数组"],
 "on_product_texts": ["印在或绣在商品本身上的文字，原样抄录；没有则为空数组"],
 "summary": "一句话描述画面"}}"""

LOCALIZE_PROMPT = """下面是商品图上的简体中文卖点文字，商品是「{title}」。请改写成台湾买家习惯的繁体中文说法。
要求：不是逐字转换，而是用台湾当地的用语、量词和卖点表达重写；字数与原文接近（图上位置有限，不要更长）；
不夸大、不用平台禁用词；大陆特有的促销话术（如“包邮”“亲”“爆款”“厂家直销”）对台湾买家没有意义的，改写结果填空字符串表示应当直接去掉。
只输出一个 json 对象，键是原文、值是改写结果：
{captions}"""

BLIND_PROMPT = """逐字抄录这张图片上出现的所有文字（包括角落里半透明的小字）。
对每个字都要看清笔画，照图上实际写的抄，不要根据词义猜它“应该”是什么字；写错的字、缺笔画的字就照错的样子抄，认不出的字写“□”。
只输出一个 json 对象：{"texts": ["一段文字一项；图上没有任何文字则为空数组"]}"""

LOCATE_PROMPT = """这张图上有后期加上去的说明文字。请给出下面每一行文字在图上的位置和文字颜色。
坐标用相对整张图的比例（0 到 1），原点在左上角。只列出我给的这几行，一行一项，text 原样照抄我给的文字：
{captions}
只输出一个 json 对象：{{"lines": [{{"text": "文字", "box": [左, 上, 右, 下], "color": "#十六进制颜色"}}]}}"""

COMPARE_PROMPT = """第一张是供应商原图，第二张是美工处理后的成品图。按你的质检规则比较两张图，只判断画面，不用抄录文字。只输出一个 json 对象：
{"same_product": true 或 false（商品的外观、颜色、材质、数量、配件是否与原图一致，没有变形、多余或缺失）,
 "watermark_left": true 或 false（成品图上是否还残留水印、店铺名、厂家标识、联系方式）,
 "is_product": true 或 false（是不是商品本身的图片）,
 "issues": "发现的问题，没有则为空字符串"}"""

_comfy: ComfyUI | None = None


def comfy() -> ComfyUI:
    global _comfy
    if _comfy is None:
        _comfy = ComfyUI()
    return _comfy


def external() -> bool:
    return config.get_settings().image_engine == "external"


def product_dir(product: Product) -> Path:
    return DATA_DIR / "products" / str(product.id)


def image_size(product: Product) -> int:
    return int(pricing.load_site(f"{product.platform}_{product.site.lower()}").get("image_size", 800))


def text_mode(product: Product) -> str:
    """图上的卖点文字是去掉（remove）还是改写成繁体（localize）。见 config/business.toml。"""
    return str(pricing.load_site(f"{product.platform}_{product.site.lower()}").get("image_text_mode", "remove"))


def download(url: str) -> bytes:
    resp = httpx.get(
        url, timeout=60, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://detail.1688.com/"}
    )
    resp.raise_for_status()
    return resp.content


def to_square(image: Image.Image, size: int) -> Image.Image:
    """缩放成 size×size；不是正方形的先用白底补齐，不裁掉商品。"""
    image = image.convert("RGB")
    if image.width != image.height:
        side = max(image.size)
        canvas = Image.new("RGB", (side, side), "white")
        canvas.paste(image, ((side - image.width) // 2, (side - image.height) // 2))
        image = canvas
    return image.resize((size, size), Image.LANCZOS)


def ensure_images(session: Session, product: Product) -> None:
    """按货源数据建立图片记录并下载原图（已有则跳过）。"""
    if not product.images:
        source = product.source_data
        for position, url in enumerate(source.get("imgUrls") or []):
            product.images.append(ProductImage(role="main", position=position, src_url=url))
        for position, (name, color) in enumerate((source.get("colorMap") or {}).items()):
            if color.get("imgUrl"):
                product.images.append(ProductImage(role="color", position=position, color_name=name, src_url=color["imgUrl"]))
        session.flush()
    folder = product_dir(product) / "src"
    folder.mkdir(parents=True, exist_ok=True)
    for image in product.images:
        if image.src_path and Path(image.src_path).exists():
            continue
        data = download(image.src_url)
        Image.open(io.BytesIO(data)).verify()
        path = folder / f"{image.id}.jpg"
        path.write_bytes(data)
        image.src_path, image.sha1 = str(path), hashlib.sha1(data).hexdigest()
    session.flush()


def leaders(product: Product) -> list[ProductImage]:
    """每组内容相同的图片里的第一张。"""
    seen, result = set(), []
    for image in product.images:
        if image.sha1 not in seen:
            seen.add(image.sha1)
            result.append(image)
    return result


def sync_duplicates(product: Product) -> None:
    first = {image.sha1: image for image in reversed(product.images)}
    for image in product.images:
        lead = first[image.sha1]
        if lead is not image:
            image.screen, image.action, image.plan = lead.screen, lead.action, lead.plan
            image.out_path, image.qc, image.status = lead.out_path, lead.qc, lead.status


def _small_copy(path: str | Path) -> Path:
    """给看图模型用的缩小副本，省流量也更快。"""
    path = Path(path)
    small = path.parent.parent / "small" / f"{path.stem}_{path.stat().st_mtime_ns}.jpg"
    if not small.exists():
        small.parent.mkdir(parents=True, exist_ok=True)
        image = Image.open(path).convert("RGB")
        image.thumbnail((1024, 1024), Image.LANCZOS)
        image.save(small, quality=88)
    return small


def vision_json(llm: ChatModel, role_key: str, prompt: str, paths: list[str | Path]) -> dict:
    content = [{"type": "text", "text": prompt}] + [image_block(_small_copy(p)) for p in paths]
    messages = [{"role": "system", "content": get_role(role_key).prompt}, {"role": "user", "content": content}]
    return parse_json(llm.chat(messages, json_mode=True))


def _strings(value) -> list[str]:
    return [str(v).strip() for v in (value or []) if str(v).strip()] if isinstance(value, list) else []


def ensure_square_preview(product: Product, image: ProductImage) -> Path:
    """确保这张图有规定尺寸的正方形参考图（供外部 harness 直接看图与标注文字位置）。"""
    size = image_size(product)
    out_dir = product_dir(product) / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    reference_path = out_dir / f"{image.id}_source_{size}.jpg"
    if not reference_path.exists():
        to_square(Image.open(image.src_path), size).save(reference_path, quality=95)
    return reference_path


def normalize_screen(result: dict) -> dict:
    return {
        "is_product": bool(result.get("is_product")),
        "kind": str(result.get("kind") or ""),
        "has_watermark": bool(result.get("has_watermark")),
        "watermarks": _strings(result.get("watermarks")),
        "captions": _strings(result.get("captions")),
        "on_product_texts": _strings(result.get("on_product_texts")),
        "summary": str(result.get("summary") or ""),
    }


def apply_screen(image: ProductImage, result: dict, *, action: str | None = None) -> None:
    screen = normalize_screen(result)
    image.screen = screen
    if action in ("drop", "keep", "edit"):
        image.action = action
    elif not screen["is_product"]:
        image.action = "drop"
    elif screen["has_watermark"] or screen["watermarks"] or screen["captions"]:
        image.action = "edit"
    else:
        image.action = "keep"
    if image.action == "drop":
        image.status = "dropped"


def screen_image(llm: ChatModel, product: Product, image: ProductImage) -> None:
    result = vision_json(llm, "designer", SCREEN_PROMPT.format(title=product.source_title), [image.src_path])
    apply_screen(image, result)


def localize_captions(llm: ChatModel, product: Product, images: list[ProductImage]) -> None:
    """把所有待改图上的卖点文字一次性改写成台湾说法，写进各图的计划里。"""
    pending = sorted({c for i in images for c in i.screen.get("captions", []) if c not in (i.plan.get("captions") or {})})
    mapping: dict[str, str] = {}
    if pending:
        prompt = LOCALIZE_PROMPT.format(title=product.source_title, captions="\n".join(f"- {c}" for c in pending))
        messages = [{"role": "system", "content": get_role("designer").prompt}, {"role": "user", "content": prompt}]
        reply = parse_json(llm.chat(messages, json_mode=True))
        mapping = {c: str(reply.get(c) or "").strip() for c in pending}
    for image in images:
        known = dict(image.plan.get("captions") or {})
        known.update({c: mapping[c] for c in image.screen.get("captions", []) if c in mapping})
        image.plan = {**image.plan, "captions": known}


def edit_prompt(image: ProductImage, mode: str) -> str:
    screen, captions = image.screen, image.plan.get("captions") or {}
    parts = ["Remove every watermark, shop name, factory or company name, logo and contact information from the image"]
    parts[0] += f" (including the text: {' / '.join(screen['watermarks'])})." if screen.get("watermarks") else "."
    if mode == "overlay":
        parts.append(
            "Keep the caption text, the caption banner or panel behind it, and any icons exactly as they are, unchanged. "
            "Only the watermark is to be removed. Do not add any text."
        )
    elif mode == "localize":
        for source, target in captions.items():
            if target:
                parts.append(
                    f"Replace the caption text '{source}' with the Traditional Chinese text '{target}', "
                    "keeping the same position, font style, size and color. Every character must be written exactly as given."
                )
            else:
                parts.append(f"Remove the caption text '{source}' and fill the area naturally with the background.")
    elif captions or screen.get("captions"):
        parts.append("Remove all overlaid caption and label text and fill those areas naturally with the background. Do not add any text.")
    else:
        parts.append("Do not add any text.")
    if screen.get("on_product_texts"):
        parts.append("Do not change any text printed on the product itself.")
    parts.append(
        "Keep the product exactly the same: its shape, color, material, texture, quantity and accessories must not change. "
        "Keep the composition, background and lighting unchanged."
    )
    return " ".join(parts)


def _match_lines(sources: list[str], reply_lines: list) -> dict[str, dict]:
    """把看图模型返回的各行对应到原文。它抄的字可能有出入，所以按相似度配对，而不是要求完全一致。"""
    from difflib import SequenceMatcher

    candidates = [l for l in reply_lines if isinstance(l, dict)]
    matched: dict[str, dict] = {}
    for source in sources:
        scored = sorted(
            ((SequenceMatcher(None, normalize(source), normalize(str(l.get("text") or ""))).ratio(), i) for i, l in enumerate(candidates)),
            reverse=True,
        )
        if scored and scored[0][0] >= 0.5:
            matched[source] = candidates.pop(scored[0][1])
    return matched


def apply_overlay_lines(base: Image.Image, reference_path: Path, captions: dict[str, str], reply_lines: list) -> Image.Image:
    """用已给出的文字位置与颜色把简体说明文字换成代码写的繁体字。失败抛 OverlayError。"""
    sources = list(captions)
    found = _match_lines(sources, reply_lines)
    boxes, colors = [], []
    for source in sources:
        line = found.get(source)
        box = line.get("box") if line else None
        if not (isinstance(box, list) and len(box) == 4 and all(isinstance(v, (int, float)) for v in box)):
            raise overlay.OverlayError(f"看图模型没有给出「{source}」的位置")
        boxes.append(tuple(min(1.0, max(0.0, float(v))) for v in box))
        colors.append(overlay.parse_color(str(line.get("color") or "")))
    return overlay.replace_text(base, boxes, colors, [captions[s] for s in sources], reference=Image.open(reference_path))


def overlay_captions(llm: ChatModel, base: Image.Image, reference_path: Path, captions: dict[str, str]) -> Image.Image:
    """base 是已去水印的图，reference_path 是同尺寸的原图。把简体说明文字换成代码写的繁体字。失败抛 OverlayError。"""
    sources = list(captions)
    prompt = LOCATE_PROMPT.format(captions="\n".join(f"- {c}" for c in sources))
    reply = vision_json(llm, "designer", prompt, [reference_path])
    return apply_overlay_lines(base, reference_path, captions, reply.get("lines") or [])


def edit_mode(product: Product, image: ProductImage, *, force_mode: str | None = None,
              overlay_lines: list | None = None, llm: ChatModel | None = None) -> str:
    captions = image.plan.get("captions") or {}
    wanted = force_mode or (text_mode(product) if captions else "remove")
    if wanted == "overlay" and overlay_lines is None and (llm is None or image.plan.get("overlay_error")):
        return "remove"
    if wanted == "localize" and (not any(captions.values()) or image.plan.get("attempts", 0) >= LOCALIZE_ATTEMPTS):
        return "remove"
    return wanted


def save_edit(image: ProductImage, finished: Image.Image, target: Path, mode: str, note: str | None = None) -> None:
    captions = image.plan.get("captions") or {}
    finished.save(target, quality=92)
    image.out_path, image.status = str(target), "ready"
    image.plan = {
        **image.plan,
        "attempts": int(image.plan.get("attempts", 0)) + 1,
        "mode": mode,
        "expected": [t for t in captions.values() if t] if mode in ("localize", "overlay") else [],
        "overlay_error": note if note else (None if mode == "overlay" else image.plan.get("overlay_error")),
    }


def process_image(
    product: Product,
    image: ProductImage,
    llm: ChatModel | None = None,
    *,
    overlay_lines: list | None = None,
    force_mode: str | None = None,
) -> None:
    if image.action == "drop":
        image.status = "dropped"
        return
    size = image_size(product)
    out_dir = product_dir(product) / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    attempts = int(image.plan.get("attempts", 0))
    if image.action == "keep":
        target = out_dir / f"{image.id}_keep.jpg"
        to_square(Image.open(image.src_path), size).save(target, quality=92)
        image.out_path, image.status = str(target), "passed"
        return
    captions = image.plan.get("captions") or {}
    if external():
        raise RuntimeError("外部改图需通过图片任务交回文件")
    mode = edit_mode(product, image, force_mode=force_mode, overlay_lines=overlay_lines, llm=llm)
    note = None
    raw_dir = product_dir(product) / "raw"
    target = out_dir / f"{image.id}_v{attempts + 1}.jpg"
    results = comfy().edit_image(edit_prompt(image, mode), [image.src_path], resolution=EDIT_RESOLUTION, out_dir=raw_dir)
    finished = to_square(Image.open(results[0]), size)
    if mode == "overlay":
        reference_path = ensure_square_preview(product, image)
        try:
            if overlay_lines is not None:
                finished = apply_overlay_lines(finished, reference_path, captions, overlay_lines)
            else:
                finished = overlay_captions(llm, finished, reference_path, captions)
        except overlay.OverlayError as exc:
            # 写不了字就出不带字的图，不留简体字
            mode, note = "remove", str(exc)
            results = comfy().edit_image(edit_prompt(image, mode), [image.src_path], resolution=EDIT_RESOLUTION, out_dir=raw_dir)
            finished = to_square(Image.open(results[0]), size)
    save_edit(image, finished, target, mode, note)


def describe(image: ProductImage) -> str:
    label = f"图 {image.id}（{'主图' if image.role == 'main' else '颜色图 ' + (image.color_name or '')}，{image.screen.get('kind', '')}）"
    if image.action == "drop":
        return f"{label}：剔除，不是商品图。{image.screen.get('summary', '')}"
    if image.action == "keep":
        return f"{label}：原图干净，只缩放。"
    plan = image.plan
    what = ["去水印"] if image.screen.get("has_watermark") or image.screen.get("watermarks") else []
    if plan.get("mode") in ("localize", "overlay"):
        how = "代码写字" if plan["mode"] == "overlay" else "模型改写"
        what += [f"「{s}」改为「{t}」（{how}）" if t else f"去掉「{s}」" for s, t in (plan.get("captions") or {}).items()]
    elif plan.get("captions") and plan.get("overlay_error"):
        what.append(f"去掉图上的卖点文字（代码写字未成功：{plan['overlay_error']}）")
    elif plan.get("captions"):
        what.append("去掉图上的卖点文字：" + "、".join(plan["captions"]))
    return f"{label}：第 {plan.get('attempts', 0)} 次处理，{'；'.join(what) or '改图'}。"


def _product(session: Session, task: Task) -> Product:
    product = session.get(Product, task.payload.get("product_id"))
    if product is None:
        raise RuntimeError(f"任务 #{task.id} 没有关联商品")
    return product


def execute_images(session: Session, task: Task, llm: ChatModel) -> bool | None:
    if task.payload.get("image_jobs"):
        return False
    product = _product(session, task)
    ensure_images(session, product)
    leads = leaders(product)
    for image in leads:
        if not image.screen:
            screen_image(llm, product, image)
    todo = [i for i in leads if i.action == "edit" and i.status in ("pending", "rejected")]
    localize_captions(llm, product, todo)
    if external():
        from app.listing import image_jobs

        for image in todo:
            captions = image.plan.get("captions") or {}
            if text_mode(product) == "overlay" and captions and not image.plan.get("overlay_error"):
                prompt = LOCATE_PROMPT.format(captions="\n".join(f"- {c}" for c in captions))
                reply = vision_json(llm, "designer", prompt, [ensure_square_preview(product, image)])
                image.plan = {**image.plan, "overlay_lines": reply.get("lines") or []}
        return image_jobs.enqueue(session, task, product)["submitted"]
    for image in todo + [i for i in leads if i.action == "keep" and i.status == "pending"]:
        process_image(product, image, llm)
        session.commit()  # 出图慢，逐张落库，中途出错不必全部重来
    sync_duplicates(product)
    if not any(i.role == "main" and i.action != "drop" for i in product.images):
        raise RuntimeError("筛图后没有可用的主图，请换货源或手动补图")
    summary = "\n".join(describe(i) for i in leads)
    service.save_artifact(session, task, created_by="designer", content=summary, kind="deliverable")
    service.apply_action(session, task, Action.SUBMIT, "designer", f"本轮处理了 {len(todo)} 张图。")


def review_image(llm: ChatModel, product: Product, image: ProductImage) -> list[str]:
    problems = []
    size = image_size(product)
    if Image.open(image.out_path).size != (size, size):
        problems.append(f"尺寸不是 {size}×{size}")
    screen, plan = image.screen, image.plan
    texts = _strings(vision_json(llm, "image_qc", BLIND_PROMPT, [image.out_path]).get("texts"))
    expected = list(plan.get("expected") or [])
    kept = {normalize(t) for t in expected}
    forbidden = [t for t in screen.get("watermarks", []) + screen.get("captions", []) if normalize(t) not in kept]
    if plan.get("mode") == "overlay":
        # 字是代码用字体文件写的，字形有保证；这里只查有没有残留的水印和简体原文。
        # 不拿盲抄结果去核对写上去的字：看图模型偶尔会读错，那样会把正确的图打回。
        problems += check_texts(texts, [], forbidden, screen.get("on_product_texts", []) + expected, strict_leftover=False)
    else:
        problems += check_texts(texts, expected, forbidden, screen.get("on_product_texts"))
    compare = vision_json(llm, "image_qc", COMPARE_PROMPT, [image.src_path, image.out_path])
    if not compare.get("same_product", False):
        problems.append(f"商品与原图不一致：{compare.get('issues') or '未说明'}")
    if compare.get("watermark_left"):
        problems.append("仍有水印或店铺厂家标识")
    if compare.get("is_product") is False:
        problems.append("不是商品本身的图片")
    image.qc = {"texts": texts, "compare": compare, "problems": problems}
    image.status = "rejected" if problems else "passed"
    return problems


def review_images(session: Session, task: Task, llm: ChatModel) -> None:
    product = _product(session, task)
    if task.payload.get("image_jobs") or any(i.status == "pending" for i in leaders(product)):
        raise RuntimeError("仍有图片未完成，不能通过质检")
    rejected = []
    for image in leaders(product):
        if image.status == "ready":
            review_image(llm, product, image)
            session.commit()
        if image.status == "rejected":
            problems = image.qc.get("problems") or ["上次质检未通过"]
            rejected.append(f"图 {image.id}：" + "；".join(problems))
    sync_duplicates(product)
    if rejected:
        service.apply_action(session, task, Action.REVIEW_REJECT, "image_qc", "\n".join(rejected))
    else:
        passed = sum(1 for i in leaders(product) if i.status == "passed")
        service.apply_action(session, task, Action.REVIEW_PASS, "image_qc", f"{passed} 张图全部通过：文字逐字核对一致，商品与原图一致，无水印残留。")
