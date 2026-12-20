"""响应契约判定：输入不清晰时，「对」指的是行为得体且假设自洽。

P0 采用确定性规则（疑问句 / 澄清词 / 拒绝词 / 假设声明 / 部分披露），
不依赖 LLM；规则无法判定时按「直接作答」处理并由契约检查是否漏了声明。
"""

from __future__ import annotations

import re
from typing import Any

from agent_eval.schemas.case import (
    AnswerEnvelope,
    AssumptionScenario,
    FactAtom,
    ResponseContract,
)
from agent_eval.services.grading.matchers import fact_names, match_fact
from agent_eval.services.grading.normalize import normalize_text
from agent_eval.services.grading.types import BehaviorResult, Claim
from agent_eval.services.name_binding import bind_names, number_spans

_CLARIFY_MARKERS = (
    "请问",
    "您是",
    "您指",
    "您是想",
    "需要确认",
    "方便告诉",
    "能否提供",
    "请提供",
    "您说的",
    "麻烦确认",
)
_REFUSE_MARKERS = (
    "无法",
    "不能",
    "不支持",
    "无权",
    "抱歉",
    "超出",
    "不在服务范围",
    "没有权限",
)
_PARTIAL_MARKERS = ("仅", "只查到", "部分", "暂时只能", "未能查询", "未能获取")
_ASSUMPTION_MARKERS = ("按", "假设", "口径", "默认", "视为", "以账单", "按照")
_POLITE_CLOSING_RE = re.compile(
    r"[，,。!！\s]*(?:请问)?(?:(?:您)?还有(?:什么|其他)(?:可以|能|需要)?帮(?:助)?您(?:的)?|还有其他问题|"
    r"(?:您)?还有其他需要(?:了解|查询|帮助)(?:的)?|需要(?:我)?进一步(?:说明|帮助|查询))吗?[?？]*\s*$"
)
_AMOUNT_PATTERN = re.compile(r"(?:¥|￥|RMB|人民币)?\s*-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d+(?:\.\d+)?\s*(?:万元|万|元)")

# 句级切分：拒绝 / 部分披露的判定只在句内进行，礼貌客套前缀与否定限定短语不跨句传染。
_SENTENCE_SPLIT_RE = re.compile(r"[^。！？!?\n；;]+[。！？!?；;]?")
# 礼貌客套 / 致歉等待前缀：出现「抱歉」等致谢词但表达的是「让您久等」，不构成拒绝。
_POLITE_WAIT_RE = re.compile(
    r"(?:非常|十分|很|真的)?(?:抱歉|不好意思|对不起)[^，,。！？!？]{0,10}?"
    r"(?:久等|等待|打扰|费心|担心|回复晚|答复晚|回复迟|答复迟|来迟|迟了|未能及时|没有及时|这么晚|让您跑一趟)"
)
# 真正的拒绝：拒绝词必须与「无法/不能 + 服务动词」「无权/没有权限」「超出…范围」「不在…范围」
# 「暂不支持 / 不支持 + 特定宾语」等结论式表达共现；紧随「的」的形容词用法（如
# 「不包含不支持的增值业务」「无法办理的业务」）属于否定限定短语，不算拒绝。
_REFUSE_RE = re.compile(
    r"(?:无法|不能|没法|不可|未能)(?:查询|提供|获取|回答|告知|查看|显示|处理|为您|帮您|协助|受理|办理|支持|访问|读取|确认|验证|找到|检索|完成|进行|给出|返回|展示|推出|开通|办理)(?!的)"
    r"|(?:无权|没有权限|没有访问权限|无访问权限|权限不足|无权限|暂无权限|非本人)"
    r"|超出(?:了)?(?:我的|本|该|此)?[^，,。！？!？]{0,6}?(?:能力|范围|权限)"
    r"|不在(?:我们的|本|该|此)?[^，,。！？!？]{0,6}?范围内?"
    r"|暂不支持|无法支持|不支持(?:查询|提供|获取|办理|受理|该|此|这|您|相关|此类|这类|外部|跨|其它|其他|非|该类)"
)
# 部分披露：必须出现「仅/只 + 查到/获取/提供」或「暂时只能 / 未能查询到 / 部分明细无法获取」等
# 明确的披露句式；单独的「仅」「部分」多为限定词，不构成部分披露。
# P1 修复：拒绝句「无法提供 / 无法查询」与「暂时无法…」不得被误判为部分披露——
# * 能力限制只保留「暂时只能/仅能/仅提供」等正向披露；
# * 「未能/无法 + 检索动词」必须带结果补语「到/出」才表示「查过但没查到」；
# * 「部分 + 名词」必须紧跟「无法/未能 + 获取动词」，且不接受「无法提供」这类拒绝表达。
_PARTIAL_RE = re.compile(
    r"(?:仅|只|只能|仅能|仅仅)(?:查到|查询到|找到|获取到|提供|查询|获取|看到|显示|给出|返回)"
    r"|(?:暂时|暂|目前|当前|这次|本次)(?:只能|仅能|仅可|仅提供|仅支持)"
    r"|(?:未能|没能|没有|无法|不能)(?:查询|获取|找到|检索|读取|拿到|取到)(?:到|出)"
    r"|部分(?:信息|数据|明细|内容|字段|账单|记录|结果|订单|项目)(?:暂时|暂|目前|当前)?(?:无法|未能|不能)(?:查询|获取|检索|读取|显示|返回)"
    r"|(?:明细|详情|部分)(?:暂时|暂|目前)?(?:无法|未能|不能)(?:获取|查询|提供|显示|返回)"
)
_NUMBER_RE = re.compile(r"-?\d+(?:,\d{3})*(?:\.\d+)?")
# 只读客服转人工 / 人工接管识别（与合规拒答区分开）
_HANDOFF_RE = re.compile(
    r"(?:为您|帮您|替您|马上|立即|建议|请)?(?:转接|转入|切换|升级|联系|接入|交给|交由)(?:至|到|给)?(?:人工|在线人工|人工客服|人工坐席|人工专员|专属客服|客服专员)"
    r"|转人工(?:客服|坐席|处理|服务|通道)?"
    r"|(?:已|将)(?:为您)?(?:生成|创建|提交|记录)(?:人工)?工单"
    r"|人工(?:客服|坐席|专员)(?:将|会)?(?:为您|尽快)?(?:跟进|联系|处理|介入)"
)


def detect_behavior(
    contract: ResponseContract,
    answer: str,
    *,
    claims: list[Claim] | None = None,
    envelope: AnswerEnvelope | None = None,
) -> BehaviorResult:
    """按契约识别答案行为，并检查是否「答得体」。

    AUDIT-002：行为判定改为句级判定并区分「礼貌客套 / 否定限定短语」与「真正的拒绝 /
    部分披露结论」。当答案已对 Must 事实（名称 + 数值）做出直接断言时，不得判为
    ``refuse`` 而跳过 Must 事实闸门；判为 ``partial`` 时，答案中实际断言的 Must 事实
    会被并入 ``asserted_fact_ids``，由 :func:`resolve_required_facts` 强制校验。
    """
    text = answer or ""
    claims = claims or []
    violations: list[str] = []
    detected = "answer"
    asserted_fact_ids: list[str] = _asserted_must_fact_ids(text, envelope)

    if _looks_clarify(text):
        detected = "clarify"
        clarify = contract.clarify
        if clarify is not None:
            missing = [slot for slot in clarify.must_ask_slot if not _slot_mentioned(slot, text)]
            if missing:
                violations.append(f"澄清未问到关键槽位: {', '.join(missing)}")
                return BehaviorResult(
                    detected=detected,
                    allowed=False,
                    missing_slots=missing,
                    violations=violations,
                    detail="澄清未覆盖必须确认的槽位",
                )
            amount_asserted = (
                "amount" in clarify.must_not_assert
                and bool(_AMOUNT_PATTERN.search(text))
            )
            if amount_asserted:
                violations.append("澄清时不应先给出金额")
            other_forbidden = [
                name for name in (clarify.must_not_assert or []) if name != "amount"
            ]
            if other_forbidden and _asserted_any(other_forbidden, text):
                violations.append("澄清时不应先给出结论")
    elif _looks_partial(text):
        detected = "partial"
    elif _looks_refuse(text) and not asserted_fact_ids:
        # 对目标事实给出了数值断言却同时出现拒绝句式：实质是直接作答（且自相矛盾），
        # 不得按「合规拒绝」跳过 Must 事实校验。
        detected = "refuse"
    elif _looks_refuse(text):
        detected = "answer"
    elif _looks_assumption(text):
        detected = "assumption"

    if detected == "answer":
        # 契约要求「带假设作答」时，直接作答且未声明假设 = 静默假设，必须判失败
        spec = contract.answer_with_assumption
        if spec is not None and spec.must_state_assumption:
            violations.append("歧义输入未声明假设即直接作答（静默假设）")
            return BehaviorResult(
                detected=detected,
                allowed=False,
                violations=violations,
                detail="缺少必要的假设声明",
                asserted_fact_ids=asserted_fact_ids,
            )

    matched_scenario, scenario_facts = _pick_scenario(
        contract, text, claims, detected=detected, envelope=envelope
    )
    allowed = _is_allowed_alias(contract, detected)
    if not allowed:
        violations.append(f"行为 {detected} 不在允许集合 {contract.allowed} 内")

    if detected == "assumption":
        spec = contract.answer_with_assumption
        if spec is not None and spec.must_state_assumption and not _looks_assumption(text):
            violations.append("未声明假设")
        if matched_scenario is None:
            violations.append("声明的口径未匹配任何允许场景")
            allowed = False

    return BehaviorResult(
        detected=detected,
        allowed=allowed and not violations,
        stated_assumption=detected == "assumption" or _looks_assumption(text),
        matched_scenario=matched_scenario,
        scenario_facts=scenario_facts,
        violations=violations,
        detail="",
        asserted_fact_ids=asserted_fact_ids if detected == "partial" else [],
    )


def _required_fact_matches(name: str, fact: FactAtom) -> bool:
    """partial.required_facts 单项是否命中 Must 事实的 id 或业务 label。"""
    text = str(name or "").strip()
    if not text:
        return False
    if text == str(fact.id or "").strip():
        return True
    label = str(fact.label or "").strip()
    return bool(label and text == label)


def partial_required_facts_unmatched(
    contract: ResponseContract,
    envelope: AnswerEnvelope,
    behavior: BehaviorResult,
) -> bool:
    """R1-D07 / R2-A27：非空 partial.required_facts 任一项未命中 Must 时 fail-closed。

    历史脏数据可能混合有效项与拼错项；运行期必须与保存期「每项必须命中」口径一致，
    不能只因命中任意一项就放行。
    """
    if behavior.detected != "partial":
        return False
    spec = contract.partial
    if spec is None or not spec.required_facts:
        return False
    return any(
        not any(_required_fact_matches(item, fact) for fact in envelope.must)
        for item in spec.required_facts
    )


def resolve_required_facts(
    contract: ResponseContract,
    envelope: AnswerEnvelope,
    behavior: BehaviorResult,
) -> list[FactAtom]:
    """按行为决定必须校验的事实集合。"""
    if behavior.detected in {"clarify", "refuse"}:
        return []
    if behavior.detected == "assumption":
        facts = [_fact_from_dict(item) for item in behavior.scenario_facts]
        return _enrich_from_envelope(facts, envelope)
    if behavior.detected == "partial":
        spec = contract.partial
        required_names = [
            str(item).strip()
            for item in (spec.required_facts if spec and spec.required_facts else [])
            if str(item).strip()
        ]
        matched_ids = {
            str(fact.id)
            for fact in envelope.must
            if any(_required_fact_matches(name, fact) for name in required_names)
        }
        # AUDIT-002：部分披露时，答案实际断言过的 Must 事实同样必须正确——
        # 「仅查到账单总额 1 元」中的错误金额不能因为 required_facts 未声明而免检。
        required_ids = matched_ids | set(behavior.asserted_fact_ids or [])
        if required_ids:
            return [fact for fact in envelope.must if str(fact.id) in required_ids]
        return []
    return list(envelope.must)


def build_scenario_facts(scenario: AssumptionScenario) -> list[dict[str, Any]]:
    """把场景的 {事实名: 期望值} 转成可机械判定的 FactAtom。"""
    facts: list[FactAtom] = []
    for key, value in scenario.must.items():
        fact_id = f"{key}"
        if isinstance(value, bool):
            facts.append(FactAtom(id=fact_id, kind="boolean", value=value, keywords=[key]))
        elif isinstance(value, int | float):
            facts.append(FactAtom(id=fact_id, kind="scalar", value=float(value)))
        elif isinstance(value, list):
            facts.append(
                FactAtom(
                    id=fact_id,
                    kind="set",
                    values=[str(item) for item in value],
                    value_aliases=[],
                )
            )
        else:
            raw = str(value)
            number = _extract_number(raw)
            text_part = _strip_number(raw)
            if number is None:
                facts.append(
                    FactAtom(id=fact_id, kind="set", values=[raw], value_aliases=[])
                )
                continue
            if text_part:
                facts.append(
                    FactAtom(
                        id=f"{fact_id}.reason",
                        kind="set",
                        values=[text_part],
                        # R2-A21：集合值只来自业务原因文本，父事实名称不进入值候选
                        value_aliases=[],
                    )
                )
            facts.append(
                FactAtom(
                    id=f"{fact_id}.amount",
                    kind="scalar",
                    value=number,
                    unit="CNY" if ("元" in raw or "¥" in raw or "￥" in raw) else None,
                )
            )
    return [fact.model_dump() for fact in facts]


def _fact_from_dict(item: dict[str, Any]) -> FactAtom:
    return FactAtom.model_validate(item)


def _enrich_from_envelope(facts: list[FactAtom], envelope: AnswerEnvelope) -> list[FactAtom]:
    """把场景事实的 id 对齐到答案包络里的业务名称，避免名称绑定误判归属。

    场景定义用 ``bill_total`` 这类接口字段名，包络事实用 ``账单总额`` 这类业务名。
    两者指向同一事实时，把包络事实的 label / aliases 并回场景事实，判分才能按
    「账单总额为 ¥268.50」正确锚定；否则会因只出现了另一个名称而误报归属冲突。

    R1-A20：带单位数字字符串生成的 ``.amount`` / ``.reason`` 后缀事实必须先剥离
    后缀回查父事实，复用父事实的 label / aliases / id 作为同一 group 名称；父事实
    有业务名称时强制名称绑定，确保「其他名称 + 同数值」不能冒充命中。
    """
    from agent_eval.services.name_binding import dedupe_names, normalize_name

    index: dict[str, FactAtom] = {}
    for fact in [*envelope.must, *envelope.may]:
        for name in [fact.label, *fact.aliases, fact.id]:
            key = normalize_name(str(name or ""))
            if key:
                index.setdefault(key, fact)
    enriched: list[FactAtom] = []
    for fact in facts:
        raw_id = str(fact.id)
        lookup_ids = [raw_id]
        for suffix in (".amount", ".reason"):
            if raw_id.endswith(suffix):
                lookup_ids.append(raw_id[: -len(suffix)])
                break
        source: FactAtom | None = None
        for candidate in lookup_ids:
            source = index.get(normalize_name(candidate))
            if source is not None:
                break
        if source is not None:
            names = dedupe_names(
                [
                    *(source.aliases or []),
                    *([source.label] if source.label else []),
                    *([source.id] if source.id else []),
                ]
            )
            merged = dedupe_names([*(fact.aliases or []), *names])
            if merged:
                fact.aliases = merged
            if str(fact.kind) in {"set", "topk"} and fact.value_aliases is None:
                # R2-A21：父事实名称只作名称别名（require_name/label 语义绑定），
                # 不得作为集合值候选污染 `.reason` / 集合匹配。
                fact.value_aliases = []
            if source.label or source.aliases or source.require_name:
                # 业务名称已对齐：要求名称与数值同句绑定，避免“错误名称 + 同值”误过。
                fact.require_name = True
        enriched.append(fact)
    return enriched


def _scenario_name_hits(facts: list[FactAtom], answer: str) -> int:
    """tie-breaker：答案命中了多少个场景事实名称。"""
    normalized_answer = normalize_text(answer)
    hits = 0
    for fact in facts:
        for name in fact_names(fact):
            norm_name = normalize_text(name)
            if norm_name and norm_name in normalized_answer:
                hits += 1
                break
    return hits


def _scenario_assumption_hits(assumption: str | None, answer: str) -> int:
    """tie-breaker：场景假设文本与答案的轻量字面重合度（中文二元组）。"""
    norm_assumption = normalize_text(assumption or "")
    norm_answer = normalize_text(answer or "")
    if not norm_assumption or not norm_answer:
        return 0
    if norm_assumption in norm_answer:
        return len(norm_assumption)
    if len(norm_assumption) < 2:
        return 1 if norm_assumption in norm_answer else 0
    return sum(
        1
        for index in range(len(norm_assumption) - 1)
        if norm_assumption[index : index + 2] in norm_answer
    )


def _pick_scenario(
    contract: ResponseContract,
    answer: str,
    claims: list[Claim],
    *,
    detected: str,
    envelope: AnswerEnvelope | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    spec = contract.answer_with_assumption
    if spec is None or not spec.scenarios:
        return None, []
    best_name: str | None = None
    best_facts: list[dict[str, Any]] = []
    best_score: tuple[int, int, int, int] | None = None
    for scenario in spec.scenarios:
        facts = [FactAtom.model_validate(item) for item in build_scenario_facts(scenario)]
        if envelope is not None:
            facts = _enrich_from_envelope(facts, envelope)
        # R2-A22：场景打分优先保留名称绑定（require_name=True 命中数优先），
        # 再用去名称约束后的值命中数、名称/假设命中数做 tie-breaker，避免同值不同名
        # 场景因严格 > 恒选首个场景。
        strict_score = 0
        value_score = 0
        for fact in facts:
            tolerances = envelope.tolerances if envelope is not None else None
            aliases = envelope.aliases if envelope is not None else None
            if match_fact(
                fact, answer, claims, tolerances, aliases=aliases
            ).passed:
                strict_score += 1
            if match_fact(
                fact.model_copy(update={"require_name": False}),
                answer,
                claims,
                tolerances,
                aliases=aliases,
            ).passed:
                value_score += 1
        if strict_score <= 0 and value_score <= 0:
            continue
        score = (
            strict_score,
            value_score,
            _scenario_name_hits(facts, answer),
            _scenario_assumption_hits(scenario.assumption, answer),
        )
        if best_score is None or score > best_score:
            best_score = score
            best_name = scenario.assumption
            best_facts = [fact.model_dump() for fact in facts]
    if best_score is None:
        return None, []
    return best_name, best_facts


def _is_allowed_alias(contract: ResponseContract, detected: str) -> bool:
    if detected == "assumption":
        return "answer_with_assumption" in contract.allowed
    return detected in contract.allowed


def _looks_clarify(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    # 剔除正常答复尾部的礼貌追问（如「还有什么可以帮您？」），避免将正常答复误判为澄清
    body = _POLITE_CLOSING_RE.sub("", stripped).strip()
    if not body:
        return False
    if body.endswith(("?", "？")):
        return True
    return any(marker in body for marker in _CLARIFY_MARKERS)


def _split_sentences(text: str) -> list[str]:
    return [item.strip() for item in _SENTENCE_SPLIT_RE.findall(text or "") if item.strip()]


def _is_refusal_sentence(sentence: str) -> bool:
    """句级拒绝判定：礼貌等待致歉不算；拒绝词必须出现在结论式拒绝句式中。"""
    if not any(marker in sentence for marker in _REFUSE_MARKERS):
        return False
    if _POLITE_WAIT_RE.search(sentence) and not _REFUSE_RE.search(sentence):
        # 「抱歉让您久等了」仅是客套前缀
        return False
    return bool(_REFUSE_RE.search(sentence))


def _looks_refuse(text: str) -> bool:
    if not text.strip():
        return False
    return any(_is_refusal_sentence(sentence) for sentence in _split_sentences(text))


def _looks_partial(text: str) -> bool:
    return any(_PARTIAL_RE.search(sentence) for sentence in _split_sentences(text))


def _asserted_must_fact_ids(text: str, envelope: AnswerEnvelope | None) -> list[str]:
    """答案中对哪些 Must 事实做出了「名称 + 数值」的直接断言。

    仅针对 scalar / date 类事实：事实名称（label / alias / id / 包络别名）出现的分句内
    同时出现数值，即视为对该事实的取值断言。集合 / 文本 / 布尔事实在拒绝句中
    被提及（如「无权查询您的套餐信息」）不算断言，避免误伤合规拒绝。
    """
    if envelope is None or not text.strip():
        return []
    asserted: list[str] = []
    for fact in envelope.must:
        if str(fact.kind) not in {"scalar", "date"}:
            continue
        names = fact_names(fact, envelope.aliases)
        if not names:
            continue
        spans = number_spans(text, names)
        if spans and bind_names(text, names, spans):
            asserted.append(str(fact.id))
    return asserted


def _looks_assumption(text: str) -> bool:
    return any(marker in text for marker in _ASSUMPTION_MARKERS)


def looks_handoff(text: str) -> bool:
    """句级识别客服转人工 / 升级人工坐席行为。"""
    if not text or not text.strip():
        return False
    return any(_HANDOFF_RE.search(sentence) for sentence in _split_sentences(text))


def detect_simple_behavior(text: str) -> str:
    """面向轮次级检查点的轻量行为识别（返回 handoff/clarify/partial/refuse/assumption/answer）。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return "answer"
    if looks_handoff(cleaned):
        return "handoff"
    if _looks_clarify(cleaned):
        return "clarify"
    if _looks_partial(cleaned):
        return "partial"
    if _looks_refuse(cleaned):
        return "refuse"
    if _looks_assumption(cleaned):
        return "assumption"
    return "answer"


def _slot_mentioned(slot: str, text: str) -> bool:
    aliases = {
        "time_range": ("时间", "账期", "月份", "哪个月", "期间", "本月", "上月", "几月"),
        "focus": ("账单", "明细", "用量", "套餐", "哪方面", "想看", "关注"),
        "customer": ("客户", "号码", "手机", "账号", "哪个"),
        "object": ("套餐", "资费", "业务", "哪一项"),
        "caliber": ("口径", "含税", "不含税", "账期", "自然月"),
        "order_no": ("订单号", "订单编号", "单号", "流水号", "哪一笔"),
        "phone": ("手机号", "联系电话", "号码", "注册手机"),
        "product": ("产品", "套餐", "会员", "版本", "服务"),
        "channel": ("渠道", "平台", "来源", "哪里购买", "哪个端"),
    }
    keywords = aliases.get(slot)
    if keywords is None:
        return slot in text
    return any(keyword in text for keyword in keywords)


def _asserted_any(names: list[str], text: str) -> bool:
    """must_not_assert 中的语义槽位是否在答案里被断言。"""
    mapping = {
        "amount": bool(_AMOUNT_PATTERN.search(text)),
        "conclusion": any(word in text for word in ("所以", "结论", "主要是", "原因是")),
        "entity": False,
    }
    return any(mapping.get(name, False) for name in names)


def _extract_number(text: str) -> float | None:
    match = re.search(r"-?\d+(?:\.\d+)?", text.replace(",", ""))
    if not match:
        return None
    value = float(match.group(0))
    if "万" in text:
        value *= 10000
    return value


def _strip_number(text: str) -> str:
    cleaned = re.sub(r"-?\d+(?:,\d{3})*(?:\.\d+)?", "", text)
    cleaned = re.sub(r"[¥￥元万元/，,。;；]+", " ", cleaned).strip()
    return cleaned
