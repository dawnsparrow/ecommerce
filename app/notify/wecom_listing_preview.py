"""把审批材料拆成企微可直接查看的文本和成品图。"""
from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app import pricing
from app.listing.assemble import format_price, listing_images
from app.models import Product, Task
from app.notify.wecom import text_chunks
from app.tasks import service

MARKDOWN_BYTES = 3500
COPY_TASKS = {"copywriting", "listing.copy"}
_LEGACY_PRICING_HEADER = "规格 | 货价(元) | 重量(克) | 售价 | 每单成本 | 其中藏价 | 平台费用 | 利润 | 利润率"
_PRICING_HEADING_RE = re.compile(r"【规格与定价】(?:（([^）]+)）)?")
_LIST_ITEM_RE = re.compile(r"^(?:[-*]\s+|\d+\.\s+)")


def _convert_legacy_pricing_table(text: str) -> str:
    """把旧版 9 列横表转换成适合手机竖屏阅读的分规格卡片。"""
    src = text.splitlines()
    out: list[str] = []
    currency = ""
    i = 0
    while i < len(src):
        line = src[i]
        if match := _PRICING_HEADING_RE.search(line):
            currency = (match.group(1) or "").strip()
        if line.strip() == _LEGACY_PRICING_HEADER:
            idx = 1
            j = i + 1
            converted: list[str] = []
            while j < len(src) and src[j].strip():
                cols = [c.strip() for c in src[j].split("|")]
                if len(cols) != 9:
                    break
                name, goods_cny, weight_g, price, cost, hidden, fees, profit, margin = cols
                converted += [
                    "",
                    f"**{idx}. {name}**",
                    f"- 售价：**{format_price(price, currency)}**｜利润：**{profit}**｜利润率：**{margin}**",
                    f"- 成本拆解：货价 ¥{goods_cny}｜重 {weight_g}g｜每单成本 {cost}（含藏价 {hidden}）｜平台费 {fees}",
                ]
                idx += 1
                j += 1
            if converted:
                out.extend(converted)
                i = j
                continue
        out.append(line)
        i += 1
    return "\n".join(out)


def format_wecom_markdown(text: str) -> str:
    """适配企微 Markdown 渲染：转换旧版定价横表与全角圆点，并避免单换行被折叠成空格。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    converted = _convert_legacy_pricing_table(normalized)
    raw_lines = []
    for line in converted.splitlines():
        line = line.rstrip()
        stripped = line.lstrip()
        if stripped.startswith(("・", "•")):
            line = "- " + stripped[1:].lstrip()
        raw_lines.append(line)

    out: list[str] = []
    for line in raw_lines:
        if not line.strip():
            if out and out[-1] != "":
                out.append("")
            continue
        if out and out[-1] != "" and not _LIST_ITEM_RE.match(line):
            out.append("")
        out.append(line)
    while out and out[0] == "":
        out.pop(0)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out)


@dataclass(frozen=True)
class DraftImage:
    path: str
    label: str


def draft_parts(session: Session, task: Task, card_id: str) -> list[str | DraftImage]:
    artifact = service.latest_artifact(session, task)
    output = (artifact.content or "").strip() if artifact else ""
    if task.type == "listing" and not artifact and not task.payload.get("product_id"):
        return []
    if task.type not in COPY_TASKS and task.type != "listing" and not output and not task.description:
        return []

    paths: dict[str, list[str]] = {}
    product = None
    if task.type == "listing" or task.type in COPY_TASKS:
        if product_id := task.payload.get("product_id"):
            product = session.get(Product, product_id)
    if product and task.type == "listing":
        known = {image.id: image.out_path for image in product.images}
        recorded = (artifact.data.get("images") or {}).get("draft_image_ids") if artifact else None
        if recorded is None:
            site = pricing.load_site(f"{product.platform}_{product.site.lower()}")
            mains, colors = listing_images(product, int(site.get("max_images", 9)))
            recorded = {"main": [i.id for i in mains], "color": {name: i.id for name, i in colors.items()}}
        for i, image_id in enumerate(recorded["main"], start=1):
            paths.setdefault(known.get(image_id) or f"missing-{image_id}", []).append(f"主图 {i}")
        for name, image_id in recorded["color"].items():
            paths.setdefault(known.get(image_id) or f"missing-{image_id}", []).append(f"颜色图 {name}")

    pictures = [DraftImage(path, " / ".join(labels)) for path, labels in paths.items()]
    if task.type in COPY_TASKS:
        source_title = ((product.source_title if product else "") or task.payload.get("货源标题")
                        or task.payload.get("source_title") or task.payload.get("原始标题"))
        text = f"【货源原标题】{source_title or '任务未提供'}"
        if name := task.payload.get("品名"):
            text += f"\n【参考品名】{name}"
        if task.type == "copywriting":
            text += f"\n\n【改后标题】\n{output or '尚无文案交付物'}"
        else:
            text += f"\n\n【改后文案】\n{output or '尚无文案交付物'}"
        heading = "文案审批材料"
    elif task.type == "listing":
        text = output or "当前任务没有已保存的上架草稿，请先核对任务记录。"
        heading = "上架草稿"
    else:
        text = "\n\n".join(part for part in (task.description, output) if part and part.strip())
        heading = f"审批材料 · {task.title[:80]}"
    if pictures:
        labels = "\n".join(f"{number}. {image.label}" for number, image in enumerate(pictures, start=1))
        text += f"\n\n【成品图发送顺序】\n{labels}"

    # 给每一段和审批卡片加同一个编号，方便在群里找回这一版。
    text = format_wecom_markdown(text)
    version = f" · 第 {artifact.version} 版" if artifact else ""
    prefix = f"**{heading}{version} · #{card_id}**"
    limit = MARKDOWN_BYTES - len(prefix.encode("utf-8")) - 32
    chunks = list(text_chunks(text, limit))
    return [
        *(f"{prefix} ({i}/{len(chunks)})\n\n{chunk}" for i, chunk in enumerate(chunks, start=1)),
        *pictures,
    ]
