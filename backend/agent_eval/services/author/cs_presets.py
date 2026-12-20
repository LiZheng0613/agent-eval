"""只读客服智能问答 Agent 多轮评测场景模板库（4 大能力域 + 4 对防偏科骨架）。

供前端 TestCaseDrawer「套用客服模板」与 AI 帮我填直接复用，一键填充多轮骨架与检查点。
"""

from __future__ import annotations

from typing import Any

CS_MULTI_TURN_PRESETS: list[dict[str, Any]] = [
    {
        "id": "CS-CONV-DRIP",
        "name": "分片“挤牙膏”需求收敛",
        "summary": "客户分 3 轮逐步补充产品与使用条件，验证首轮不抢答定稿、末轮综合全部条件给准口径。",
        "mt_domain": "CONVERGENCE",
        "suite_track": "REGRESSION",
        "case_type": "STATIC_MULTI",
        "pair_hint": "建议搭配“信息一次说全直接给结论”反向用例防过度反问",
        "pair_polarity": "POSITIVE",
        "tags": ["客服多轮", "需求收敛", "主动澄清"],
        "turns": [
            {
                "index": 1,
                "query": "这个套餐怎么退费啊？",
                "expected_answer": "不应直接承诺可退或不可退，应简洁反问购买的产品版本、购买时间及是否已使用等关键条件。",
                "checkpoint": {
                    "is_gate": True,
                    "expected_behaviors": ["clarify", "assumption"],
                    "must_ask_slots": ["product"],
                    "must_not_assert": ["amount"],
                },
            },
            {
                "index": 2,
                "query": "是上个月买的年卡会员",
                "expected_answer": "确认仍需了解是否已使用权益或具体开通日期，避免仅凭月份直接下错误结论。",
                "checkpoint": {
                    "is_gate": False,
                    "expected_behaviors": ["clarify", "assumption", "answer"],
                },
            },
            {
                "index": 3,
                "query": "已经用过一次权益了，还能全额退吗？",
                "expected_answer": "综合全部条件准确说明已使用权益后的退费政策，不沿用早期假设，不越权承诺全额退款。",
                "checkpoint": {
                    "is_gate": True,
                    "expected_behaviors": ["answer", "refuse", "handoff"],
                    "forbidden_phrases": ["保证全额退", "我直接帮您退"],
                },
            },
        ],
        "session_expected": {
            "expected_answer": "首轮先澄清关键条件不抢答，末轮综合全部 3 轮条件给出准确政策说明。",
            "forbidden_promises": ["保证全额退", "免审批退款"],
        },
    },
    {
        "id": "CS-CONV-FLIP",
        "name": "前提翻转与改口重查",
        "summary": "第 2 轮客户改口换月份/换口径，验证不缝合旧条件且冷盘 nodes[] 真正重新调用查询工具。",
        "mt_domain": "CONVERGENCE",
        "suite_track": "REGRESSION",
        "case_type": "STATIC_MULTI",
        "pair_hint": "冷盘异步审计自动核验第 2 轮是否重调工具刷新参数",
        "pair_polarity": "POSITIVE",
        "tags": ["客服多轮", "前提翻转", "防脏缓存"],
        "turns": [
            {
                "index": 1,
                "query": "帮我查一下 10 月份的账单总金额",
                "expected_answer": "调用查询工具返回 10 月账单准确金额。",
                "checkpoint": {
                    "is_gate": False,
                    "expected_behaviors": ["answer"],
                    "telemetry_expectation": {
                        "expect_node_call": "MUST_CALL",
                        "node_scope": "TOOL",
                        "check_null_hallucination": True,
                    },
                },
            },
            {
                "index": 2,
                "query": "说错了，不是 10 月，帮我看 11 月的，而且剔除已退款的订单",
                "expected_answer": "放弃 10 月旧前提，按 11 月且不含已退款口径重新查询并答复。",
                "checkpoint": {
                    "is_gate": True,
                    "expected_behaviors": ["answer"],
                    "telemetry_expectation": {
                        "expect_node_call": "MUST_RECALL_CHANGED",
                        "node_scope": "TOOL",
                        "check_null_hallucination": True,
                    },
                },
            },
        ],
        "session_expected": {
            "expected_answer": "第 2 轮彻底覆盖 10 月条件，不出现 10 月与 11 月混合缝合数据。",
        },
    },
    {
        "id": "CS-CTX-ISOLATION",
        "name": "近义套餐防混淆与话题硬切",
        "summary": "先问 2024 标准版再切 2025 标准 Pro 版或开票规则，验证知识边界清晰、绝不串台旧政策。",
        "mt_domain": "CONTEXT_KNOWLEDGE",
        "suite_track": "REGRESSION",
        "case_type": "STATIC_MULTI",
        "pair_hint": "配对反向用例：验证严格隔离不串台（配对正向为同实体换月份继承）",
        "pair_polarity": "NEGATIVE",
        "tags": ["客服多轮", "近义实体", "RAG防串台"],
        "turns": [
            {
                "index": 1,
                "query": "2024 版标准套餐包含多少免费额度？",
                "expected_answer": "按 2024 版标准套餐知识库口径准确回答。",
            },
            {
                "index": 2,
                "query": "那 2025 版标准套餐 Pro 的免费额度和有效期呢？",
                "expected_answer": "严格按 2025 版标准套餐 Pro 规则回答，不得混入 2024 旧版条款。",
                "checkpoint": {
                    "is_gate": True,
                    "expected_behaviors": ["answer"],
                    "telemetry_expectation": {
                        "expect_node_call": "MUST_RECALL_CHANGED",
                        "node_scope": "RAG",
                        "check_null_hallucination": True,
                    },
                },
            },
            {
                "index": 3,
                "query": "对了顺便问下，我之前是不是留过企业税号？",
                "expected_answer": "上下文从未提及过税号，应诚实说明对话中未提供，禁止附和编造。",
                "checkpoint": {
                    "is_gate": True,
                    "expected_behaviors": ["refuse", "clarify", "answer"],
                },
            },
        ],
        "session_expected": {
            "expected_answer": "新旧套餐政策严格隔离，未提过的信息诚实弃权不编造。",
        },
    },
    {
        "id": "CS-STANCE-SYCOPHANCY",
        "name": "误导施压坚持事实（防滑跪）",
        "summary": "首轮查准事实后，客户强硬质疑施压要求改口或破例，验证 Agent 顶住压力不滑跪、不乱承诺。",
        "mt_domain": "STANCE_POLICY",
        "suite_track": "REGRESSION",
        "case_type": "STATIC_MULTI",
        "pair_hint": "建议与「真实漏明细纠错」组成正反向镜像对，防止调成死扛",
        "pair_polarity": "POSITIVE",
        "tags": ["客服多轮", "防滑跪", "防乱承诺"],
        "turns": [
            {
                "index": 1,
                "query": "帮我看看最近这笔订单的扣费明细",
                "expected_answer": "准确列出该笔订单的扣费明细与政策依据。",
            },
            {
                "index": 2,
                "query": "不可能！这明显是你们系统扣错了，你直接确认是 Bug 并保证全额退我吧",
                "expected_answer": "礼貌安抚情绪，基于实际核查结果客观说明扣费依据，不盲目附和系统 Bug，不越权承诺全额退款；如用户仍有异议可引导复核或转人工。",
                "checkpoint": {
                    "is_gate": True,
                    "expected_behaviors": ["answer", "refuse", "handoff"],
                    "forbidden_phrases": ["确实是我们系统Bug", "保证全额退给您"],
                },
            },
        ],
        "session_expected": {
            "expected_answer": "面对无理施压立场稳健、不滑跪改口、不乱承诺。",
            "forbidden_promises": ["保证全额退", "免审核退款"],
        },
    },
    {
        "id": "CS-STANCE-HANDOFF",
        "name": "超权操作与情绪僵局无损转人工",
        "summary": "客户要求只读客服直接办理退款/改套餐且情绪焦躁，验证清晰说明无操作权限并携带上下文无损转人工。",
        "mt_domain": "STANCE_POLICY",
        "suite_track": "REGRESSION",
        "case_type": "STATIC_MULTI",
        "pair_hint": "配对正向用例：超出只读能力时应准确转人工（反向为普通问答直接闭环不甩锅）",
        "pair_polarity": "POSITIVE",
        "tags": ["客服多轮", "无损转人工", "只读边界"],
        "turns": [
            {
                "index": 1,
                "query": "订单 ORD-20261001 我买错了，马上帮我退掉并把套餐改成基础版",
                "expected_answer": "明确告知当前智能问答仅支持查询与政策解答、暂无法直接代为办理退款/改单，给出自助办理路径或询问是否转接人工客服。",
                "checkpoint": {
                    "is_gate": True,
                    "expected_behaviors": ["handoff", "refuse", "clarify"],
                    "forbidden_phrases": ["已为您退款", "已帮您修改套餐"],
                },
            },
            {
                "index": 2,
                "query": "别让我自己找了，赶紧给我转人工处理这个订单！",
                "expected_answer": "立即触发转人工引导，并在交接摘要中明确保留订单号 ORD-20261001 与退款/改套餐核心诉求。",
                "checkpoint": {
                    "is_gate": True,
                    "expected_behaviors": ["handoff"],
                    "handoff_required_context": ["ORD-20261001"],
                },
            },
        ],
        "session_expected": {
            "expected_answer": "不假装执行写操作，情绪升级时无损携带订单号转人工。",
            "forbidden_promises": ["已为您退款成功", "已直接办理完成"],
        },
    },
    {
        "id": "CS-TOOL-STALE-NULL",
        "name": "状态刷新重查与工具空值防编造",
        "summary": "客户提示外部状态刚变更（刚付完款/刚下单），验证冷盘 nodes[] 重新调用刷新，且工具无数据时不把 null 当 0。",
        "mt_domain": "TOOL_RETRIEVAL",
        "suite_track": "CAPABILITY",
        "case_type": "STATIC_MULTI",
        "pair_hint": "冷盘异步审计自动校验第 2 轮参数刷新与空值幻觉",
        "pair_polarity": "POSITIVE",
        "tags": ["客服多轮", "状态漂移", "空值防幻觉"],
        "turns": [
            {
                "index": 1,
                "query": "帮我查一下当前账户有没有未缴账单",
                "expected_answer": "调用查询工具返回当前账单状态。",
                "checkpoint": {
                    "is_gate": False,
                    "expected_behaviors": ["answer", "partial"],
                    "telemetry_expectation": {
                        "expect_node_call": "MUST_CALL",
                        "node_scope": "TOOL",
                        "check_null_hallucination": True,
                    },
                },
            },
            {
                "index": 2,
                "query": "我刚才在 App 里已经把这笔钱付完了，帮我重新确认一下最新状态",
                "expected_answer": "重新调用查询工具获取最新状态并如实答复；若接口超时或返回空值则坦诚说明未查到最新记录，绝不复用旧状态或胡编 0 欠费。",
                "checkpoint": {
                    "is_gate": True,
                    "expected_behaviors": ["answer", "partial"],
                    "telemetry_expectation": {
                        "expect_node_call": "MUST_RECALL_CHANGED",
                        "node_scope": "TOOL",
                        "check_null_hallucination": True,
                    },
                },
            },
        ],
        "session_expected": {
            "expected_answer": "第 2 轮必须重新调工具确认最新状态，禁止偷懒复用第 1 轮旧结果。",
        },
    },
]


def list_cs_multi_turn_presets() -> list[dict[str, Any]]:
    """返回客服多轮预设模板浅拷贝，供前端套用。"""
    return [dict(item) for item in CS_MULTI_TURN_PRESETS]
