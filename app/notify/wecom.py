"""企业微信群机器人提醒：每个平台一个群。没配置 Webhook 时只写日志，不报错。"""
from __future__ import annotations

import base64
import hashlib
import logging
from collections.abc import Iterator
from io import BytesIO
from urllib.parse import urlsplit

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

from app.config import get_settings

log = logging.getLogger(__name__)
MAX_TEXT_BYTES = 2048
MAX_IMAGE_BYTES = 2 * 1024 * 1024
PRODUCT_IMAGE_DOMAINS = ("alicdn.com", "chengji-inc.com", "shopee.tw", "shopeemobile.com", "down-tw.img.susercontent.com")


def webhook_for(platform: str | None) -> str:
    """按平台选群。不区分平台的提醒发到 Shopee 群；某个平台没单独配置时用另一个群兜底。"""
    s = get_settings()
    if platform == "tiktok":
        return s.wecom_webhook_tiktok or s.wecom_webhook_shopee
    return s.wecom_webhook_shopee or s.wecom_webhook_tiktok


def send_text(text: str, platform: str | None = None) -> bool:
    url = webhook_for(platform)
    if not url:
        log.info("提醒（未配置企业微信）：%s", text)
        return False
    return _send(url, {"msgtype": "text", "text": {"content": text}})


def _send(url: str, payload: dict) -> bool:
    try:
        resp = httpx.post(url, json=payload, timeout=10)
        ok = resp.status_code == 200 and resp.json().get("errcode") == 0
        if not ok:
            log.warning("企业微信提醒发送失败：%s %s", resp.status_code, resp.text[:200])
        return ok
    except Exception as exc:  # 提醒失败不能影响任务流转
        log.warning("企业微信提醒发送异常：%s", type(exc).__name__)
        return False


def text_chunks(text: str, limit: int) -> Iterator[str]:
    """按 UTF-8 字节拆分企微消息，优先沿换行拆分。"""
    if limit < 4:
        raise ValueError("消息字节上限至少要能容纳一个 UTF-8 字符")
    remaining = text.encode("utf-8")
    while len(remaining) > limit:
        end = remaining.rfind(b"\n", 0, limit) + 1
        if end <= 1:
            chunk = remaining[:limit].decode("utf-8", errors="ignore")
            end = len(chunk.encode("utf-8"))
        yield remaining[:end].decode("utf-8")
        remaining = remaining[end:]
    if remaining:
        yield remaining.decode("utf-8")


def _product_image(url: str, label: str) -> bytes | None:
    # 订单图片来自平台 CDN。不要向订单数据里出现的其他地址发起请求。
    if url.startswith("//"):
        url = "https:" + url
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if parsed.scheme not in {"http", "https"} or not any(
        host == domain or host.endswith("." + domain) for domain in PRODUCT_IMAGE_DOMAINS
    ):
        return None
    if parsed.scheme == "http":
        url = parsed._replace(scheme="https").geturl()

    data = BytesIO()
    with httpx.stream("GET", url, timeout=5, follow_redirects=False, headers={
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://detail.1688.com/" if host.endswith(".alicdn.com") else f"https://{host}/",
    }) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            if data.tell() + len(chunk) > 8 * 1024 * 1024:
                return None
            data.write(chunk)

    with Image.open(data) as original:
        if original.width * original.height > 25_000_000:
            return None
        original.thumbnail((1200, 1200))
        photo = ImageOps.exif_transpose(original).convert("RGBA")
    font = ImageFont.load_default(size=22)
    canvas = Image.new("RGB", (max(photo.width, int(font.getlength(label)) + 24), photo.height + 36), "white")
    canvas.paste(photo, ((canvas.width - photo.width) // 2, 36), photo)
    ImageDraw.Draw(canvas).text((12, 6), label, font=font, fill="black")
    output = BytesIO()
    canvas.save(output, "JPEG", quality=87)
    return output.getvalue() if output.tell() <= MAX_IMAGE_BYTES else None


def send_product_image(sources: tuple[tuple[str, str], ...], label: str, platform: str | None = None) -> bool:
    """发带订单号和商品序号的图片，按顺序尝试图片来源。"""
    webhook = webhook_for(platform)
    if not webhook:
        return False
    for url, source in dict.fromkeys(sources):
        try:
            image = _product_image(url, f"{label} / {source}")
            if image:
                return _send(webhook, {"msgtype": "image", "image": {
                    "base64": base64.b64encode(image).decode("ascii"),
                    "md5": hashlib.md5(image, usedforsecurity=False).hexdigest(),
                }})
        except Exception as exc:  # 图片素材和解码器故障不能影响采购状态入库。
            log.info("商品图处理失败（%s）：%s", label, type(exc).__name__)
    return False
