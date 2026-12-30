"""文案环节：标题、描述、规格名称本地化。文案专员执行，上架审核员审核（通用审核器）。"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app import pricing
from app.agents import context
from app.agents.roles import get_role
from app.llm.deepseek import ChatModel, LLMError, parse_json
from app.models import Product, Task
from app.tasks import service
from app.tasks.state import Action

INSTRUCTION = """现在轮到你为这个商品写上架文案。附加数据里有货源的标题、属性和规格名称。如果之前被打回过，必须逐条回应审核意见。
要求：
1. 全部用繁体中文和台湾当地用语，不能是简体逐字转换。
2. title：不超过 {title_max} 个字，包含台湾买家会搜索的词；不堆砌、不夸大；不出现“跨境”“批发”“定制”“亚马逊”这类面向同行的词，不使用他人品牌词。
3. description：分段的纯文字，写清材质、尺寸、颜色、使用场景、注意事项（例如是否含内芯、色差说明、洗涤方式）。只写货源资料能支持的内容，不要编造认证、功效或数据。
4. color_names / size_names：把货源的每一个规格名称改成买家看得懂的繁体名称，每个不超过 {option_max} 个字，同一组内不能重名。
   去掉货源内部的编号（如“8#”）和给同行看的备注；对买家有用的信息（尺寸、是否含内芯）要保留。键必须与货源名称完全一致、一个不漏。
只输出一个 json 对象：
{{"title": "", "description": "", "color_names": {{"货源颜色名": "新名称"}}, "size_names": {{"货源尺寸名": "新名称"}}, "note": "给审核人的简短说明，可为空"}}"""


def site_limits(product: Product) -> tuple[int, int]:
    site = pricing.load_site(f"{product.platform}_{product.site.lower()}")
    return int(site.get("title_max_length", 60)), int(site.get("option_name_max_length", 20))


def source_brief(product: Product) -> dict:
    source = product.source_data
    return {
        "货源标题": product.source_title,
        "货源类目": source.get("cateList") or [],
        "货源属性": {a.get("name"): a.get("value") for a in source.get("sourceAttrs") or []},
        "颜色规格": list((source.get("colorMap") or {}).keys()),
        "尺寸规格": list((source.get("sizeMap") or {}).keys()),
        "供应商说明": (source.get("notesText") or "")[:1500],
    }


def validate(reply: dict, product: Product) -> list[str]:
    title_max, option_max = site_limits(product)
    problems = []
    title = str(reply.get("title") or "").strip()
    if not title:
        problems.append("缺少 title")
    elif len(title) > title_max:
        problems.append(f"title 有 {len(title)} 个字，超过上限 {title_max}")
    if len(str(reply.get("description") or "").strip()) < 30:
        problems.append("description 太短或缺失")
    for field, source_key in (("color_names", "colorMap"), ("size_names", "sizeMap")):
        wanted = list((product.source_data.get(source_key) or {}).keys())
        names = reply.get(field) if isinstance(reply.get(field), dict) else {}
        missing = [k for k in wanted if not str(names.get(k) or "").strip()]
        if missing:
            problems.append(f"{field} 缺少这些货源名称的对应：{missing}")
            continue
        values = [str(names[k]).strip() for k in wanted]
        if len(set(values)) != len(values):
            problems.append(f"{field} 里有重名：{values}")
        too_long = [v for v in values if len(v) > option_max]
        if too_long:
            problems.append(f"{field} 里这些名称超过 {option_max} 个字：{too_long}")
    return problems


def clean(reply: dict, product: Product) -> dict:
    source = product.source_data
    return {
        "title": str(reply["title"]).strip(),
        "description": str(reply["description"]).strip(),
        "color_names": {k: str(reply["color_names"][k]).strip() for k in (source.get("colorMap") or {})},
        "size_names": {k: str(reply["size_names"][k]).strip() for k in (source.get("sizeMap") or {})},
    }


def render(copy: dict) -> str:
    lines = [f"【标题】{copy['title']}（{len(copy['title'])} 字）", "", "【描述】", copy["description"], ""]
    for label, field in (("颜色名称", "color_names"), ("尺寸名称", "size_names")):
        if copy[field]:
            lines.append(f"【{label}】" + "；".join(f"{k} → {v}" for k, v in copy[field].items()))
    return "\n".join(lines)


def submit_copy(session: Session, task: Task, product: Product, reply: dict) -> dict:
    """清洗文案、存交付物并提交进入审核。调用方需先通过 validate()。"""
    copy = clean(reply, product)
    service.save_artifact(session, task, created_by=task.assignee_role, content=render(copy), data=copy)
    service.apply_action(session, task, Action.SUBMIT, task.assignee_role, str(reply.get("note") or "").strip())
    return copy


def execute_copy(session: Session, task: Task, llm: ChatModel) -> None:
    product = session.get(Product, task.payload.get("product_id"))
    if product is None:
        raise RuntimeError(f"任务 #{task.id} 没有关联商品")
    role = get_role(task.assignee_role)
    title_max, option_max = site_limits(product)
    messages = [
        {"role": "system", "content": context.system_prompt(session, role)},
        {
            "role": "user",
            "content": context.dossier(session, task)
            + "\n\n## 你现在要做的\n"
            + INSTRUCTION.format(title_max=title_max, option_max=option_max),
        },
    ]
    problems: list[str] = []
    for _ in range(3):  # 格式不合规时把问题告诉模型，让它自己改，最多三次
        reply = parse_json(llm.chat(messages, json_mode=True))
        problems = validate(reply, product)
        if not problems:
            submit_copy(session, task, product, reply)
            return
        messages += [
            {"role": "assistant", "content": str(reply)},
            {"role": "user", "content": "这一版不符合格式要求，请修正后重新输出完整的 json：\n" + "\n".join(f"- {p}" for p in problems)},
        ]
    raise LLMError("文案三次都不符合格式要求：" + "；".join(problems))
