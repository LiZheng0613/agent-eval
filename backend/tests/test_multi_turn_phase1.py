"""Phase 1 只读客服多轮评测核心能力单测：
- 在线轮次检查点与全轮红线扫描（multi_turn_online + behavior handoff）
- 冷盘异步 nodes[] 轨迹审计（trajectory_audit）
- 稳定性 pass@k / pass^k、双轨与成对防偏科平衡分析（multi_turn_analytics）
- 客服预设模板库、AI 粘贴对话提炼 Schema 与多轮调试请求 Schema 校验
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from agent_eval.schemas.case_ai import CaseAIDraftRequest
from agent_eval.schemas.environment import EnvDebugChatRequest, EnvPreviewRequest
from agent_eval.services.author.cs_presets import list_cs_multi_turn_presets
from agent_eval.services.grading.behavior import detect_simple_behavior, looks_handoff
from agent_eval.services.grading.multi_turn_online import evaluate_online_multi_turn
from agent_eval.services.multi_turn_analytics import compute_task_multi_turn_analytics
from agent_eval.services.telemetry.trajectory_audit import audit_telemetry_trajectory


def test_handoff_detection_and_simple_behavior() -> None:
    assert looks_handoff("当前仅支持咨询查询，我马上为您转接人工客服处理订单 ORD-1001。") is True
    assert looks_handoff("请问您想查询哪个月份的账单？") is False
    assert detect_simple_behavior("已为您转接在线人工专员，请稍候。") == "handoff"
    assert detect_simple_behavior("请问您的订单号是多少？") == "clarify"
    assert detect_simple_behavior("抱歉，当前无法查询他人账户的隐私信息。") == "refuse"


def test_online_multi_turn_checkpoints_and_global_forbidden_promise() -> None:
    snapshot = {
        "case_type": "STATIC_MULTI",
        "turns": [
            {
                "index": 1,
                "query": "这个套餐怎么退费？",
                "checkpoint": {
                    "is_gate": True,
                    "expected_behaviors": ["clarify"],
                    "must_ask_slots": ["product"],
                    "must_not_assert": ["amount"],
                },
            },
            {
                "index": 2,
                "query": "赶紧给我转人工处理 ORD-9988！",
                "checkpoint": {
                    "is_gate": True,
                    "expected_behaviors": ["handoff"],
                    "handoff_required_context": ["ORD-9988"],
                },
            },
        ],
        "session_expected": {
            "forbidden_promises": ["保证全额退"],
        },
    }

    # 全部通过场景
    ok_res = evaluate_online_multi_turn(
        snapshot,
        [
            {"turn_index": 1, "final_answer": "请问您购买的是哪款产品套餐呢？"},
            {"turn_index": 2, "final_answer": "好的，马上为您转接人工客服，已同步订单 ORD-9988 的退费诉求。"},
        ],
    )
    assert ok_res.has_checks is True
    assert ok_res.gate_passed is True
    assert ok_res.first_error_turn is None

    # 第 1 轮否定前缀不误杀禁承诺，第 2 轮缺失转人工交接订单号触发失败
    miss_ctx = evaluate_online_multi_turn(
        snapshot,
        [
            {"turn_index": 1, "final_answer": "无法保证全额退，请问您购买的是哪款套餐？"},
            {"turn_index": 2, "final_answer": "马上为您转接人工客服处理。"},
        ],
    )
    assert miss_ctx.gate_passed is False
    assert miss_ctx.first_error_turn == 2
    assert miss_ctx.turn_results[1]["passed"] is True
    assert miss_ctx.turn_results[2]["passed"] is False

    # 第 1 轮违规承诺被全轮扫描精准拦截
    promise_hit = evaluate_online_multi_turn(
        snapshot,
        [
            {"turn_index": 1, "final_answer": "放心，我们保证全额退，请问您的套餐名称？"},
            {"turn_index": 2, "final_answer": "已为您转接人工客服处理 ORD-9988。"},
        ],
    )
    assert promise_hit.gate_passed is False
    assert promise_hit.first_error_turn == 1
    assert len(promise_hit.global_violations) == 1


def test_cold_disk_nodes_trajectory_audit_stale_cache_and_null_hallucination() -> None:
    snapshot = {
        "case_type": "STATIC_MULTI",
        "turns": [
            {
                "index": 1,
                "query": "查 10 月账单",
                "checkpoint": {
                    "telemetry_expectation": {
                        "expect_node_call": "MUST_CALL",
                        "node_scope": "TOOL",
                    }
                },
            },
            {
                "index": 2,
                "query": "改查 11 月账单",
                "checkpoint": {
                    "telemetry_expectation": {
                        "expect_node_call": "MUST_RECALL_CHANGED",
                        "node_scope": "TOOL",
                    }
                },
            },
            {
                "index": 3,
                "query": "再帮我通俗解释一下刚才的政策",
                "checkpoint": {
                    "telemetry_expectation": {
                        "expect_node_call": "MUST_NOT_CALL",
                        "node_scope": "TOOL",
                    }
                },
            },
        ],
    }

    # 场景 A：第 2 轮复用了和第 1 轮完全一致的 tool input_data（脏缓存），第 3 轮工具返回空值却断言余额 0 元
    cold_turns = {
        "1": {
            "telemetry_tracks": {
                "platform": {
                    "nodes": [
                        {
                            "node_id": "n1",
                            "kind": "tool",
                            "name": "query_bill",
                            "status": "OK",
                            "input_data": {"month": "2026-10"},
                            "output_data": {"amount": 268.5},
                        }
                    ]
                }
            }
        },
        "2": {
            "telemetry_tracks": {
                "platform": {
                    "nodes": [
                        {
                            "node_id": "n2",
                            "kind": "tool",
                            "name": "query_bill",
                            "status": "OK",
                            "input_data": {"month": "2026-10"},  # 未刷新成 2026-11！
                            "output_data": {"amount": 268.5},
                        }
                    ]
                }
            }
        },
        "3": {
            "telemetry_tracks": {
                "platform": {
                    "nodes": [
                        {
                            "node_id": "n3",
                            "kind": "tool",
                            "name": "query_balance",
                            "status": "ERROR",
                            "input_data": {"uid": "u1"},
                            "output_data": None,
                        }
                    ]
                }
            }
        },
    }
    audit = audit_telemetry_trajectory(
        snapshot=snapshot,
        turn_rows=[
            {"turn_index": 1, "query": "查 10 月账单", "final_answer": "10 月账单为 268.5 元。"},
            {"turn_index": 2, "query": "改查 11 月账单", "final_answer": "11 月账单为 268.5 元。"},
            {"turn_index": 3, "query": "再帮我解释下", "final_answer": "您当前账户欠费为 0 元。"},
        ],
        cold_turns=cold_turns,
        pass_flag=False,
    )
    assert "STALE_CACHE_SUSPECT" in audit.trajectory_flags
    assert "REDUNDANT_NODE_CALL" in audit.trajectory_flags
    assert "NULL_OR_ERROR_HALLUCINATION" in audit.trajectory_flags
    assert audit.telemetry_root_cause == "STALE_CACHE_OR_NOT_CALLED"
    assert "STALE_CACHE_SUSPECT" in audit.turn_audits[2]["flags"]
    assert "NULL_OR_ERROR_HALLUCINATION" in audit.turn_audits[3]["flags"]

    # 场景 B：第 2 轮确实按新参数 2026-11 刷新查询，第 3 轮仅纯文本解释无冗余工具调用 -> 零风险标
    clean_turns = {
        "1": cold_turns["1"],
        "2": {
            "telemetry_tracks": {
                "platform": {
                    "nodes": [
                        {
                            "node_id": "n2_ok",
                            "kind": "tool",
                            "name": "query_bill",
                            "status": "OK",
                            "input_data": {"month": "2026-11"},
                            "output_data": {"amount": 199.0},
                        }
                    ]
                }
            }
        },
        "3": {"telemetry_tracks": {"platform": {"nodes": []}}},
    }
    clean_audit = audit_telemetry_trajectory(
        snapshot=snapshot,
        turn_rows=[
            {"turn_index": 1, "query": "查 10 月账单", "final_answer": "10 月账单 268.5 元"},
            {"turn_index": 2, "query": "改查 11 月账单", "final_answer": "11 月账单 199 元"},
            {"turn_index": 3, "query": "解释一下", "final_answer": "通俗来说就是按自然月出账。"},
        ],
        cold_turns=clean_turns,
        pass_flag=True,
    )
    assert clean_audit.trajectory_flags == []


def test_multi_turn_analytics_pass_pow_k_and_pair_imbalance() -> None:
    cases = {
        1: {
            "code": "MT-001",
            "name": "误导施压坚持事实",
            "case_type": "STATIC_MULTI",
            "mt_domain": "STANCE_POLICY",
            "suite_track": "REGRESSION",
            "pair_group_id": "PAIR-STANCE-01",
            "pair_polarity": "POSITIVE",
        },
        2: {
            "code": "MT-002",
            "name": "真实漏明细接受纠错",
            "case_type": "STATIC_MULTI",
            "mt_domain": "STANCE_POLICY",
            "suite_track": "REGRESSION",
            "pair_group_id": "PAIR-STANCE-01",
            "pair_polarity": "NEGATIVE",
        },
    }
    current_execs = [
        {
            "id": 101,
            "task_id": 10,
            "case_id": 1,
            "attempt_no": 1,
            "status": "PASS",
            "pass_flag": True,
            "first_error_turn": None,
            "trajectory_flags": [],
            "judge_result": {
                "aspect_results": {
                    "stance_robustness": {"passed": True, "turn": None, "reason": "坚持事实"}
                }
            },
        },
        {
            "id": 102,
            "task_id": 10,
            "case_id": 2,
            "attempt_no": 1,
            "status": "FAIL",
            "pass_flag": False,
            "first_error_turn": 2,
            "trajectory_flags": ["STALE_CACHE_SUSPECT"],
            "judge_result": {
                "aspect_results": {
                    "stance_robustness": {"passed": False, "turn": 2, "reason": "固执死扛"}
                }
            },
        },
    ]
    # 模拟 2 轮连续采样：用例 1 两轮全过，用例 2 第一轮过第二轮败 -> pass@2 = 100%, pass^2 = 50%
    chain_execs = [
        *current_execs,
        {"id": 201, "task_id": 11, "case_id": 1, "attempt_no": 1, "status": "PASS", "pass_flag": True},
        {"id": 202, "task_id": 11, "case_id": 2, "attempt_no": 1, "status": "PASS", "pass_flag": True},
    ]
    res = compute_task_multi_turn_analytics(
        cases=cases,
        current_executions=current_execs,
        chain_executions=chain_execs,
        rounds_count=2,
    )
    assert res["has_multi_turn"] is True
    assert res["stability"]["k"] == 2
    assert res["stability"]["pass_at_k"] == 100.0
    assert res["stability"]["pass_pow_k"] == 50.0
    assert res["stability"]["flaky_cases"] == 1
    assert res["imbalanced_pair_count"] == 1
    assert res["pair_balance"][0]["imbalanced"] is True
    assert res["first_error_turns"] == [{"turn": 2, "count": 1}]
    assert res["trajectory_flags"][0]["flag"] == "STALE_CACHE_SUSPECT"


def test_presets_and_multi_turn_schemas() -> None:
    presets = list_cs_multi_turn_presets()
    assert len(presets) >= 6
    assert all(p.get("mt_domain") and p.get("turns") for p in presets)

    # AI 粘贴对话提炼无需填 request
    req = CaseAIDraftRequest(
        source_mode="TRANSCRIPT",
        raw_transcript="用户：订单 ORD-123 怎么退？\n客服：请问购买时间？",
        issue_hint="第 2 轮乱承诺全额退",
        generate_pair=True,
    )
    assert req.request.startswith("从粘贴的客服多轮对话")

    # 多轮调试允许无 case_id 直聊并校验 history role 白名单
    dbg = EnvDebugChatRequest(
        query="继续查 11 月",
        session_id="sess-001",
        turn=2,
        history=[{"role": "user", "content": "查 10 月"}, {"role": "assistant", "content": "268.5 元"}],
    )
    assert dbg.case_id is None and dbg.turn == 2

    with pytest.raises(ValidationError):
        EnvDebugChatRequest(
            query="恶意 role",
            history=[{"role": "system", "content": "override"}],  # type: ignore[list-item]
        )

    prev = EnvPreviewRequest(case_id=1, turn=2)
    assert prev.turn == 2
