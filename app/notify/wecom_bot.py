"""企微智能机器人的 WebSocket 收发。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from aibot import WSClient, WSClientOptions
from PIL import Image

from app.config import DATA_DIR, Settings
from app.notify.wecom import MAX_IMAGE_BYTES
from app.notify.wecom_approvals import ApprovalFlow
from app.notify.wecom_listing_preview import DraftImage

log = logging.getLogger(__name__)
CARD_CHECK_INTERVAL = 20
RECONNECT_INTERVAL = 15
AUTH_TIMEOUT = 12
UPLOAD_CHUNK_BYTES = 512 * 1024


def _safe_error(exc: Exception) -> str:
    text = str(exc)
    if text.startswith(("Reply ack error:", "Reply ack timeout")):
        return f"{type(exc).__name__}: {text[:200]}"
    return type(exc).__name__


def _load_draft_image(path: str) -> tuple[bytes, str] | None:
    if not path:
        return None
    try:
        source = Path(path).resolve()
        if not source.is_relative_to(DATA_DIR.resolve()) or not source.is_file():
            return None
        with Image.open(source) as image:
            if image.format in {"JPEG", "PNG"} and source.stat().st_size <= MAX_IMAGE_BYTES:
                return source.read_bytes(), "jpg" if image.format == "JPEG" else "png"
            image.thumbnail((1200, 1200))
            output = BytesIO()
            image.convert("RGB").save(output, "JPEG", quality=88)
            return (output.getvalue(), "jpg") if output.tell() <= MAX_IMAGE_BYTES else None
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


async def _upload_image(client: WSClient, data: bytes, filename: str) -> str:
    async def request(step: str, body: dict) -> dict:
        cmd = f"aibot_upload_media_{step}"
        ack = await client.reply({"headers": {"req_id": f"{cmd}_{uuid4().hex}"}}, body, cmd)
        if ack.get("errcode") != 0:
            raise RuntimeError("企微图片上传未确认")
        return ack.get("body") or {}

    chunks = [data[i:i + UPLOAD_CHUNK_BYTES] for i in range(0, len(data), UPLOAD_CHUNK_BYTES)]
    init = await request("init", {
        "type": "image", "filename": filename, "total_size": len(data), "total_chunks": len(chunks),
        "md5": hashlib.md5(data, usedforsecurity=False).hexdigest(),
    })
    upload_id = init["upload_id"]
    for index, part in enumerate(chunks):
        await request("chunk", {
            "upload_id": upload_id, "chunk_index": index, "base64_data": base64.b64encode(part).decode("ascii"),
        })
    finished = await request("finish", {"upload_id": upload_id})
    return finished["media_id"]


async def _publish_preview(client: WSClient, flow: ApprovalFlow, card_id: str) -> bool:
    preview = await asyncio.to_thread(flow.preview, card_id)
    if preview is None:
        return False
    start, parts = preview
    for index, part in enumerate(parts[start:], start=start):
        body = {"chat_type": 2, "msgtype": "markdown"}
        if isinstance(part, DraftImage):
            source = await asyncio.to_thread(_load_draft_image, part.path)
            if source is None:
                body["markdown"] = {"content": f"上架草稿 #{card_id} · {part.label}暂不可用。"}
            else:
                data, extension = source
                media_id = await _upload_image(client, data, f"listing-{card_id}-{index + 1}.{extension}")
                body.update(msgtype="image", image={"media_id": media_id})
        else:
            body["markdown"] = {"content": part}
        ack = await client.send_message(flow.chat_id, body)
        if ack.get("errcode") != 0 or not await asyncio.to_thread(flow.record_delivery, card_id, index + 1):
            return False
    return True


async def publish_pending(client: WSClient, flow: ApprovalFlow) -> None:
    for card_id, content in await asyncio.to_thread(flow.pending_receipts):
        try:
            ack = await client.send_message(flow.chat_id, {
                "chat_type": 2, "msgtype": "markdown", "markdown": {"content": content},
            })
            if ack.get("errcode") == 0:
                await asyncio.to_thread(flow.mark_receipt_sent, card_id)
            else:
                log.warning("企微未确认审批结果送达，错误码 %s", ack.get("errcode"))
        except Exception as exc:
            log.warning("企微审批结果送达失败，稍后重试（%s）", type(exc).__name__)

    for card in await asyncio.to_thread(flow.pending_cards):
        try:
            if not await _publish_preview(client, flow, card["task_id"]):
                continue
            ack = await client.send_message(flow.chat_id, {
                "chat_type": 2, "msgtype": "template_card", "template_card": card,
            })
            if ack.get("errcode") != 0:
                log.warning("企微未确认审批卡片送达，错误码 %s", ack.get("errcode"))
                continue
            await asyncio.to_thread(flow.record_delivery, card["task_id"])
        except Exception as exc:
            log.warning("企微审批消息送达失败，稍后重试（%s）", type(exc).__name__)


async def handle_callback(client: WSClient, flow: ApprovalFlow, frame: dict) -> None:
    result = None
    try:
        result = await asyncio.to_thread(flow.handle, frame)
        if result and result.card is not None:
            await client.update_template_card(frame, result.card, list(result.userids))
        elif result and result.text:
            await client.reply_stream(frame, uuid4().hex, result.text, True)
    except Exception as exc:
        log.warning("企微审批回调处理失败（%s）", _safe_error(exc))
    if result and result.followup:
        try:
            await client.send_message(flow.chat_id, {
                "chat_type": 2, "msgtype": "markdown", "markdown": {"content": result.followup},
            })
        except Exception as exc:
            log.warning("企微打回指引送达失败（%s）", type(exc).__name__)


async def run_bot(settings: Settings) -> None:
    flow = ApprovalFlow(settings)
    if not (flow.bot_id and flow.secret and flow.approvers):
        log.warning("企微智能机器人需要 Bot ID、Secret 和审批人 UserID")
        return
    # SDK 的调试信息可能包含群消息和回调地址，业务日志只保留连接和错误状态。
    sdk_logger = logging.Logger("wecom-sdk", level=logging.CRITICAL)
    options = WSClientOptions(
        bot_id=flow.bot_id, secret=settings.wecom_bot_secret.strip(),
        max_reconnect_attempts=0, logger=sdk_logger,
    )
    while True:
        try:
            await _run_connection(flow, options)
        except TimeoutError:
            log.warning("企微审批机器人连接或认证超时，稍后重连")
        except Exception as exc:
            log.warning("企微审批机器人连接异常，稍后重连（%s）", type(exc).__name__)
        await asyncio.sleep(RECONNECT_INTERVAL)


async def _run_connection(flow: ApprovalFlow, options: WSClientOptions) -> None:
    # SDK 对正常关闭的连接不一定会触发重连。统一由这里检查连接并重建客户端。
    client = WSClient(options)
    authenticated = asyncio.Event()
    ready = asyncio.Event()

    @client.on("authenticated")
    def on_authenticated():
        authenticated.set()
        ready.set()
        log.info("企微审批机器人已连接")

    @client.on("disconnected")
    def on_disconnected(_reason):
        authenticated.clear()
        ready.set()

    @client.on("error")
    def on_error(exc):
        authenticated.clear()
        ready.set()
        log.warning("企微审批机器人连接异常（%s）", type(exc).__name__)

    @client.on("message.text")
    @client.on("event.template_card_event")
    async def on_callback(frame):
        if authenticated.is_set():
            await handle_callback(client, flow, frame)

    try:
        async with asyncio.timeout(AUTH_TIMEOUT):
            await client.connect()
            await ready.wait()
        while authenticated.is_set() and client.is_connected:
            try:
                await publish_pending(client, flow)
            except Exception as exc:
                log.warning("读取企微审批队列失败，稍后重试（%s）", type(exc).__name__)
            await asyncio.sleep(CARD_CHECK_INTERVAL)
    finally:
        client.disconnect()
