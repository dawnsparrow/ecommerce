"""类目与属性：模型先圈定大类，再从这些大类下的全部末级类目里选一个；属性按站点必填项加有选项的选填项填写。"""
from __future__ import annotations

from app.agents.roles import get_role
from app.listing import ops
from app.llm.deepseek import ChatModel, LLMError, parse_json

MAX_OPTIONS_SHOWN = 80
MAX_OPTIONAL_ATTRIBUTES = 12
FREE_TEXT_TYPES = ("COMBO_BOX", "MULTIPLE_SELECT_COMBO_BOX", "TEXT_FILED")


def _ask(llm: ChatModel, prompt: str) -> dict:
    messages = [{"role": "system", "content": get_role("listing_specialist").prompt}, {"role": "user", "content": prompt}]
    return parse_json(llm.chat(messages, json_mode=True))


def _children(node: dict) -> list[dict]:
    kids = node.get("children") or {}
    kids = list(kids.values()) if isinstance(kids, dict) else list(kids)
    return [k for k in kids if str(k.get("disabled")) not in ("1", "True", "true")]


def leaf_paths(node: dict, prefix: tuple[str, ...] = ()) -> list[tuple[int, str]]:
    """一个节点下所有末级类目的 (ID, 完整路径)。"""
    path = prefix + (node["name"],)
    kids = _children(node)
    if str(node.get("isLastLevel")) == "1" or not kids:
        return [(int(node["cid"]), " > ".join(path))]
    return [leaf for kid in kids for leaf in leaf_paths(kid, path)]


def top_categories(tree: dict) -> list[dict]:
    """返回所有启用的一级类目：[{cid, name}]。"""
    tops = [t for t in tree.values() if str(t.get("disabled")) not in ("1", "True", "true")]
    return [{"cid": int(t["cid"]), "name": t["name"]} for t in tops]


def leaf_categories_for(tree: dict, top_cids: list[int | str]) -> list[dict]:
    """返回指定一级类目下的所有末级类目：[{cid, path}]。"""
    wanted = {str(c) for c in top_cids}
    tops = [t for t in tree.values() if str(t.get("disabled")) not in ("1", "True", "true")]
    chosen = [t for t in tops if str(t["cid"]) in wanted]
    return [{"cid": cid, "path": path} for top in chosen for cid, path in leaf_paths(top)]


def find_leaf(tree: dict, cid: int | str) -> tuple[int, str] | None:
    """在整棵启用类目树里按编号查找末级类目，返回 (cid, 完整路径)。"""
    target = str(cid)
    tops = [t for t in tree.values() if str(t.get("disabled")) not in ("1", "True", "true")]
    for top in tops:
        for leaf_cid, path in leaf_paths(top):
            if str(leaf_cid) == target:
                return (leaf_cid, path)
    return None


def choose_category(llm: ChatModel, tree: dict, brief: dict, hint: str = "") -> tuple[int, str]:
    """返回 (末级类目 ID, 类目路径)。hint 是审核人或老板对类目的意见。

    逐层往下选容易在中间选错一层后只能落到“其他”，所以先圈大类，再在完整路径里一次选定。
    """
    tops = [t for t in tree.values() if str(t.get("disabled")) not in ("1", "True", "true")]
    advice = f"\n之前的意见（必须考虑）：{hint}\n" if hint else ""
    listing = "\n".join(f"{t['cid']}: {t['name']}" for t in tops)
    reply = _ask(
        llm,
        f"为下面的商品圈定 Shopee 的一级类目。商品资料：{brief}\n{advice}\n"
        f"从下面选出最可能包含这个商品的 1 到 2 个一级类目，只输出 json：{{\"cids\": [\"编号\"]}}\n{listing}",
    )
    wanted = {str(c) for c in (reply.get("cids") or [])}
    chosen = [t for t in tops if str(t["cid"]) in wanted][:2]
    if not chosen:
        raise LLMError(f"模型没有选出有效的一级类目：{reply}")
    leaves = [leaf for top in chosen for leaf in leaf_paths(top)]
    listing = "\n".join(f"{cid}: {path}" for cid, path in leaves)
    reply = _ask(
        llm,
        f"为下面的商品选择 Shopee 的末级类目。商品资料：{brief}\n{advice}\n"
        "从下面的完整类目路径里选最贴切的一个。只有在确实没有任何具体类目符合时才选名为“其他”的类目。"
        f"只输出 json：{{\"cid\": \"编号\"}}\n{listing}",
    )
    answer = str(reply.get("cid") or "").strip()
    match = next((leaf for leaf in leaves if str(leaf[0]) == answer), None)
    if match is None:
        raise LLMError(f"模型选了不存在的类目编号：{answer!r}")
    return match


def mandatory_attributes(attributes: list[dict], site: str) -> list[dict]:
    """是否必填要看 mandatoryRegion 里有没有本站点，不能只看 isMandatory。"""
    return [a for a in attributes if a.get("isMandatory") and site in (a.get("mandatoryRegion") or [])]


def global_mandatory_attributes(attributes: list[dict], site: str) -> list[dict]:
    """isMandatory 为真但 mandatoryRegion 不含本站点：全球商品发布第一步仍可能校验。"""
    return [a for a in attributes if a.get("isMandatory") and site not in (a.get("mandatoryRegion") or [])]


def optional_attributes(attributes: list[dict], site: str) -> list[dict]:
    """有固定选项的选填属性：填上能提升商品资料完整度，又不会让模型凭空编造。"""
    excluded = {a["attributeId"] for a in mandatory_attributes(attributes, site) + global_mandatory_attributes(attributes, site)}
    return [a for a in attributes if a["attributeId"] not in excluded and a.get("attributeValueList")][:MAX_OPTIONAL_ATTRIBUTES]


def _name(attribute: dict) -> str:
    return attribute.get("displayAttributeName") or attribute.get("originalAttributeName") or str(attribute["attributeId"])


def _value(option: dict) -> dict:
    return {
        "valueId": option["valueId"],
        "valueName": option.get("displayValueName") or option.get("originalValueName"),
        "valueUnit": "",
        "originalValueName": option.get("originalValueName"),
    }


def attribute_specs(attributes: list[dict], site: str) -> list[dict]:
    """返回站点必填 + 全球必填 + 有选项的选填属性规格，供模型或外部 harness 选择。"""
    required = mandatory_attributes(attributes, site)
    global_required = global_mandatory_attributes(attributes, site)
    optional = optional_attributes(attributes, site)
    if not required and not global_required and not optional:
        return []
    required_ids = {a["attributeId"] for a in required}
    global_required_ids = {a["attributeId"] for a in global_required}
    return [
        {
            "attributeId": a["attributeId"],
            "名称": _name(a),
            "英文名": a.get("originalAttributeName") or "",
            "必填": a["attributeId"] in required_ids,
            "全球必填": a["attributeId"] in global_required_ids,
            "必填站点": list(a.get("mandatoryRegion") or []),
            "最多可选": a.get("maxInputValueNumber") or 1,
            "可自填": (a["attributeId"] in required_ids or a["attributeId"] in global_required_ids) and a.get("inputType") in FREE_TEXT_TYPES,
            "单位": list(a.get("attributeUnit") or []),
            "选项": [{"valueId": v["valueId"], "名称": v.get("displayValueName") or v.get("originalValueName")} for v in (a.get("attributeValueList") or [])[:MAX_OPTIONS_SHOWN]],
        }
        for a in required + global_required + optional
    ]


def build_attribute_maps(attributes: list[dict], site: str, reply: dict) -> tuple[dict, list[str]]:
    """根据属性回答构建 (妙手 attributeMaps, 给人看的属性说明)。"""
    required = mandatory_attributes(attributes, site)
    global_required = global_mandatory_attributes(attributes, site)
    optional = optional_attributes(attributes, site)
    if not required and not global_required and not optional:
        return {}, []
    required_ids = {a["attributeId"] for a in required}
    global_required_ids = {a["attributeId"] for a in global_required}
    maps, notes = {}, []
    for a in required + global_required + optional:
        is_required = a["attributeId"] in required_ids
        is_global_required = a["attributeId"] in global_required_ids
        answer = reply.get(str(a["attributeId"])) or {}
        options = {v["valueId"]: v for v in a.get("attributeValueList") or []}
        chosen = []
        for value_id in (answer.get("valueIds") or []) if isinstance(answer, dict) else []:
            try:
                value_id = int(value_id)
            except (TypeError, ValueError):
                continue
            if value_id in options and value_id not in chosen:
                chosen.append(value_id)
        values = [_value(options[v]) for v in chosen[: int(a.get("maxInputValueNumber") or 1)]]
        unit = ""
        if not values:
            text = str(answer.get("text") or "").strip() if isinstance(answer, dict) else ""
            raw_unit = str(answer.get("unit") or "").strip() if isinstance(answer, dict) else ""
            allowed_units = a.get("attributeUnit") or []
            picked_unit = raw_unit if raw_unit in allowed_units else ""
            if is_required:
                other = next((v for v in options.values() if v.get("originalValueName") in ("Others", "Other")), None)
                if text and a.get("inputType") in FREE_TEXT_TYPES:
                    unit = picked_unit
                    values = [{"valueId": 0, "valueName": text, "valueUnit": unit, "originalValueName": text}]
                elif other:
                    values = [_value(other)]
                else:
                    raise LLMError(f"必填属性「{_name(a)}」没有得到有效的值")
            elif is_global_required:
                if text and a.get("inputType") in FREE_TEXT_TYPES:
                    unit = picked_unit
                    values = [{"valueId": 0, "valueName": text, "valueUnit": unit, "originalValueName": text}]
        if not values:
            continue
        maps[str(a["attributeId"])] = {
            "attributeId": a["attributeId"],
            "attributeName": a.get("originalAttributeName"),
            "valueList": values,
            "unit": unit,
            "isRequire": is_required or is_global_required,
        }
        tag = "（必填）" if is_required else ("（全球必填）" if is_global_required else "")
        notes.append(f"{_name(a)}{tag}：{'、'.join(str(v['valueName']) for v in values)}")
    return maps, notes


def fill_attributes(llm: ChatModel, attributes: list[dict], site: str, brief: dict, hint: str = "") -> tuple[dict, list[str]]:
    """返回 (妙手 attributeMaps, 给人看的属性说明)。"""
    spec = attribute_specs(attributes, site)
    if not spec:
        return {}, []
    reply = _ask(
        llm,
        f"为商品填写类目属性。商品资料：{brief}\n\n属性列表：{spec}\n\n"
        + (f"老板和审核人之前的意见（与属性有关的必须照办，老板指定的属性值原样使用）：{hint}\n\n" if hint else "")
        +
        "规则：只能依据商品资料填写，不要编造。\n"
        "必填属性：优先从选项里选最符合的 valueId；选项里没有合适的、且该属性可自填时，用 text 填繁体中文的值；实在无法判断时选“其他”。\n"
        "全球必填属性（跨境发布第一步全球商品可能校验）：只要货源资料里有明确依据（例如尺寸、连接方式）就尽量按规则填写（无选项且可自填时用 text 填写）；明显属于其他国家专属认证或无依据时（例如巴西 ANATEL 注册号）留空。\n"
        "选填属性：商品资料里有明确依据、且选项里有对应值时才选；没有依据就不要出现在输出里。\n"
        '只输出 json：{"属性的attributeId": {"valueIds": [选项的valueId], "text": "自填值，没有则为空字符串"}}',
    )
    return build_attribute_maps(attributes, site, reply)


def resolve(llm: ChatModel, site: str, global_shop_id: int, brief: dict, hint: str = "") -> dict:
    cid, path = choose_category(llm, ops.category_tree(site), brief, hint)
    maps, notes = fill_attributes(llm, ops.category_attributes(cid, global_shop_id), site, brief, hint)
    return {"cid": cid, "category_path": path, "attribute_maps": maps, "attribute_notes": notes}
