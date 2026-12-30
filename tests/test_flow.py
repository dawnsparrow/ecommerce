"""任务引擎端到端（用假模型）：执行、审核、打回、升级、失败、上下文。"""
import pytest

from app.agents import context, engine
from app.agents.roles import get_role
from app.models import RoleMemory, Task
from app.tasks import service
from app.tasks.state import Action, Status, TransitionError


def make_task(session, **kw):
    defaults = dict(
        title="写标题",
        description="给保温杯写一个台湾站标题",
        assignee_role="copywriter",
        reviewer_role="listing_reviewer",
        requires_owner_approval=True,
    )
    task = service.create_task(session, **{**defaults, **kw})
    session.commit()
    return task


def run_until_idle(llm, session_factory, limit=20):
    for _ in range(limit):
        if engine.tick(llm, session_factory) == 0:
            return
    raise AssertionError("引擎没有停下来")


def reload(session_factory, task_id):
    with session_factory() as s:
        task = s.get(Task, task_id)
        return task, list(task.messages), list(task.artifacts)


def test_reject_then_pass_reaches_owner_queue(session, session_factory, fake_llm, notifications):
    task = make_task(session)
    llm = fake_llm(
        [
            {"deliverable": "保温杯 v1", "note": ""},
            {"verdict": "reject", "comments": "标题缺少容量"},
            {"deliverable": "保温杯 500ml v2", "note": "已补容量"},
            {"verdict": "pass", "comments": "可以"},
        ]
    )
    run_until_idle(llm, session_factory)

    task, messages, artifacts = reload(session_factory, task.id)
    assert task.status == Status.AWAITING_APPROVAL
    assert task.rounds_used == 1
    assert [a.version for a in artifacts] == [1, 2]
    assert artifacts[-1].content == "保温杯 500ml v2"
    assert any("待你批准" in text for _, text in notifications)
    # 第二次执行时，执行人能看到审核意见和自己上一版的交付物
    second_execute_prompt = llm.calls[2][1]["content"]
    assert "标题缺少容量" in second_execute_prompt and "保温杯 v1" in second_execute_prompt


def test_owner_approval_finishes_task(session, session_factory, fake_llm):
    task = make_task(session)
    run_until_idle(fake_llm([{"deliverable": "x"}, {"verdict": "pass", "comments": ""}]), session_factory)
    with session_factory() as s:
        t = s.get(Task, task.id)
        service.apply_action(s, t, Action.OWNER_APPROVE, "owner", "发布吧")
        s.commit()
    assert reload(session_factory, task.id)[0].status == Status.DONE


def test_escalates_after_max_rounds(session, session_factory, fake_llm, notifications):
    task = make_task(session, max_rounds=2)
    llm = fake_llm(
        [
            {"deliverable": "v1"},
            {"verdict": "reject", "comments": "不行"},
            {"deliverable": "v2"},
            {"verdict": "reject", "comments": "还是不行"},
        ]
    )
    run_until_idle(llm, session_factory)
    task, messages, _ = reload(session_factory, task.id)
    assert task.status == Status.ESCALATED
    assert llm.replies == []  # 升级后不再继续调用模型
    assert any("已升级给你" in text for _, text in notifications)


def test_bad_model_output_fails_task_and_can_retry(session, session_factory, fake_llm, notifications):
    task = make_task(session)
    run_until_idle(fake_llm(["这不是 JSON"]), session_factory)
    failed, _, artifacts = reload(session_factory, task.id)
    assert failed.status == Status.FAILED and "JSON" in failed.error
    assert artifacts == []
    assert any("失败" in text for _, text in notifications)

    with session_factory() as s:
        service.apply_action(s, s.get(Task, task.id), Action.RETRY, "owner")
        s.commit()
    run_until_idle(fake_llm([{"deliverable": "ok"}, {"verdict": "pass", "comments": ""}]), session_factory)
    assert reload(session_factory, task.id)[0].status == Status.AWAITING_APPROVAL


def test_reject_without_reason_is_an_error(session, session_factory, fake_llm):
    task = make_task(session)
    run_until_idle(fake_llm([{"deliverable": "v1"}, {"verdict": "reject", "comments": ""}]), session_factory)
    failed = reload(session_factory, task.id)[0]
    assert failed.status == Status.FAILED and failed.failed_from == Status.IN_REVIEW


def test_human_assignee_is_left_alone(session, session_factory, fake_llm):
    task = make_task(session, assignee_role="owner", reviewer_role=None, requires_owner_approval=False)
    assert engine.tick(fake_llm([]), session_factory) == 0
    assert reload(session_factory, task.id)[0].status == Status.PENDING


def test_agent_cannot_take_owner_action(session):
    task = make_task(session)
    with pytest.raises(TransitionError):
        service.apply_action(session, task, Action.CANCEL, "copywriter")


def test_system_prompt_carries_long_term_guidelines(session):
    session.add_all(
        [
            RoleMemory(role_key="*", content="全员准则A"),
            RoleMemory(role_key="copywriter", content="文案准则B"),
            RoleMemory(role_key="designer", content="美工准则C"),
            RoleMemory(role_key="*", content="已停用D", active=False),
        ]
    )
    session.flush()
    prompt = context.system_prompt(session, get_role("copywriter"))
    assert "全员准则A" in prompt and "文案准则B" in prompt
    assert "美工准则C" not in prompt and "已停用D" not in prompt


def test_long_thread_is_compacted_but_recent_messages_stay(session, fake_llm):
    task = make_task(session)
    for i in range(10):
        service.add_message(session, task, "owner", f"第{i}条意见 " + "长" * 2000)
    session.flush()
    session.refresh(task)
    llm = fake_llm(["这是摘要"])

    assert context.compact_thread(session, task, llm) is True
    session.refresh(task)
    text = context.dossier(session, task)
    assert "这是摘要" in text
    assert "第3条意见" not in text  # 早期原文被摘要取代
    assert all(f"第{i}条意见" in text for i in range(4, 10))  # 最近 6 条保留原文
    assert context.compact_thread(session, task, fake_llm([])) is False  # 不会重复压缩


def test_short_thread_is_not_compacted(session, fake_llm):
    task = make_task(session)
    service.add_message(session, task, "owner", "短消息")
    session.refresh(task)
    assert context.compact_thread(session, task, fake_llm([])) is False


def test_notifications_carry_task_platform(session, session_factory, fake_llm, notifications):
    task = make_task(session, platform="tiktok")
    run_until_idle(fake_llm([{"deliverable": "x"}, {"verdict": "pass", "comments": ""}]), session_factory)
    assert notifications[-1][0] == "tiktok"
