import base64
import hashlib
from contextlib import nullcontext
from io import BytesIO

import httpx
from PIL import Image

from app.notify import wecom


def test_product_image_uses_fallback_and_sends_valid_wecom_image(monkeypatch):
    source = "https://cbu01.alicdn.com/img/sku.webp"
    fallback = "https://down-tw.img.susercontent.com/file/product"
    webhook = "https://webhook.example.invalid/cgi-bin/webhook/send?key=test"
    image = BytesIO()
    Image.new("RGB", (1600, 800), "red").save(image, format="WEBP")

    def stream(method, url, **kwargs):
        request = httpx.Request(method, url)
        response = httpx.Response(404, request=request) if url == source else httpx.Response(
            200, content=image.getvalue(), request=request,
        )
        return nullcontext(response)

    sent = []

    def post(url, *, json, timeout):
        sent.append((url, json))
        return httpx.Response(200, json={"errcode": 0})

    monkeypatch.setattr(wecom, "webhook_for", lambda platform: webhook)
    monkeypatch.setattr(wecom.httpx, "stream", stream)
    monkeypatch.setattr(wecom.httpx, "post", post)

    assert wecom.send_product_image(((source, "1688"), (fallback, "Shopee")), "SN / 1", "shopee")
    [(url, payload)] = sent
    assert url == webhook and payload["msgtype"] == "image"
    content = base64.b64decode(payload["image"]["base64"], validate=True)
    assert payload["image"]["md5"] == hashlib.md5(content).hexdigest()
    assert len(content) <= 2 * 1024 * 1024
    with Image.open(BytesIO(content)) as converted:
        assert converted.format == "JPEG"
        assert converted.getpixel((100, 100))[0] > 240


def test_text_chunks_preserve_utf8_and_use_byte_limit():
    text = "规格：" + "蓝" * 700 + "\n后续规格"
    chunks = list(wecom.text_chunks(text, 2000))
    assert len(chunks) == 2
    assert all(len(chunk.encode("utf-8")) <= 2000 for chunk in chunks)
    assert "".join(chunks) == text
