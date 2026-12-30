import asyncio
import json
from contextlib import suppress
from types import SimpleNamespace

import pytest

from app.tasks import service
from app.tasks.state import Action, OWNER, Status, TransitionError


SETTINGS = SimpleNamespace(
    wecom_bot_id="test-bot", wecom_bot_secret="test-secret",
    wecom_bot_chat_id="test-group", wecom_bot_approver_ids="boss,backup",
    public_base_url="https://approval.example",
)


def pending(session, **kwargs):
    task = service.create_task(session, title="核对稿件", assignee_role="designer", requires_owner_approval=True, **kwargs)
    service.apply_action(session, task, Action.START, OWNER)
    service.apply_action(session, task, Action.SUBMIT, OWNER)
    session.commit()
    return task


def frame(*, content=None, key=None, token=None, user="boss", chat="test-group", nested=False):
    body = {"aibotid": "test-bot", "from": {"userid": user}, "chattype": "group", "chatid": chat}
    if content is not None:
        body.update(msgtype="text", text={"content": content})
    else:
        fields = {"event_key": key, "task_id": token}
        body.update(msgtype="event", event={"eventtype": "template_card_event", **(
            {"template_card_event": fields} if nested else fields
        )})
    return {"headers": {"req_id": "test"}, "body": body}


def test_approval_card_authenticates_group_and_operator(session, session_factory):
    from app.notify.wecom_approvals import ApprovalFlow

    task = pending(session)
    flow = ApprovalFlow(SETTINGS, session_factory)
    card = flow.pending_cards()[0]
    assert card["card_action"]["url"] == f"https://approval.example/m#task/{task.id}"
    token = card["task_id"]
    denied = flow.handle(frame(key="approve", token=token, user="observer"))
    assert denied.userids == ("observer",)
    assert "没有审批权限" in denied.card["main_title"]["title"]
    assert flow.handle(frame(key="approve", token=token, chat="different-group")) is None
    session.refresh(task)
    assert task.status == Status.AWAITING_APPROVAL

    assert "已批准" in flow.handle(frame(key="approve", token=token, nested=True)).card["main_title"]["title"]
    session.refresh(task)
    assert task.status == Status.DONE
    flow.handle(frame(key="approve", token=token))
    session.refresh(task)
    assert sum("【批准】" in msg.content for msg in task.messages) == 1


def test_feedback_reopens_listing_copy_and_parent_and_ignores_old_round(session, session_factory):
    from app.notify.wecom_approvals import ApprovalFlow

    parent = pending(session, type="listing")
    child = service.create_task(session, title="文案", assignee_role="copywriter", type="listing.copy", parent_id=parent.id)
    service.apply_action(session, child, Action.START, OWNER)
    service.apply_action(session, child, Action.SUBMIT, OWNER)
    session.commit()
    flow = ApprovalFlow(SETTINGS, session_factory)
    token = flow.pending_cards()[0]["task_id"]

    assert f"打回 #{token}" in flow.handle(frame(key="reject", token=token)).card["sub_title_text"]
    session.refresh(parent)
    assert parent.status == Status.AWAITING_APPROVAL
    command = f"@电商助手\u2005打回 #{token} 文案：标题保留材质"
    assert "已打回" in flow.handle(frame(content=command)).text
    session.refresh(parent)
    session.refresh(child)
    assert parent.status == child.status == Status.IN_PROGRESS
    assert any(msg.author == OWNER and "标题保留材质" in msg.content for msg in child.messages)

    service.apply_action(session, parent, Action.SUBMIT, OWNER)
    session.commit()
    assert "已失效" in flow.handle(frame(content=command)).text
    assert flow.pending_cards()[0]["task_id"] != token


def test_listing_requires_confirmation_and_card_delivery_is_persistent(session, session_factory):
    from app.notify.wecom_approvals import ApprovalFlow
    from app.notify.wecom_bot import publish_pending

    task = pending(session, type="listing")
    flow = ApprovalFlow(SETTINGS, session_factory)

    class Connection:
        async def send_message(self, group, body):
            sent.append((group, body))
            return {"errcode": 0}

    sent = []
    asyncio.run(publish_pending(Connection(), flow))
    asyncio.run(publish_pending(Connection(), ApprovalFlow(SETTINGS, session_factory)))
    [(group, message)] = sent
    assert group == "test-group" and message["msgtype"] == "template_card"
    token = message["template_card"]["task_id"]
    confirmation = flow.handle(frame(key="approve", token=token))
    session.refresh(task)
    assert task.status == Status.AWAITING_APPROVAL
    assert "确认发布" in confirmation.card["button_list"][0]["text"]
    flow.handle(frame(key=confirmation.card["button_list"][0]["key"], token=token))
    session.refresh(task)
    assert task.status == Status.DONE


def test_approval_action_does_not_overwrite_a_decision_from_another_session(session, session_factory):
    from app.models import Task

    task = pending(session)
    with session_factory() as other:
        stale = other.get(Task, task.id)
        service.apply_action(session, task, Action.OWNER_REJECT, OWNER, "退回修改")
        session.commit()
        with pytest.raises(TransitionError):
            service.apply_action(other, stale, Action.OWNER_APPROVE, OWNER)


def test_unsendable_cards_do_not_block_later_tasks(session, session_factory):
    from app.notify.wecom_approvals import ApprovalFlow
    from app.notify.wecom_bot import publish_pending

    tasks = [pending(session) for _ in range(11)]
    last = tasks[-1].id
    accepted = []

    class Connection:
        async def send_message(self, group, body):
            card_id = body["template_card"]["task_id"]
            if card_id.startswith(f"{last}-"):
                accepted.append(card_id)
                return {"errcode": 0}
            return {"errcode": 1}

    flow = ApprovalFlow(SETTINGS, session_factory)
    asyncio.run(publish_pending(Connection(), flow))
    asyncio.run(publish_pending(Connection(), flow))
    assert len(accepted) == 1


@pytest.mark.parametrize("source_title", [None, "500ml 保温水杯原稿"])
def test_title_approval_shows_inputs_and_saved_output_before_card(session, session_factory, source_title):
    from app.notify.wecom_approvals import ApprovalFlow
    from app.notify.wecom_bot import publish_pending

    task = pending(session, type="copywriting", payload={"品名": "316不锈钢保温杯", "货源标题": source_title})
    service.save_artifact(session, task, created_by="copywriter", content="316 不鏽鋼保溫杯 500ml")
    session.commit()
    sent = []

    class Connection:
        async def send_message(self, chat_id, body):
            sent.append(body)
            return {"errcode": 0}

    asyncio.run(publish_pending(Connection(), ApprovalFlow(SETTINGS, session_factory)))
    context, card = sent
    assert context["msgtype"] == "markdown" and card["msgtype"] == "template_card"
    text = context["markdown"]["content"]
    assert (source_title or "货源原标题】任务未提供") in text
    assert "316不锈钢保温杯" in text and "316 不鏽鋼保溫杯 500ml" in text
    assert card["template_card"]["task_id"] in text


def test_approval_receipt_retries_as_chat_message_and_reject_button_posts_instructions(session, session_factory):
    from app.notify.wecom_approvals import ApprovalFlow
    from app.notify.wecom_bot import handle_callback, publish_pending

    task = pending(session)
    flow = ApprovalFlow(SETTINGS, session_factory)
    token = flow.pending_cards()[0]["task_id"]
    flow.record_delivery(token)
    sent = []

    class Connection:
        offline = False

        async def update_template_card(self, *args):
            return {"errcode": 0}

        async def send_message(self, chat_id, body):
            if self.offline:
                raise RuntimeError("send interrupted")
            sent.append((chat_id, body["markdown"]["content"]))
            return {"errcode": 0}

    client = Connection()
    asyncio.run(handle_callback(client, flow, frame(key="reject", token=token)))
    assert f"打回 #{token}" in sent[0][1] and "输入框" in sent[0][1]
    session.refresh(task)
    assert task.status == Status.AWAITING_APPROVAL

    asyncio.run(handle_callback(client, flow, frame(key="approve", token=token)))
    session.refresh(task)
    assert task.status == Status.DONE
    client.offline = True
    asyncio.run(publish_pending(client, flow))
    client.offline = False
    asyncio.run(publish_pending(client, ApprovalFlow(SETTINGS, session_factory)))
    asyncio.run(publish_pending(client, ApprovalFlow(SETTINGS, session_factory)))
    assert len(sent) == 2 and sent[1][0] == "test-group"
    assert "已批准" in sent[1][1] and f"#{task.id}" in sent[1][1] and task.title in sent[1][1]


def test_failed_receipts_do_not_block_newer_results(session, session_factory):
    from app.models import WeComApprovalReceipt
    from app.notify.wecom_approvals import ApprovalFlow
    from app.notify.wecom_bot import publish_pending

    flow = ApprovalFlow(SETTINGS, session_factory)
    session.add_all(WeComApprovalReceipt(card_id=f"{i:02}", destination=flow.destination, content=str(i)) for i in range(11))
    session.commit()
    sent = []

    class Connection:
        async def send_message(self, chat_id, body):
            if body["markdown"]["content"] == "10":
                sent.append(True)
                return {"errcode": 0}
            return {"errcode": 1}

    asyncio.run(publish_pending(Connection(), flow))
    asyncio.run(publish_pending(Connection(), flow))
    assert sent == [True]


def test_long_connection_delivers_card_and_passes_reply_to_agent(tmp_path, fake_llm, monkeypatch):
    from aibot import ws
    from sqlalchemy.orm import sessionmaker

    from app.agents import engine
    from app.db import init_db, make_engine
    from app.models import Task
    from app.notify import wecom_bot
    from app.notify.wecom_approvals import ApprovalFlow

    db = make_engine(f"sqlite:///{(tmp_path / 'approvals.db').as_posix()}")
    init_db(db)
    session_factory = sessionmaker(db, expire_on_commit=False)
    with session_factory() as session:
        task_id = pending(session).id

    class Socket:
        open = True

        def __init__(self):
            self.incoming = asyncio.Queue()
            self.outgoing = asyncio.Queue()

        def __aiter__(self):
            return self

        async def __anext__(self):
            message = await self.incoming.get()
            if message is None:
                self.open = False
                raise StopAsyncIteration
            return json.dumps(message)

        async def send(self, body):
            payload = json.loads(body)
            await self.outgoing.put(payload)
            await self.incoming.put({"headers": payload["headers"], "errcode": 0})

        async def close(self, **kwargs):
            self.open = False

    async def exchange():
        connected = asyncio.Queue()

        async def connect(*args, **kwargs):
            socket = Socket()
            connected.put_nowait(socket)
            return socket

        monkeypatch.setattr(ws.websockets, "connect", connect)
        monkeypatch.setattr(wecom_bot, "ApprovalFlow", lambda settings: ApprovalFlow(settings, session_factory))
        monkeypatch.setattr(wecom_bot, "CARD_CHECK_INTERVAL", 0.01)
        monkeypatch.setattr(wecom_bot, "RECONNECT_INTERVAL", 0.01, raising=False)
        bot = asyncio.create_task(wecom_bot.run_bot(SETTINGS))
        try:
            socket = await asyncio.wait_for(connected.get(), 3)
            auth = await asyncio.wait_for(socket.outgoing.get(), 3)
            assert auth["cmd"] == "aibot_subscribe" and auth["body"]["bot_id"] == "test-bot"
            push = await asyncio.wait_for(socket.outgoing.get(), 3)
            assert push["cmd"] == "aibot_send_msg" and push["body"]["chat_type"] == 2
            token = push["body"]["template_card"]["task_id"]

            await socket.incoming.put({"cmd": "aibot_event_callback", **frame(key="reject", token=token)})
            update = await asyncio.wait_for(socket.outgoing.get(), 3)
            assert update["cmd"] == "aibot_respond_update_msg"
            assert update["body"]["userids"] == ["boss"]
            prompt = await asyncio.wait_for(socket.outgoing.get(), 3)
            assert prompt["cmd"] == "aibot_send_msg" and f"打回 #{token}" in prompt["body"]["markdown"]["content"]
            feedback = frame(content=f"@电商助手 打回 #{token} 修改意见要保留材质")
            await socket.incoming.put({"cmd": "aibot_msg_callback", **feedback})
            result_frames = {}
            for _ in range(2):
                result = await asyncio.wait_for(socket.outgoing.get(), 3)
                result_frames[result["cmd"]] = result
            assert "已打回" in result_frames["aibot_respond_msg"]["body"]["stream"]["content"]
            assert "已打回" in result_frames["aibot_send_msg"]["body"]["markdown"]["content"]
            await asyncio.sleep(0)
            await socket.incoming.put(None)
            replacement = await asyncio.wait_for(connected.get(), 1)
            assert (await asyncio.wait_for(replacement.outgoing.get(), 1))["cmd"] == "aibot_subscribe"
        finally:
            bot.cancel()
            with suppress(asyncio.CancelledError):
                await bot

    asyncio.run(exchange())
    with session_factory() as session:
        task = session.get(Task, task_id)
        llm = fake_llm([{"deliverable": "已保留材质"}])
        assert engine.step(session, task, llm)
        assert "修改意见要保留材质" in llm.calls[0][-1]["content"]
        assert task.status == Status.AWAITING_APPROVAL
    db.dispose()


def test_delist_confirm_result_card_is_valid_button_interaction_without_public_url(session, session_factory, monkeypatch):
    from app.notify.wecom_approvals import ApprovalFlow
    from app.operations import delist

    monkeypatch.setattr(delist, "seller_label", lambda: "台湾虾皮 / test-shop")
    settings = SimpleNamespace(**{**SETTINGS.__dict__, "public_base_url": ""})
    task = delist.request_delist(session, shop_item_id="70000000012", title="超大號盲盒收納盒", reason="核对数据后下架")
    session.commit()

    flow = ApprovalFlow(settings, session_factory)
    token = flow.pending_cards()[0]["task_id"]
    confirm_prompt = flow.handle(frame(key="approve", token=token))
    assert confirm_prompt.card["card_type"] == "button_interaction"
    assert confirm_prompt.card["button_list"][0]["key"] == "confirm"

    done_reply = flow.handle(frame(key="confirm", token=token))
    session.refresh(task)
    assert task.status == Status.DONE and task.payload["approval_recorded"] is True
    assert done_reply.card["card_type"] == "button_interaction"
    assert done_reply.card["task_id"] == token
    assert done_reply.card["button_list"][0]["key"] == "done"
    assert "card_action" not in done_reply.card
    assert "已批准" in done_reply.card["main_title"]["title"]

    repeat_reply = flow.handle(frame(key="done", token=token))
    assert repeat_reply.card["card_type"] == "button_interaction"
    assert repeat_reply.card["button_list"][0]["key"] == "done"
    session.refresh(task)
    assert task.status == Status.DONE


def test_handle_callback_logs_wecom_ack_error_details(session, session_factory, caplog):
    import logging

    from app.notify.wecom_approvals import ApprovalFlow
    from app.notify.wecom_bot import handle_callback

    pending(session)
    flow = ApprovalFlow(SETTINGS, session_factory)
    token = flow.pending_cards()[0]["task_id"]

    class FailingClient:
        async def update_template_card(self, *args):
            raise RuntimeError("Reply ack error: errcode=40058, errmsg=invalid card_action")

    with caplog.at_level(logging.WARNING):
        asyncio.run(handle_callback(FailingClient(), flow, frame(key="approve", token=token)))
    assert "errcode=40058" in caplog.text
