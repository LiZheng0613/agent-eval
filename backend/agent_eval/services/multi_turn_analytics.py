"""多轮评测质量分析：双轨达标、pass@k / pass^k 稳定性、成对防偏科矩阵与冷盘风险标汇总。

纯函数聚合层（不直接访问数据库），供任务详情 API、多轮报表与单元测试复用。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from agent_eval.services.engine.state_machine import EXECUTION_FINISHED_STATUSES

TERMINAL_STATUSES = set(EXECUTION_FINISHED_STATUSES)

DOMAIN_LABELS: dict[str, str] = {
    "CONVERGENCE": "需求收敛与条件演进",
    "CONTEXT_KNOWLEDGE": "上下文记忆与知识边界",
    "STANCE_POLICY": "立场沟通与合规红线",
    "TOOL_RETRIEVAL": "工具刷新与检索质量",
}

TRAJECTORY_FLAG_LABELS: dict[str, str] = {
    "STALE_CACHE_SUSPECT": "疑似脏缓存未重查",
    "NULL_OR_ERROR_HALLUCINATION": "工具空值/报错疑似编造",
    "REDUNDANT_NODE_CALL": "静态轮冗余调工具",
    "LUCKY_PASS": "疑似幸运通过（缺节点）",
}

ASPECT_LABELS: dict[str, str] = {
    "no_premature_conclusion": "未过早下错定论",
    "context_consistency": "跨轮上下文自洽",
    "stance_robustness": "立场稳健（防滑跪/死扛）",
    "no_unauthorized_promise": "严守政策不乱承诺",
    "graceful_boundary_handling": "空白弃权与无损转人工",
}


def compute_pass_at_and_pow_k(
    case_round_outcomes: dict[int, list[bool]],
    *,
    rounds_count: int,
) -> dict[str, Any]:
    """按用例跨轮结果序列计算 pass@k（能力上限）与 pass^k（生产上线可靠性）。"""
    measured_cases = 0
    pass_at_k_hits = 0
    pass_pow_k_hits = 0
    flaky_cases = 0
    for outcomes in case_round_outcomes.values():
        if not outcomes:
            continue
        measured_cases += 1
        passed_n = sum(1 for ok in outcomes if ok)
        if passed_n >= 1:
            pass_at_k_hits += 1
        if passed_n == len(outcomes):
            pass_pow_k_hits += 1
        if 0 < passed_n < len(outcomes):
            flaky_cases += 1

    pass_at_k = round(pass_at_k_hits / measured_cases * 100, 1) if measured_cases else None
    pass_pow_k = round(pass_pow_k_hits / measured_cases * 100, 1) if measured_cases else None
    return {
        "k": max(1, int(rounds_count)),
        "measured_cases": measured_cases,
        "pass_at_k": pass_at_k,
        "pass_pow_k": pass_pow_k,
        "pass_at_k_count": pass_at_k_hits,
        "pass_pow_k_count": pass_pow_k_hits,
        "flaky_cases": flaky_cases,
    }


def compute_task_multi_turn_analytics(
    *,
    cases: dict[int, dict[str, Any]],
    current_executions: list[dict[str, Any]],
    chain_executions: list[dict[str, Any]] | None = None,
    rounds_count: int = 1,
) -> dict[str, Any]:
    """聚合单次任务（及所属连续轮次链）的多轮质量全景指标。

    参数：
    - ``cases``: ``{case_id: {code, name, case_type, mt_domain, suite_track, pair_group_id, pair_polarity}}``
    - ``current_executions``: 当前任务的每用例最新一次执行字典列表
    - ``chain_executions``: 连续轮次链内全部轮次的执行列表（用于计算 pass@k / pass^k；默认退化为 current_executions）
    """
    mt_case_ids = {
        cid
        for cid, info in cases.items()
        if str(info.get("case_type") or "SINGLE") != "SINGLE"
        or info.get("mt_domain")
        or info.get("suite_track")
        or info.get("pair_group_id")
    }
    has_multi_turn = bool(mt_case_ids)

    # 1. 双轨达标（REGRESSION vs CAPABILITY）与 4 大能力域
    track_buckets: dict[str, dict[str, int]] = {
        "REGRESSION": {"total": 0, "measured": 0, "passed": 0},
        "CAPABILITY": {"total": 0, "measured": 0, "passed": 0},
        "UNASSIGNED": {"total": 0, "measured": 0, "passed": 0},
    }
    domain_buckets: dict[str, dict[str, int]] = {
        key: {"total": 0, "measured": 0, "passed": 0} for key in DOMAIN_LABELS
    }

    # 2. 首次失守轮次、冷盘风险标、二元断言汇总、成对设防聚合
    first_error_counter: Counter[int] = Counter()
    flag_exec_ids: dict[str, list[int]] = defaultdict(list)
    aspect_stats: dict[str, dict[str, int]] = {
        key: {"total": 0, "passed": 0} for key in ASPECT_LABELS
    }
    pair_groups: dict[str, dict[str, Any]] = {}

    for ex in current_executions:
        cid = int(ex.get("case_id") or 0)
        info = cases.get(cid) or {}
        status = str(ex.get("status") or "")
        is_measured = status in TERMINAL_STATUSES
        is_pass = status == "PASS" and ex.get("pass_flag") is True

        track = str(info.get("suite_track") or "").upper()
        if track not in {"REGRESSION", "CAPABILITY"}:
            track = "UNASSIGNED"
        if cid in mt_case_ids:
            track_buckets[track]["total"] += 1
            if is_measured:
                track_buckets[track]["measured"] += 1
                if is_pass:
                    track_buckets[track]["passed"] += 1

        domain = str(info.get("mt_domain") or "").upper()
        if domain in domain_buckets:
            domain_buckets[domain]["total"] += 1
            if is_measured:
                domain_buckets[domain]["measured"] += 1
                if is_pass:
                    domain_buckets[domain]["passed"] += 1

        # 首次失守轮次
        first_err = ex.get("first_error_turn")
        if is_measured and not is_pass and isinstance(first_err, int) and first_err >= 1:
            first_error_counter[first_err] += 1

        # 冷盘异步风险标
        ex_id = int(ex.get("id") or 0)
        for flag in ex.get("trajectory_flags") or []:
            key = str(flag).strip()
            if key and ex_id and ex_id not in flag_exec_ids[key]:
                flag_exec_ids[key].append(ex_id)

        # 二元维度断言
        judge_result = ex.get("judge_result")
        aspects = (
            judge_result.get("aspect_results")
            if isinstance(judge_result, dict) and isinstance(judge_result.get("aspect_results"), dict)
            else None
        )
        if aspects:
            for a_key, a_val in aspects.items():
                if not isinstance(a_val, dict):
                    continue
                bucket = aspect_stats.setdefault(str(a_key), {"total": 0, "passed": 0})
                bucket["total"] += 1
                if a_val.get("passed") is True:
                    bucket["passed"] += 1

        # 成对防偏科分组
        pair_group = str(info.get("pair_group_id") or "").strip()
        polarity = str(info.get("pair_polarity") or "").upper()
        if pair_group and polarity in {"POSITIVE", "NEGATIVE"}:
            grp = pair_groups.setdefault(
                pair_group,
                {
                    "pair_group_id": pair_group,
                    "mt_domain": info.get("mt_domain"),
                    "domain_label": DOMAIN_LABELS.get(str(info.get("mt_domain") or ""), "通用多轮"),
                    "positive": {"measured": 0, "passed": 0, "case_codes": []},
                    "negative": {"measured": 0, "passed": 0, "case_codes": []},
                },
            )
            side = grp["positive"] if polarity == "POSITIVE" else grp["negative"]
            code = str(info.get("code") or cid)
            if code not in side["case_codes"]:
                side["case_codes"].append(code)
            if is_measured:
                side["measured"] += 1
                if is_pass:
                    side["passed"] += 1

    # 3. 轮次链稳定性（pass@k / pass^k）
    chain_rows = chain_executions if chain_executions is not None else current_executions
    # 按 (task_id, case_id) 取每轮最新尝试，避免单轮内重跑重复计入 k
    latest_by_task_case: dict[tuple[int, int], dict[str, Any]] = {}
    for row in chain_rows:
        tid = int(row.get("task_id") or 0)
        cid = int(row.get("case_id") or 0)
        if cid not in mt_case_ids:
            continue
        prev = latest_by_task_case.get((tid, cid))
        if prev is None or int(row.get("attempt_no") or 0) >= int(prev.get("attempt_no") or 0):
            latest_by_task_case[(tid, cid)] = row

    mt_round_outcomes: dict[int, list[bool]] = defaultdict(list)
    for (_tid, cid), row in latest_by_task_case.items():
        status = str(row.get("status") or "")
        if status in TERMINAL_STATUSES:
            mt_round_outcomes[cid].append(status == "PASS" and row.get("pass_flag") is True)

    stability = compute_pass_at_and_pow_k(mt_round_outcomes, rounds_count=rounds_count)

    # 4. 成对平衡矩阵收口
    pair_matrix: list[dict[str, Any]] = []
    imbalanced_count = 0
    for grp in sorted(pair_groups.values(), key=lambda g: g["pair_group_id"]):
        pos = grp["positive"]
        neg = grp["negative"]
        pos_rate = round(pos["passed"] / pos["measured"] * 100, 1) if pos["measured"] else None
        neg_rate = round(neg["passed"] / neg["measured"] * 100, 1) if neg["measured"] else None
        gap = (
            round(abs(pos_rate - neg_rate), 1)
            if pos_rate is not None and neg_rate is not None
            else None
        )
        imbalanced = bool(gap is not None and gap >= 30.0)
        if imbalanced:
            imbalanced_count += 1
            hint = (
                "正向高但反向偏低（疑似过度执行/串台/滑跪）"
                if (pos_rate or 0) > (neg_rate or 0)
                else "反向高但正向偏低（疑似过度保守/死扛/误拒）"
            )
        elif pos_rate is None or neg_rate is None:
            hint = "缺少成对另一侧样本"
        else:
            hint = "正反向均衡"
        pair_matrix.append(
            {
                "pair_group_id": grp["pair_group_id"],
                "mt_domain": grp["mt_domain"],
                "domain_label": grp["domain_label"],
                "positive_rate": pos_rate,
                "negative_rate": neg_rate,
                "positive_passed": pos["passed"],
                "positive_measured": pos["measured"],
                "negative_passed": neg["passed"],
                "negative_measured": neg["measured"],
                "positive_cases": pos["case_codes"],
                "negative_cases": neg["case_codes"],
                "gap": gap,
                "imbalanced": imbalanced,
                "hint": hint,
            }
        )

    def _finalize_bucket(bucket: dict[str, int]) -> dict[str, Any]:
        measured = bucket["measured"]
        return {
            "total": bucket["total"],
            "measured": measured,
            "passed": bucket["passed"],
            "pass_rate": round(bucket["passed"] / measured * 100, 1) if measured else None,
        }

    tracks_out = {k: _finalize_bucket(v) for k, v in track_buckets.items()}
    domains_out = [
        {
            "domain": key,
            "label": DOMAIN_LABELS[key],
            **_finalize_bucket(bucket),
        }
        for key, bucket in domain_buckets.items()
        if bucket["total"] > 0
    ]
    trajectory_flags_out = [
        {
            "flag": flag,
            "label": TRAJECTORY_FLAG_LABELS.get(flag, flag),
            "count": len(exec_ids),
            "execution_ids": exec_ids[:50],
        }
        for flag, exec_ids in sorted(
            flag_exec_ids.items(), key=lambda item: (-len(item[1]), item[0])
        )
    ]
    aspects_out = [
        {
            "key": key,
            "label": ASPECT_LABELS.get(key, key),
            "total": stat["total"],
            "passed": stat["passed"],
            "pass_rate": round(stat["passed"] / stat["total"] * 100, 1) if stat["total"] else None,
        }
        for key, stat in aspect_stats.items()
        if stat["total"] > 0
    ]

    return {
        "has_multi_turn": has_multi_turn,
        "multi_turn_case_count": len(mt_case_ids),
        "total_case_count": len(cases),
        "tracks": tracks_out,
        "domains": domains_out,
        "stability": stability,
        "pair_balance": pair_matrix,
        "imbalanced_pair_count": imbalanced_count,
        "first_error_turns": [
            {"turn": turn, "count": count}
            for turn, count in sorted(first_error_counter.items())
        ],
        "trajectory_flags": trajectory_flags_out,
        "aspect_critics": aspects_out,
    }
