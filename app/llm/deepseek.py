"""DeepSeek 调用层（OpenAI 兼容接口）：文本对话、JSON 输出、看图。"""
from __future__ import annotations

import base64
import json
import mimetypes
import time
from pathlib import Path
from typing import Protocol

import httpx

from app.config import get_settings


class LLMError(Exception):
    pass


class ChatModel(Protocol):
    def chat(self, messages: list[dict], *, json_mode: bool = False) -> str: ...


def image_block(path: str | Path) -> dict:
    """把本地图片变成对话里的图片块（base64 内联，不需要先传图床）。"""
    path = Path(path)
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    b64 = base64.b64encode(path.read_bytes()).decode()
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}


class DeepSeek:
    def __init__(self, model: str | None = None, *, retries: int = 2, timeout: float = 180):
        s = get_settings()
        self.model = model or s.deepseek_text_model
        self.vision_model = s.deepseek_vision_model
        self.retries = retries
        self._http = httpx.Client(
            base_url=s.deepseek_base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {s.deepseek_api_key}"},
            timeout=timeout,
        )

    def chat(self, messages: list[dict], *, json_mode: bool = False, model: str | None = None) -> str:
        body: dict = {"model": model or self.model, "messages": messages}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        last_error = ""
        for attempt in range(self.retries + 1):
            try:
                resp = self._http.post("/chat/completions", json=body)
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                if resp.status_code == 200:
                    content = resp.json()["choices"][0]["message"].get("content") or ""
                    if content.strip():
                        return content
                    last_error = "模型返回空内容"
                else:
                    last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
                    if resp.status_code in (400, 401, 402, 403, 404, 422):
                        break  # 重试也没用
            if attempt < self.retries:
                time.sleep(2 * (attempt + 1))
        raise LLMError(f"DeepSeek 调用失败：{last_error}")

    def chat_json(self, messages: list[dict], *, model: str | None = None) -> dict:
        text = self.chat(messages, json_mode=True, model=model)
        return parse_json(text)

    def vision(self, prompt: str, image_paths: list[str | Path], *, json_mode: bool = False) -> str:
        content = [{"type": "text", "text": prompt}] + [image_block(p) for p in image_paths]
        return self.chat([{"role": "user", "content": content}], json_mode=json_mode, model=self.vision_model)


def parse_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    try:
        data = json.loads(text)
    except ValueError:
        # 有的模型会在 JSON 前后多说几句：取第一个 { 到最后一个 } 再试一次
        start, end = text.find("{"), text.rfind("}")
        try:
            data = json.loads(text[start : end + 1]) if 0 <= start < end else None
        except ValueError:
            data = None
        if data is None:
            raise LLMError(f"模型输出不是合法 JSON：{text[:200]}") from None
    if not isinstance(data, dict):
        raise LLMError(f"模型输出不是 JSON 对象：{text[:200]}")
    return data
