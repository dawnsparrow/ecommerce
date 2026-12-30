"""买家客服的消息通道（预留，暂不实现）。

启用客服时要做三件事：
    1. 实现一个 MessageChannel（妙手没有买家聊天接口，需要另找通道，例如卖家中心网页）；
    2. 在 app/agents/roles.py 里把 customer_service 角色设为启用；
    3. 注册任务类型（例如 support.reply）：收到买家消息生成任务，客服角色起草回复，
       涉及退款、赔偿、改地址的回复由老板批准后再发出。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class BuyerMessage:
    conversation_id: str
    buyer_name: str
    text: str
    sent_at: datetime
    order_sn: str = ""
    image_urls: tuple[str, ...] = ()


class MessageChannel(Protocol):
    platform: str

    def fetch_new(self, since: datetime) -> list[BuyerMessage]:
        """取 since 之后买家发来的新消息。"""

    def send(self, conversation_id: str, text: str) -> None:
        """回复买家。"""
