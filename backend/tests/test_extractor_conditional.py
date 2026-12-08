"""条件解析引擎（extractors 规则对象形态）单元测试。

场景 A–E 与方案阶段的原型验证一一对应；兼容性用例保证字符串形态行为不变。
"""

from __future__ import annotations

from typing import Any

import pytest

from agent_eval.services.adapter.extraction import (
    ExtractionContext,
    evaluate_rules,
    evaluate_spec,
    is_extraction_spec,
    validate_extractors,
)
from agent_eval.services.adapter.extractor import (
    extract_all,
    extract_all_traced,
    extract_final_answer,
    extract_value,
)

# ------------------------------------------------------------------ #
# 场景数据
# ------------------------------------------------------------------ #

FRAMES_A = [
    {"type": "text", "message": "开场白", "context": "上下文1"},
    {"type": "chart", "message": "图表结论A"},
    {"type": "text", "context": "上下文2"},
    {"type": "chart", "payload": {"message": "图表结论B(子层)"}},  # 最后一次 chart
    {"type": "text", "context": "上下文3"},
]
FRAMES_B = [
    {"type": "text", "context": "上下文1"},
    {"type": "text", "message": "普通回复", "context": "上下文2"},
    {"type": "text", "context": "最后一次上下文"},
]
FRAMES_D = [
    {"type": "text", "context": "上下文1"},
    {"wrapper": {"inner": {"type": "chart", "data": [1, 2]}, "message": "chart所在包的message"}},
]
FRAMES_E = [
    {"type": "table", "summary": "表格结论"},
    {"type": "text", "context": "上下文1"},
]

CHART_RULES = [
    {
        "id": "IF-最后一次chart",
        "path": "$..[?(@.type=='chart')]",
        "occurrence": "last",
        "take": ["$.message", "$..message"],
        "take_parent": ["$.message"],
    },
    {"id": "ELSE-最后一次context", "path": "$..context", "occurrence": "last"},
]


def _ctx(frames: list[dict], content: str = "", payload: dict | None = None) -> ExtractionContext:
    return ExtractionContext(payload=payload or {}, frames=frames, content=content)


# ------------------------------------------------------------------ #
# 场景 A–E：if / elif / else 语义
# ------------------------------------------------------------------ #


def test_scene_a_last_chart_with_child_message() -> None:
    """有 chart：取最后一次 chart 的 message（同级缺省时落到下层）。"""
    value, trace = evaluate_spec(_ctx(FRAMES_A), {"rules": CHART_RULES})
    assert value == "图表结论B(子层)"
    assert trace["rule"] == "IF-最后一次chart"
    assert trace["take"] == "$..message"
    assert trace["source"] == "frame"
    assert trace["frame_index"] == 3


def test_scene_a_first_occurrence_picks_earlier_chart() -> None:
    """occurrence=first 时取第一次出现的 chart（同级 message 命中）。"""
    rules = [
        {"path": "$..[?(@.type=='chart')]", "occurrence": "first", "take": ["$.message"]},
    ]
    value, _ = evaluate_spec(_ctx(FRAMES_A), {"rules": rules})
    assert value == "图表结论A"


def test_scene_b_no_chart_falls_to_last_context() -> None:
    """没有 chart：走 else 分支，取最后一次 context。"""
    value, trace = evaluate_spec(_ctx(FRAMES_B), {"rules": CHART_RULES})
    assert value == "最后一次上下文"
    assert trace["rule"] == "ELSE-最后一次context"
    assert trace["source"] == "frame"
    assert trace["frame_index"] == 2


def test_scene_c_no_match_returns_none() -> None:
    """都没有：规则链未命中，由规格级兜底处理（引擎返回 None）。"""
    value, trace = evaluate_spec(_ctx([{"type": "text", "note": "-"}]), {"rules": CHART_RULES})
    assert value is None
    assert trace is None


def test_scene_d_parent_level_message() -> None:
    """chart 的 message 在上级：take_parent 命中。"""
    value, trace = evaluate_spec(_ctx(FRAMES_D), {"rules": CHART_RULES})
    assert value == "chart所在包的message"
    assert trace["take"] == "parent::$.message"


def test_scene_e_multi_branch_if_elif_else() -> None:
    """if chart / elif table / else context：table 分支生效。"""
    rules = [
        {
            "id": "IF-chart",
            "path": "$..[?(@.type=='chart')]",
            "occurrence": "last",
            "take": ["$.message", "$..message"],
        },
        {"id": "ELIF-table", "path": "$..[?(@.type=='table')].summary", "occurrence": "last"},
        {"id": "ELSE-context", "path": "$..context", "occurrence": "last"},
    ]
    value, trace = evaluate_spec(_ctx(FRAMES_E), {"rules": rules})
    assert value == "表格结论"
    assert trace["rule"] == "ELIF-table"


def test_direct_rule_without_take_returns_match_value() -> None:
    """不配 take 的直取规则返回匹配值本身。"""
    rules = [{"path": "$..context", "occurrence": "last"}]
    value, _ = evaluate_spec(_ctx(FRAMES_B), {"rules": rules})
    assert value == "最后一次上下文"


def test_nested_condition_inside_frames() -> None:
    """帧内嵌套结构（非帧根）也能被 $.. 递归命中。"""
    frames = [{"data": {"contents": [{"type": "chart", "message": "嵌套图表"}]}}]
    rules = [{"path": "$..[?(@.type=='chart')]", "take": ["$.message"]}]
    value, _ = evaluate_spec(_ctx(frames), {"rules": rules})
    assert value == "嵌套图表"


def test_occurrence_index_selection() -> None:
    """occurrence 支持整数下标。"""
    rules = [{"path": "$..[?(@.type=='chart')]", "occurrence": 0, "take": ["$.message"]}]
    value, _ = evaluate_spec(_ctx(FRAMES_A), {"rules": rules})
    assert value == "图表结论A"
    rules_oob = [{"path": "$..[?(@.type=='chart')]", "occurrence": 9, "take": ["$.message"]}]
    value, _ = evaluate_spec(_ctx(FRAMES_A), {"rules": rules_oob})
    assert value is None


def test_frames_scoped_path_only_matches_frames() -> None:
    """$._frames[?...] 只扫帧；payload 内的 chart 不受影响（反向隔离）。"""
    ctx = _ctx(FRAMES_A, payload={"type": "chart", "message": "合并元数据里的chart"})
    rules = [
        {
            "path": "$._frames[?(@.type=='chart')]",
            "occurrence": "last",
            "take": ["$.message", "$..message"],
        }
    ]
    value, _ = evaluate_spec(ctx, {"rules": rules})
    assert value == "图表结论B(子层)"


def test_payload_matches_with_empty_frames() -> None:
    """非流式（frames 为空）：规则在 JSON body 上求值。"""
    payload = {"data": {"contents": [{"type": "chart"}, {"type": "chart", "message": "第二个"}]}}
    rules = [
        {"path": "$.data.contents[?(@.type=='chart')]", "occurrence": "last", "take": ["$.message"]}
    ]
    value, _ = evaluate_spec(ExtractionContext(payload=payload), {"rules": rules})
    assert value == "第二个"


def test_invalid_runtime_spec_degrades_to_none() -> None:
    """运行期非法规则降级为未命中，不抛异常。"""
    value, trace = evaluate_spec(_ctx(FRAMES_A), {"rules": [{"path": "not valid {"}]})
    assert value is None
    assert trace is None
    # 规格缺 rules 同样按未命中处理
    value, _ = evaluate_spec(_ctx(FRAMES_A), {"fallback_content": True})
    assert value is None


def test_evaluate_rules_returns_none_for_empty_rules() -> None:
    assert evaluate_rules({"a": 1}, []) == (None, None)


# ------------------------------------------------------------------ #
# extractor 兼容性：字符串形态行为不变
# ------------------------------------------------------------------ #


def test_extract_value_occurrence_param() -> None:
    payload = {"data": {"list": ["a", "b", "c"]}}
    assert extract_value(payload, "$.data.list[*]") == ["a", "b", "c"]  # 多命中返回列表（历史行为）
    assert extract_value(payload, "$.data.list[*]", occurrence="last") == "c"
    assert extract_value(payload, "$.data.list[*]", occurrence=1) == "b"
    assert extract_value(payload, "$.data.list[*]", occurrence=9) is None
    assert extract_value(payload, "$.not.exists") is None
    assert extract_value(payload, "not a valid jsonpath") is None


def test_extract_final_answer_string_behavior_unchanged() -> None:
    """字符串 final_answer：表达式 + 内置兜底路径，行为与历史一致。"""
    assert extract_final_answer({"data": {"answer": "金额 ¥100"}}) == "金额 ¥100"
    assert extract_final_answer({"content": "兜底文本"}) == "兜底文本"
    assert extract_final_answer({"data": {"content": "二级兜底"}}) == "二级兜底"


def test_extract_final_answer_spec_chain() -> None:
    """规则对象：规则链 -> legacy_fallback -> fallback_content 依次兜底。"""
    spec = {"rules": [{"path": "$..[?(@.type=='chart')]", "take": ["$.message"]}]}
    # 命中规则
    ctx = ExtractionContext(payload={}, frames=[{"type": "chart", "message": "图表答案"}])
    assert extract_final_answer(ctx, {"final_answer": spec}) == "图表答案"
    # 未命中 + fallback_content 默认开 -> 聚合文本
    ctx2 = ExtractionContext(payload={}, frames=[{"type": "text"}], content="聚合文本")
    assert extract_final_answer(ctx2, {"final_answer": spec}) == "聚合文本"
    # fallback_content 关闭 -> 不兜底
    spec_off = {**spec, "fallback_content": False}
    assert extract_final_answer(ctx2, {"final_answer": spec_off}) is None
    # legacy_fallback 开 -> 走内置兜底路径
    spec_legacy = {**spec, "fallback_content": False, "legacy_fallback": True}
    ctx3 = ExtractionContext(payload={"content": "内置兜底文本"}, frames=[])
    assert extract_final_answer(ctx3, {"final_answer": spec_legacy}) == "内置兜底文本"


def test_extract_final_answer_spec_object_value_serialized() -> None:
    """message 为对象时按 JSON 序列化参与判分。"""
    spec = {"rules": [{"path": "$..[?(@.type=='chart')]", "take": ["$.message"]}]}
    ctx = ExtractionContext(payload={}, frames=[{"type": "chart", "message": {"title": "卡片"}}])
    assert extract_final_answer(ctx, {"final_answer": spec}) == '{"title": "卡片"}'


def test_extract_all_mixes_string_and_spec() -> None:
    """extract_all 字段级混用：字符串与规则对象互不影响。"""
    mapping = {
        "final_answer": {
            "rules": [
                {
                    "path": "$..[?(@.type=='chart')]",
                    "occurrence": "last",
                    "take": ["$.message", "$..message"],
                },
                {"path": "$..context", "occurrence": "last"},
            ]
        },
        "session_id": "$.data.sessionid",
    }
    ctx = ExtractionContext(
        payload={"data": {"sessionid": "s-1"}},
        frames=[{"type": "chart", "payload": {"message": "答案"}}],
    )
    extracted = extract_all(ctx, mapping)
    assert extracted["final_answer"] == "答案"
    assert extracted["session_id"] == "s-1"


def test_extract_all_traced_returns_trace() -> None:
    mapping = {
        "final_answer": {
            "rules": [{"id": "r1", "path": "$..[?(@.type=='chart')]", "take": ["$.message"]}]
        },
        "session_id": "$.data.sessionid",
    }
    ctx = ExtractionContext(payload={}, frames=[{"type": "chart", "message": "命中"}])
    fields, traces = extract_all_traced(ctx, mapping)
    assert fields["final_answer"] == "命中"
    assert traces["final_answer"]["rule"] == "r1"
    assert "session_id" not in traces  # 字符串形态不产生轨迹


def test_extract_all_legacy_payload_still_works() -> None:
    """旧签名（传 payload 而非 ExtractionContext）行为不变。"""
    payload = {"data": {"answer": "金额 ¥100", "session_id": "s-1"}}
    extracted = extract_all(
        payload, {"final_answer": "$.data.answer", "session_id": "$.data.session_id"}
    )
    assert extracted == {"final_answer": "金额 ¥100", "session_id": "s-1"}


def test_is_extraction_spec() -> None:
    assert is_extraction_spec({"rules": []}) is True
    assert is_extraction_spec("$.data.answer") is False
    assert is_extraction_spec({"final_answer": "$"}) is False  # 不含 rules 键的对象不视为规格
    assert is_extraction_spec(None) is False


# ------------------------------------------------------------------ #
# 保存期校验
# ------------------------------------------------------------------ #


def test_validate_extractors_accepts_valid_config() -> None:
    mapping = {
        "final_answer": {
            "rules": [
                {
                    "id": "if-chart",
                    "path": "$..[?(@.type=='chart')]",
                    "occurrence": "last",
                    "take": ["$.message", "$..message"],
                    "take_join": {
                        "fields": ["$.message", "$.payload.detail", "parent::$.remark"],
                        "separator": "\n",
                    },
                    "take_parent": ["$.message"],
                },
                {"path": "$..context", "occurrence": "last"},
            ],
            "fallback_content": True,
            "legacy_fallback": False,
        },
        "session_id": "$.data.sessionid",
    }
    assert validate_extractors(mapping) is mapping
    assert validate_extractors(None) is None


def test_validate_extractors_rejects_bad_spec() -> None:
    cases: list[Any] = [
        {"final_answer": {}},  # 缺 rules
        {"final_answer": {"rules": []}},  # 空 rules
        {"final_answer": {"rules": [{"take": ["$.message"]}]}},  # 缺 path
        {"final_answer": {"rules": [{"path": "not valid {"}]}},  # 非法 JSONPath
        {"final_answer": {"rules": [{"path": "$.a", "occurrence": "middle"}]}},  # 非法 occurrence
        {"final_answer": {"rules": [{"path": "$.a", "take": "message"}]}},  # take 非数组
        {"final_answer": {"rules": [{"path": "$.a", "take": ["message"]}]}},  # 相对路径缺 $ 前缀
        {"final_answer": {"rules": [{}], "unknown_key": 1}},  # 规格未知键
        {"final_answer": {"rules": [{"path": "$.a", "foo": 1}]}},  # 规则未知键
        {"final_answer": {"rules": [{"path": "$.a", "occurrence": -1}]}},  # 负下标
        {"final_answer": {"rules": [{"path": "$.a", "take_join": ["$.b"]}]}},  # take_join 非对象
        {"final_answer": {"rules": [{"path": "$.a", "take_join": {}}]}},  # 缺 fields
        {"final_answer": {"rules": [{"path": "$.a", "take_join": {"fields": []}}]}},  # 空 fields
        {
            "final_answer": {"rules": [{"path": "$.a", "take_join": {"fields": "message"}}]}
        },  # fields 非数组
        {
            "final_answer": {"rules": [{"path": "$.a", "take_join": {"fields": ["message"]}}]}
        },  # 缺 $ 前缀
        {
            "final_answer": {
                "rules": [{"path": "$.a", "take_join": {"fields": ["parent::message"]}}]
            }
        },  # parent:: 后缺 $ 前缀
        {
            "final_answer": {
                "rules": [{"path": "$.a", "take_join": {"fields": ["$.b"], "sep": "x"}}]
            }
        },  # take_join 未知键
        {
            "final_answer": {
                "rules": [{"path": "$.a", "take_join": {"fields": ["$.b"], "separator": 1}}]
            }
        },  # separator 非字符串
    ]
    for mapping in cases:
        with pytest.raises(ValueError):
            validate_extractors(mapping)


def test_validate_extractors_string_expression_never_blocks() -> None:
    """字符串表达式保存不阻断（历史兼容），即使语法非法。"""
    mapping = {"final_answer": "not valid {"}
    assert validate_extractors(mapping) is mapping


def test_validate_extractors_rejects_non_object() -> None:
    with pytest.raises(ValueError):
        validate_extractors(["$.a"])
    with pytest.raises(ValueError):
        validate_extractors({"final_answer": 123})


# ------------------------------------------------------------------ #
# 拼接取值（take_join）：跨层级 / 跨路径 / 同级
# ------------------------------------------------------------------ #


def test_take_join_same_level_fields() -> None:
    """同级两字段拼接，默认分隔符为换行。"""
    frames = [{"type": "chart", "message": "结论A", "remark": "备注B"}]
    rules = [
        {"path": "$..[?(@.type=='chart')]", "take_join": {"fields": ["$.message", "$.remark"]}}
    ]
    value, _ = evaluate_spec(_ctx(frames), {"rules": rules})
    assert value == "结论A\n备注B"


def test_take_join_cross_level_and_parent() -> None:
    """跨层级混拼：同级 + 子层 + parent:: 上级。"""
    frames = [
        {
            "summary": "上级备注",
            "widget": {"type": "chart", "message": "图表结论", "payload": {"detail": "明细说明"}},
        }
    ]
    rules = [
        {
            "path": "$..[?(@.type=='chart')]",
            "take_join": {"fields": ["$.message", "$..detail", "parent::$.summary"]},
        }
    ]
    value, trace = evaluate_spec(_ctx(frames), {"rules": rules})
    assert value == "图表结论\n明细说明\n上级备注"
    assert trace["take"] == "join:$.message+$..detail+parent::$.summary"


def test_take_join_custom_separator() -> None:
    """显式分隔符，含空串无缝拼接。"""
    frames = [{"type": "chart", "code": "A01", "name": "套餐"}]
    rules = [
        {
            "path": "$..[?(@.type=='chart')]",
            "take_join": {"fields": ["$.code", "$.name"], "separator": " | "},
        }
    ]
    value, _ = evaluate_spec(_ctx(frames), {"rules": rules})
    assert value == "A01 | 套餐"
    rules_empty_sep = [
        {
            "path": "$..[?(@.type=='chart')]",
            "take_join": {"fields": ["$.code", "$.name"], "separator": ""},
        }
    ]
    value, _ = evaluate_spec(_ctx(frames), {"rules": rules_empty_sep})
    assert value == "A01套餐"


def test_take_join_skips_missing_fields() -> None:
    """缺失字段跳过，其余照常拼接（宽容拼接）。"""
    frames = [{"type": "chart", "message": "只有我", "absent": None}]
    rules = [
        {
            "path": "$..[?(@.type=='chart')]",
            "take_join": {"fields": ["$.absent", "$.missing", "$.message"]},
        }
    ]
    value, _ = evaluate_spec(_ctx(frames), {"rules": rules})
    assert value == "只有我"


def test_take_join_single_field_degrades_to_direct() -> None:
    """仅一个字段非空时退化为直取该值。"""
    frames = [{"type": "chart", "message": "唯一值"}]
    rules = [
        {"path": "$..[?(@.type=='chart')]", "take_join": {"fields": ["$.message", "$.absent"]}}
    ]
    value, _ = evaluate_spec(_ctx(frames), {"rules": rules})
    assert value == "唯一值"


def test_take_join_all_empty_falls_to_next_rule() -> None:
    """全部字段为空 -> 规则未命中，走 elif/else 分支。"""
    frames = [{"type": "chart", "message": ""}, {"type": "text", "context": "上下文兜底"}]
    rules = [
        {
            "id": "IF-chart-join",
            "path": "$..[?(@.type=='chart')]",
            "take_join": {"fields": ["$.message", "$.detail"]},
        },
        {"id": "ELSE-context", "path": "$..context", "occurrence": "last"},
    ]
    value, trace = evaluate_spec(_ctx(frames), {"rules": rules})
    assert value == "上下文兜底"
    assert trace["rule"] == "ELSE-context"


def test_take_join_after_take_priority() -> None:
    """take 首个非空命中优先返回，不再拼接。"""
    frames = [{"type": "chart", "message": "直取值", "remark": "备注"}]
    rules = [
        {
            "path": "$..[?(@.type=='chart')]",
            "take": ["$.message"],
            "take_join": {"fields": ["$.message", "$.remark"]},
        }
    ]
    value, trace = evaluate_spec(_ctx(frames), {"rules": rules})
    assert value == "直取值"
    assert trace["take"] == "$.message"


def test_take_join_serializes_object_values() -> None:
    """字段值为对象时序列化为 JSON 再拼接。"""
    frames = [{"type": "chart", "message": {"title": "卡片"}, "note": "尾巴"}]
    rules = [{"path": "$..[?(@.type=='chart')]", "take_join": {"fields": ["$.message", "$.note"]}}]
    value, _ = evaluate_spec(_ctx(frames), {"rules": rules})
    assert value == '{"title": "卡片"}\n尾巴'


def test_take_join_with_occurrence_last() -> None:
    """拼接与 occurrence=last 组合：定位最后一次出现的结构再拼接。"""
    frames = [
        {"type": "chart", "message": "第一次", "note": "旧"},
        {"type": "text", "context": "中间"},
        {"type": "chart", "message": "第二次", "note": "新"},
    ]
    rules = [
        {
            "path": "$..[?(@.type=='chart')]",
            "occurrence": "last",
            "take_join": {"fields": ["$.message", "$.note"]},
        }
    ]
    value, trace = evaluate_spec(_ctx(frames), {"rules": rules})
    assert value == "第二次\n新"
    assert trace["frame_index"] == 2


def test_take_join_direct_rule_regression() -> None:
    """无 take/take_join 的直取规则行为不受影响（回归）。"""
    rules = [{"path": "$..context", "occurrence": "last"}]
    value, _ = evaluate_spec(_ctx(FRAMES_B), {"rules": rules})
    assert value == "最后一次上下文"


def test_parse_json_nested_frames_and_event_filter_aggregate() -> None:
    """场景 1：data 为内嵌 JSON 字符串，解码后仅过滤 event=answer/json 拼接分片，不篡改原始帧。"""
    raw_frames = [
        {"data": '{"event":"meta","session_id":"s-9"}'},
        {"data": '{"event":"thinking","content":"正在分析..."}'},
        {"data": '{"event":"answer","content":"账单金额为 "}'},
        {"data": "{broken json"},
        {"data": '{"event":"json","content":{"total":100}}'},
        {"data": '{"event":"done"}'},
    ]
    spec = {
        "parse_json": ["$._frames[*].data", "$.data"],
        "rules": [
            {
                "id": "nested-answer-json",
                "path": "$._frames[*].data",
                "aggregate": {
                    "modes": [
                        {
                            "when": {"path": "$.event", "in": ["answer", "json"]},
                            "op": "append",
                            "value": ["$.content"],
                        }
                    ],
                    "separator": "",
                },
            }
        ],
    }
    ctx = _ctx(raw_frames)
    value, trace = evaluate_spec(ctx, spec, field_name="final_answer")
    assert value == '账单金额为 {"total": 100}'
    assert trace["rule"] == "nested-answer-json"
    assert trace["take"] == "aggregate"
    assert trace["source"] == "frame"
    assert trace["parts_count"] == 1
    # 原帧不得被就地篡改，保证 Trace 忠实记录与并发安全
    assert isinstance(ctx.frames[2]["data"], str)


def test_parse_json_on_list_elements() -> None:
    """parse_json 支持直接解码数组元素中的 JSON 字符串（如 $.items[*]）。"""
    payload = {
        "items": [
            '{"event":"thinking","content":"x"}',
            '{"event":"answer","content":"A"}',
            '{"event":"json","content":"B"}',
        ]
    }
    spec = {
        "parse_json": ["$.items[*]"],
        "rules": [
            {
                "path": "$.items[*]",
                "aggregate": {
                    "modes": [
                        {"when": {"path": "$.event", "in": ["answer", "json"]}, "op": "append", "value": ["$.content"]}
                    ]
                },
            }
        ],
    }
    value, _ = evaluate_spec(ExtractionContext(payload=payload), spec)
    assert value == "AB"


def test_aggregate_part_id_snapshot_delta_and_user_echo_filtering() -> None:
    """场景 2：message.part.update 快照覆盖 + message.part.delta 增量累加 + role=user 行内与跨帧回显过滤。"""
    frames = [
        # 1) 跨帧关联：message.updated 声明 m_user 为 user 角色
        {"payload": {"type": "message.updated", "info": {"id": "m_user", "role": "user"}}},
        # 2) m_user 下的 part 与后续无 role 孤立 delta 均须被过滤
        {"payload": {"type": "message.part.update", "part": {"part_id": "p_u1", "message_id": "m_user", "text": "用户提问回显1"}}},
        {"payload": {"type": "message.part.delta", "part_id": "p_u1", "delta": "补充"}},
        # 3) 行内 role=user 的回显及同 part_id 后续无 role delta 也须被过滤
        {"payload": {"type": "message.part.update", "role": "user", "part": {"part_id": "p_u2", "text": "行内user回显"}}},
        {"payload": {"type": "message.part.delta", "part_id": "p_u2", "delta": "孤立增量"}},
        # 4) 助手 part p1：先累计快照覆盖，再追加 delta
        {"payload": {"type": "message.part.update", "role": "assistant", "part": {"part_id": "p1", "text": "正在"}}},
        {"payload": {"type": "message.part.update", "role": "assistant", "part": {"part_id": "p1", "text": "正在查询"}}},
        {"payload": {"type": "message.part.delta", "part_id": "p1", "delta": "本月"}},
        {"payload": {"type": "message.part.delta", "part_id": "p1", "delta": "账单："}},
        # 5) 助手 part p2：先 delta 累加，后收到完整 snapshot 覆盖（不重复叠加）
        {"payload": {"type": "message.part.delta", "part_id": "p2", "delta": "100"}},
        {"payload": {"type": "message.part.update", "part": {"part_id": "p2", "text": "100 元。"}}},
        # 6) 乱序场景：先到 part p_late，后收到 message.updated 声明其 message_id 为 user -> 回溯清理
        {"payload": {"type": "message.part.update", "part": {"part_id": "p_late", "message_id": "m_late_user", "text": "乱序回显"}}},
        {"payload": {"type": "message.updated", "info": {"id": "m_late_user", "role": "user"}}},
    ]
    spec = {
        "rules": [
            {
                "id": "part-snapshot-delta",
                "path": "$._frames[*]",
                "aggregate": {
                    "group_by": ["$.payload.part.part_id", "$.payload.part.id", "$.payload.part_id"],
                    "exclude": [
                        {"path": "$.payload.role", "equals": "user"},
                        {"path": "$.payload.part.role", "equals": "user"},
                    ],
                    "correlation": {
                        "id": ["$.payload.info.id", "$.payload.part.message_id", "$.payload.message_id"],
                        "role": ["$.payload.info.role", "$.payload.role"],
                        "exclude_roles": ["user"],
                    },
                    "modes": [
                        {
                            "when": {"path": "$.payload.type", "in": ["message.part.update", "message.part.updated"]},
                            "op": "snapshot",
                            "value": ["$.payload.part.text", "$.part.text"],
                        },
                        {
                            "when": {"path": "$.payload.type", "equals": "message.part.delta"},
                            "op": "append",
                            "value": ["$.payload.delta", "$.payload.part.delta", "$.delta"],
                        },
                    ],
                    "separator": "",
                },
            }
        ],
        "fallback_content": False,
    }
    value, trace = evaluate_spec(_ctx(frames), spec, field_name="final_answer")
    assert value == "正在查询本月账单：100 元。"
    assert trace["parts_count"] == 2
    assert trace["matched_items"] == len(frames)


def test_template_spec_and_rule_fallback() -> None:
    """通用 Jinja2 沙箱提取形态支持独立使用及 rules 未命中回退。"""
    spec_fallback = {
        "rules": [{"path": "$..[?(@.type=='chart')]", "take": ["$.message"]}],
        "template": "{{ _content | regex_search('答案[:：](.+)', 1) }}",
        "fallback_content": False,
    }
    value, trace = evaluate_spec(_ctx([], content="思考完毕\n答案：总额 88 元"), spec_fallback)
    assert value == "总额 88 元"
    assert trace["source"] == "template"

    # 纯 template 规格支持 output="json"
    spec_json = {
        "template": '{"total": {{ (_content | regex_search("\\\\d+")) | default(0) }}}',
        "output": "json",
    }
    assert is_extraction_spec(spec_json) is True
    val_json, _ = evaluate_spec(_ctx([], content="共 42 笔"), spec_json)
    assert val_json == {"total": 42}


def test_validate_extractors_rejects_invalid_aggregate_and_template() -> None:
    """保存期校验覆盖 parse_json、aggregate、谓词与 template 语法错误。"""
    bad_specs = [
        {"final_answer": {"parse_json": ["data"], "rules": [{"path": "$.a"}]}},  # 缺 $
        {
            "final_answer": {
                "rules": [
                    {
                        "path": "$._frames[*]",
                        "occurrence": "last",
                        "aggregate": {"modes": [{"op": "append", "value": ["$.x"]}]},
                    }
                ]
            }
        },  # aggregate 与 occurrence 冲突
        {
            "final_answer": {
                "rules": [
                    {
                        "path": "$._frames[*]",
                        "aggregate": {"modes": [{"op": "bad_op", "value": ["$.x"]}]},
                    }
                ]
            }
        },  # 非法 op
        {
            "final_answer": {
                "rules": [
                    {
                        "path": "$._frames[*]",
                        "aggregate": {
                            "exclude": {"path": "$.role", "equals": "user", "in": ["user"]},
                            "modes": [{"op": "append", "value": ["$.x"]}],
                        },
                    }
                ]
            }
        },  # 多操作符
        {"final_answer": {"template": "{% for x in _frames %}", "output": "text"}},  # 未闭合 Jinja
        {"final_answer": {"template": "{{ _content }}", "output": "xml"}},  # 非法 output
    ]
    for bad in bad_specs:
        with pytest.raises(ValueError):
            validate_extractors(bad)
