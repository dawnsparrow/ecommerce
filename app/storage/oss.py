"""阿里云 OSS 图床。Bucket 是私有读，对外用带签名的限时链接。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import mimetypes
import time
from email.utils import formatdate
from pathlib import Path
from urllib.parse import quote

import httpx

from app.config import get_settings


class OssError(Exception):
    pass


def _host() -> str:
    s = get_settings()
    endpoint = s.oss_endpoint.replace("https://", "").replace("http://", "").strip("/")
    return f"{s.oss_bucket}.{endpoint}"


def _sign(string_to_sign: str) -> str:
    secret = get_settings().oss_access_key_secret
    return base64.b64encode(hmac.new(secret.encode(), string_to_sign.encode(), hashlib.sha1).digest()).decode()


def _request(method: str, key: str, data: bytes | None = None, content_type: str = "") -> httpx.Response:
    s = get_settings()
    date = formatdate(usegmt=True)
    signature = _sign(f"{method}\n\n{content_type}\n{date}\n/{s.oss_bucket}/{key}")
    headers = {"Date": date, "Authorization": f"OSS {s.oss_access_key_id}:{signature}"}
    if content_type:
        headers["Content-Type"] = content_type
    resp = httpx.request(method, f"https://{_host()}/{quote(key)}", content=data, headers=headers, timeout=60)
    if resp.status_code >= 300:
        raise OssError(f"OSS {method} {key} 失败：{resp.status_code} {resp.text[:300]}")
    return resp


def put_bytes(key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    _request("PUT", key, data, content_type)
    return key


def put_file(key: str, path: str | Path) -> str:
    path = Path(path)
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return put_bytes(key, path.read_bytes(), content_type)


def delete(key: str) -> None:
    _request("DELETE", key)


def key_from_url(url: str) -> str | None:
    """如果链接指向我们的 Bucket，返回对象的 key，否则返回 None。"""
    from urllib.parse import unquote, urlsplit

    parts = urlsplit(url or "")
    return unquote(parts.path.lstrip("/")) if parts.netloc == _host() and parts.path.strip("/") else None


def signed_url(key: str, expires_in: int = 7 * 86400) -> str:
    """生成限时可读链接（默认 7 天），供妙手/平台拉取图片。"""
    s = get_settings()
    expires = int(time.time()) + expires_in
    signature = _sign(f"GET\n\n\n{expires}\n/{s.oss_bucket}/{key}")
    return (
        f"https://{_host()}/{quote(key)}?OSSAccessKeyId={quote(s.oss_access_key_id)}"
        f"&Expires={expires}&Signature={quote(signature, safe='')}"
    )
