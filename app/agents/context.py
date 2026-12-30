"""上下文拼装：角色本身不记事，每次发言前把任务档案拼成对话交给模型。

档案 = 任务说明 + 附加数据 + 早期讨论摘要 + 最近的讨论原文 + 最新版交付物。
线程过长时把较早的消息压缩成摘要，保留最近几条原文。
"""
from __future__ import annotations

import json

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.agents.roles import BUSINESS_CONTEXT, Role, display_name
from app.llm.deepseek import ChatModel
from app.models import RoleMemory, Task, TaskMessage
from app.tasks import service

THREAD_CHAR_BUDGET = 12000  # 未压缩消息的总字数超过它就压缩
KEEP_RECENT = 6  # 压缩时保留最近几条原文

KIND_LABEL = {"comment": "评论", "submission": "提交", "review": "审核", "system": "系统"}

EXECUTE_INSTRUCTION = (
    "现在轮到你执行这个任务。请阅读任务说明和全部讨论记录；如果之前被打回过，必须逐条回应审核意见并给出修改后的完整版本。\n"
    '只输出一个 json 对象：{"deliverable": "完整的交付物正文", "note": "给审核人的简短说明，可为空字符串"}'
)
REVIEW_INSTRUCTION = (
    "现在轮到你审核最新一版交付物。对照任务说明和你的职责逐项检查，问题要具体到可以照着改；没有实质问题就通过，不要为了挑刺而打回。\n"
    '只输出一个 json 对象：{"verdict": "pass 或 reject", "comments": "审核意见；打回时写清楚需要怎么改"}'
)


def role_memories(session: Session, role_key: str) -> list[str]:
    rows = session.scalars(
        select(RoleMemory)
        .where(RoleMemory.active.is_(True), or_(RoleMemory.role_key == "*", RoleMemory.role_key == role_key))
        .order_by(RoleMemory.id)
    )
    return [r.content for r in rows]


def system_prompt(session: Session, role: Role) -> str:
    parts = [BUSINESS_CONTEXT, f"你的角色：{role.name}。{role.prompt}"]
    memories = role_memories(session, role.key)
    if memories:
        parts.append("长期准则（来自老板的反馈和已确认的事实，必须遵守）：\n" + "\n".join(f"- {m}" for m in memories))
    return "\n\n".join(parts)


def _format_message(msg: TaskMessage) -> str:
    return f"[{display_name(msg.author)}｜{KIND_LABEL.get(msg.kind, msg.kind)}] {msg.content}"


def _pending_messages(task: Task) -> list[TaskMessage]:
    return [m for m in task.messages if m.id > task.summary_upto_id]


def compact_thread(session: Session, task: Task, llm: ChatModel) -> bool:
    """必要时把较早的消息并入摘要。返回是否发生了压缩。"""
    pending = _pending_messages(task)
    if len(pending) <= KEEP_RECENT or sum(len(m.content) for m in pending) <= THREAD_CHAR_BUDGET:
        return False
    old = pending[:-KEEP_RECENT]
    transcript = "\n".join(_format_message(m) for m in old)
    prompt = (
        "下面是一个任务的早期讨论记录。请压缩成一份摘要，供后续参与者了解来龙去脉。\n"
        "必须保留：每一轮被打回的具体原因、已经达成的结论、老板提出的要求、尚未解决的问题。不要加入记录里没有的内容。\n\n"
        + (f"【此前的摘要】\n{task.thread_summary}\n\n" if task.thread_summary else "")
        + f"【需要并入摘要的讨论】\n{transcript}"
    )
    task.thread_summary = llm.chat([{"role": "user", "content": prompt}]).strip()
    task.summary_upto_id = old[-1].id
    session.flush()
    return True


def dossier(session: Session, task: Task) -> str:
    lines = [
        f"# 任务 #{task.id}：{task.title}",
        f"类型：{task.type}　派发人：{display_name(task.assigner)}　执行人：{display_name(task.assignee_role)}"
        + (f"　审核人：{display_name(task.reviewer_role)}" if task.reviewer_role else ""),
        f"已被打回 {task.rounds_used} 次（上限 {task.max_rounds} 次）",
        "",
        "## 任务说明",
        task.description or "（无）",
    ]
    if task.payload:
        lines += ["", "## 附加数据", json.dumps(task.payload, ensure_ascii=False, indent=2)]
    if task.thread_summary:
        lines += ["", "## 早期讨论摘要", task.thread_summary]
    pending = _pending_messages(task)
    if pending:
        lines += ["", "## 讨论记录（按时间顺序）"] + [_format_message(m) for m in pending]
    artifact = service.latest_artifact(session, task)
    if artifact:
        lines += ["", f"## 当前交付物（第 {artifact.version} 版，{display_name(artifact.created_by)} 提交）", artifact.content]
    return "\n".join(lines)


def build_messages(session: Session, task: Task, role: Role, mode: str) -> list[dict]:
    """mode: "execute" 或 "review"。"""
    instruction = EXECUTE_INSTRUCTION if mode == "execute" else REVIEW_INSTRUCTION
    return [
        {"role": "system", "content": system_prompt(session, role)},
        {"role": "user", "content": dossier(session, task) + "\n\n## 你现在要做的\n" + instruction},
    ]
