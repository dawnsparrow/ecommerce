"""妙手 ERP 开放平台客户端。接入前核对妙手开放平台的接口文档。

签名：HmacSHA256(secret, secret + path + timestamp + appKey + bodyJson + secret) 的小写 hex。
注意：参与签名的 body 字符串必须与实际发送的字节完全一致。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time

import httpx

from app.config import get_settings

BASE_URL = "https://openapi-erp.91miaoshou.com"
RATE_LIMIT_CODE = "accountApiQpsRateLimit"
RATE_LIMIT_KEYWORDS = ("请求太频繁",)
MAX_RATE_LIMIT_RETRIES = 3


def _is_retryable_rate_limit(payload: dict) -> bool:
    if payload.get("result") == "success":
        return False
    code = str(payload.get("code") or "")
    if code.endswith("RateLimit") and not code.endswith("QpdRateLimit"):
        return True
    text = f"{payload.get('reason') or ''} {payload.get('message') or ''}"
    return any(keyword in text for keyword in RATE_LIMIT_KEYWORDS)


class MiaoshouError(Exception):
    def __init__(self, path: str, code: str, reason: str):
        super().__init__(f"妙手接口 {path} 失败：[{code}] {reason}")
        self.path, self.code, self.reason = path, code, reason


def make_sign(app_secret: str, path: str, timestamp: str | int, app_key: str, body_json: str = "") -> str:
    content = f"{app_secret}{path}{timestamp}{app_key}{body_json}{app_secret}"
    return hmac.new(app_secret.encode(), content.encode(), hashlib.sha256).hexdigest()


class MiaoshouClient:
    def __init__(self, app_key: str | None = None, app_secret: str | None = None, sub_account_id: str | None = None):
        s = get_settings()
        self.app_key = app_key or s.miaoshou_app_key
        self.app_secret = app_secret or s.miaoshou_app_secret
        self.sub_account_id = sub_account_id if sub_account_id is not None else s.miaoshou_sub_account_id
        self._http = httpx.Client(base_url=BASE_URL, timeout=30)

    def call(self, path: str, body: dict | None = None, *, _attempt: int = 0) -> dict:
        """POST 调用，返回响应里的 data；业务失败抛 MiaoshouError。"""
        body_json = json.dumps(body or {}, ensure_ascii=False, separators=(",", ":"))
        ts = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "x-app-key": self.app_key,
            "x-timestamp": ts,
            "x-sign": make_sign(self.app_secret, path, ts, self.app_key, body_json),
        }
        if self.sub_account_id:
            headers["x-sub-account-id"] = self.sub_account_id
        resp = self._http.post(path, content=body_json.encode(), headers=headers)
        try:
            payload = resp.json()
        except ValueError:
            raise MiaoshouError(path, str(resp.status_code), resp.text[:300]) from None
        if _is_retryable_rate_limit(payload) and _attempt < MAX_RATE_LIMIT_RETRIES:
            time.sleep(2.0 * (_attempt + 1))  # 妙手网关/业务层短期限流，稍等重签名再发
            return self.call(path, body, _attempt=_attempt + 1)
        if resp.status_code != 200 or payload.get("result") != "success":
            reason = payload.get("reason") or payload.get("message") or resp.text[:300]
            raise MiaoshouError(path, str(payload.get("code", resp.status_code)), str(reason))
        return payload.get("data") or {}

    # ---- 店铺 ----
    def get_shop_list(self, platform: str, site: str, page_no: int = 1, page_size: int = 100) -> list[dict]:
        """platform/site 取值见文档 api-446814596，例如 ("shopee", "TW")、("tiktok", "MY")。

        返回项里的 gmtExpire（授权到期时间）会自动续期，不代表授权即将失效。
        """
        data = self.call(
            "/open/v1/product/shop/shop/get_shop_list",
            {"platform": platform, "site": site, "pageNo": page_no, "pageSize": page_size},
        )
        return data.get("shopList") or []
