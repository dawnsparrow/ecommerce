"""图上文字的核对（纯函数）。

实测发现：把目标文字告诉看图模型，它会照着目标“读”出正确的字而漏掉错字。
所以质检时让模型盲抄，再由这里的代码与目标逐字比对。
"""
from __future__ import annotations

import re
import unicodedata

_KEEP = re.compile(r"[^0-9a-z㐀-鿿]")
_CJK = re.compile(r"[㐀-鿿]")


def normalize(text: str) -> str:
    """去掉空白和标点、统一全半角和大小写，只留汉字、字母、数字。"""
    return _KEEP.sub("", unicodedata.normalize("NFKC", text or "").lower())


def check_texts(
    transcribed: list[str],
    expected: list[str],
    forbidden: list[str],
    allowed: list[str] | None = None,
    strict_leftover: bool = True,
) -> list[str]:
    """返回问题列表，空列表表示通过。

    transcribed: 模型从成品图上盲抄的文字
    expected:    成品图上必须逐字出现的文字（本地化后的卖点）
    forbidden:   不允许再出现的文字（原图的水印、简体卖点）
    allowed:     允许保留的文字（印在商品本身上的字）
    strict_leftover: 是否把“计划之外的文字”算作问题
    """
    seen = normalize("".join(transcribed))
    problems = []
    for text in expected:
        if normalize(text) and normalize(text) not in seen:
            problems.append(f"应有文字「{text}」没有逐字出现（图上实际为：{'、'.join(transcribed) or '无文字'}）")
    for text in forbidden:
        target = normalize(text)
        if len(target) >= 2 and target in seen:
            problems.append(f"残留了应去掉的文字「{text}」")
    leftover = seen
    for text in sorted(list(expected) + list(allowed or []), key=lambda t: -len(normalize(t))):
        if normalize(text):
            leftover = leftover.replace(normalize(text), "")
    if strict_leftover and len(_CJK.findall(leftover)) >= 2 and not problems:
        problems.append(f"图上有计划之外的文字：{leftover[:40]}")
    return problems
