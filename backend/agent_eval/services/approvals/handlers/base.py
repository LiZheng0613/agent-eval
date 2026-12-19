"""审批 Handler 公共契约与安全辅助。"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.secret_masker import (
    is_sensitive_object_key,
    is_template_reference,
)

#: 严禁写入快照 / 哈希 / 通知 / 审计的明文字段名片段
_SECRET_KEY_MARKERS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "password",
    "passwd",
    "secret",
    "token",
    "private_key",
    "authorization",
    "auth_config",
    "credential",
    "cookie",
    "serve_password",
    "phone",
    "mobile",
    "email",
)
#: R7-A03 / R7-A07：字段名统一归一化（CamelCase 拆词、`-`/空白 → `_`、小写）。
def _normalize_approval_key(key: Any) -> str:
    split_key = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key or ""))
    return re.sub(r"[\s-]+", "_", split_key.strip()).lower()
#: 允许透传的「是否配置了密钥」布尔标记
_SECRET_FLAGS: frozenset[str] = frozenset(
    {
        "has_basic_auth",
        "has_mtls",
        "has_api_key",
        "has_serve_password",
        "has_auth_config",
        "credential_required",
        "credential_configured",
        "email_masked",
        "phone_masked",
    }
)
#: AUDIT-039：已知非敏感的业务键——子串匹配会把 ``max_tokens``（含 token）、
#: ``cookies_template``（含 cookie）等误判为密钥，导致审批快照被脱敏为 ``***``、
#: ``source_hash`` 不覆盖这两列。这些键按精确名放行（大小写不敏感）。
_NON_SECRET_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "max_tokens",
        "min_tokens",
        "max_completion_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "max_input_tokens",
        "max_output_tokens",
        "token_limit",
        "token_count",
        "tokens_limit",
        "cookies_template",
        "cookie_template",
        "cookie_jar_mode",
        "token_version",
        "token_id",
        "timeout_seconds",
        "token_estimate",
        "estimated_tokens",
        # R7-A03：对齐 mcp/formatter.py 的 LLM / 统计类 token 键，数值保留不脱敏
        "simulator_tokens",
        "judge_tokens",
        # R8-A04：补齐 judge 对称统计键
        "judge_prompt_tokens",
        "judge_completion_tokens",
        "simulator_prompt_tokens",
        "simulator_completion_tokens",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "reasoning_tokens",
        # SR-03：吊销凭据计数结构与令牌前缀属于非敏感审计字段
        "revoked_credentials",
        "token_prefix",
    }
)


#: ``cookies_template`` 等模板键：键名放行，但其中写死的字面量值仍脱敏（见 redact_payload）
_COOKIE_TEMPLATE_KEYS: frozenset[str] = frozenset({"cookies_template", "cookie_template"})

#: R6-A05：显式非敏感计数/标识键，仅对这些键保留数值（其余敏感键数值一律掩码）。
_NUMERIC_NON_SENSITIVE_KEYS: frozenset[str] = _NON_SECRET_EXACT_KEYS | frozenset(
    {
        "revoked_tokens",
        "revoked_credentials",
        "token_id",
        "total",
        "total_count",
    }
)


def is_non_sensitive_numeric_key(key: str) -> bool:
    """R6-A05 / R7-A03：数值型字段是否属于显式放行的计数/标识白名单。"""
    lowered = _normalize_approval_key(key)
    if lowered in _NUMERIC_NON_SENSITIVE_KEYS:
        return True
    return lowered.endswith(("_count", "_keys", "_fields", "_total"))


def is_secret_key(key: str) -> bool:
    # R7-A03 / R7-A07：先按 CamelCase 拆分并将 `-` / 空白归一化为 `_` 后小写，
    # 保证 ``userPin`` / ``X-API-Key`` / ``api-key`` / ``apikey`` 等都能识别。
    lowered = _normalize_approval_key(key)
    if lowered in _SECRET_FLAGS or lowered in _NON_SECRET_EXACT_KEYS:
        return False
    # 字段名本身是「键名清单 / 计数 / 布尔标记」时不是敏感值
    if lowered.endswith(("_keys", "_fields", "_count", "_keys_list")):
        return False
    if "pin" in re.split(r"[^a-z0-9]+", lowered):
        return True
    if any(marker in lowered for marker in _SECRET_KEY_MARKERS):
        return True
    # A1-02：融合统一脱敏器敏感键口径（signature / ticket / sessionKey /
    # accessKey / X-Signature 等），同时保持上面显式白名单放行。
    return is_sensitive_object_key(key)


_SENSITIVE_DIFF_ROOTS: frozenset[str] = frozenset(
    {"request_variables", "variables", "headers", "cookies", "auth_config"}
)


def _diff_path_is_sensitive(path: str) -> bool:
    """判断字段级 Diff 的路径是否涉及敏感字段（R4-A12 / R8-A04 / R8-A05）。

    按 ``.`` / ``[`` / ``]`` 分段但保留段内的 ``-``（复合敏感键 ``api-key`` /
    ``X-API-Key`` 必须整体识别）；非敏感数值统计键（``judge_tokens`` /
    ``revoked-tokens`` / ``token-id`` 等）显式放行，避免 diff wrapper 过度掩码。
    """
    text = str(path or "")
    if not text:
        return False
    root = text.split(".", 1)[0].split("[", 1)[0].strip().strip("'\"").lower()
    if root in _SENSITIVE_DIFF_ROOTS:
        return True
    for token in re.split(r"[.\[\]]+", text):
        cleaned = token.strip().strip("\"'`")
        if not cleaned or cleaned.isdigit():
            continue
        if is_non_sensitive_numeric_key(cleaned):
            continue
        if is_secret_key(cleaned) or is_sensitive_object_key(cleaned):
            return True
    return False


def _mask_variable_container(item: Any) -> Any:
    """整字典 / 列表保留键名并将值统一掩码（R4-A12 / R5-A01）。"""
    if isinstance(item, dict):
        return {str(k): "***" for k in item}
    if isinstance(item, list):
        return [
            {str(k): "***" for k in row} if isinstance(row, dict) else "***"
            for row in item
        ]
    return "***" if item not in (None, "") else item


def redact_payload(value: Any) -> Any:
    """递归剥离明文密钥；保留 ``*_encrypted`` 密文由调用方决定是否展示。"""
    if isinstance(value, dict):
        # R5-A01：semantic_diff 的 {field, before, after} 包装结构中，敏感字段
        # （request_variables / variables 或敏感属性名）的 before/after 必须整块掩码，
        # 保留键名，避免手机号 / 中文敏感键明文落审计 detail 与审批 detail_json。
        field_name = value.get("field")
        if (
            isinstance(field_name, str)
            and ("before" in value or "after" in value)
            and _diff_path_is_sensitive(field_name)
        ):
            cleaned_wrapper: dict[str, Any] = {}
            root_sensitive = str(field_name).split(".", 1)[0].strip().lower() in {
                "request_variables",
                "variables",
            }
            for key, item in value.items():
                key_text = str(key)
                if key_text in {"before", "after"}:
                    if root_sensitive:
                        cleaned_wrapper[key_text] = _mask_variable_container(item)
                    else:
                        cleaned_wrapper[key_text] = (
                            "***" if item not in (None, "") else item
                        )
                else:
                    cleaned_wrapper[key_text] = redact_payload(item)
            return cleaned_wrapper
        # R4-A12：diff_snapshots 条目（path/old/new）中敏感路径的明文值同样脱敏，
        # 不能因为键名是 old/new 就绕过 request_variables 等敏感字段保护。
        if (
            isinstance(value.get("path"), str)
            and ("old" in value or "new" in value)
            and _diff_path_is_sensitive(value["path"])
        ):
            cleaned: dict[str, Any] = {}
            for key, item in value.items():
                key_text = str(key)
                if key_text in {"old", "new"} and item not in (None, ""):
                    cleaned[key_text] = "***"
                else:
                    cleaned[key_text] = redact_payload(item)
            return cleaned
        cleaned = {}
        for key, item in value.items():
            key_text = str(key)
            if key_text.lower() in {"request_variables", "variables"}:
                # ARCH-009 P2-04：用例请求变量可能含手机号 / Token，仅保留键名。
                cleaned[key_text] = _mask_variable_container(item)
                continue
            if (
                _normalize_approval_key(key_text) in _COOKIE_TEMPLATE_KEYS
                and isinstance(item, dict)
            ):
                # AUDIT-039：cookies_template 本身不是密钥（含 ``{{var}}`` 模板引用），
                # 但其中直接写死的字面量 Cookie 值仍按敏感处理，仅保留键名与模板引用。
                cleaned[key_text] = {
                    str(name): value_item
                    if is_template_reference(value_item)
                    else ("***" if value_item not in (None, "") else value_item)
                    for name, value_item in item.items()
                }
                continue
            if is_secret_key(key_text) and not key_text.lower().endswith("_encrypted"):
                if isinstance(item, bool):
                    cleaned[key] = item
                elif isinstance(item, (int, float)) and is_non_sensitive_numeric_key(
                    key_text
                ):
                    # R6-A05：仅显式白名单计数/标识键（revoked_tokens 等）保留数值，
                    # 敏感键（phone/password/token/secret/api_key/pin 等）数值同样掩码。
                    cleaned[key] = item
                elif item is not None and item != "":
                    cleaned[key] = "***"
                else:
                    # SR-03：显式 None / 空串保留键位，避免静默丢字段。
                    cleaned[key] = item
                continue
            cleaned[str(key)] = redact_payload(item)
        return cleaned
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    return value


def _canonicalize_cookie_template_keys(value: Any) -> Any:
    """R8-A02：canonical_hash 将 cookie template 键变体归一到下划线形式。"""
    if isinstance(value, dict):
        canonical: dict[Any, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            normalized_key = _normalize_approval_key(key_text)
            canonical_key = (
                normalized_key
                if normalized_key in _COOKIE_TEMPLATE_KEYS
                else key
            )
            canonical[canonical_key] = _canonicalize_cookie_template_keys(item)
        return canonical
    if isinstance(value, list):
        return [_canonicalize_cookie_template_keys(item) for item in value]
    return value


def canonical_hash(data: Any) -> str:
    """对非敏感字段做规范化 JSON 摘要（严禁包含明文密钥）。"""
    cleaned = _canonicalize_cookie_template_keys(redact_payload(data))
    raw = json.dumps(cleaned, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class ApprovalDraft:
    kind: str
    category: str
    target_scope: str
    title: str
    summary: str | None
    resource_type: str
    resource_id: int | None
    resource_code: str | None = None
    source_domain_id: int | None = None
    source_project_id: int | None = None
    target_domain_id: int | None = None
    target_project_id: int | None = None
    source_version: int | None = None
    source_updated_at: Any = None
    source_hash: str | None = None
    dedupe_key: str | None = None
    detail_json: dict[str, Any] = field(default_factory=dict)
    submit_note: str | None = None
    status: str = "PENDING"
    expires_in_days: int | None = None


@dataclass(slots=True)
class ReviewAction:
    """审批通过时的可选动作参数（按 kind 取值，绝不含明文密钥落库）。"""

    comment: str | None = None
    approved_role_id: int | None = None
    preserve_golden: bool = False
    overwrite_existing: bool = False
    credential_patch: dict[str, Any] | None = None
    confirm_no_auth: bool = False
    break_glass: bool = False


async def inactive_scope_reason(db: AsyncSession, approval: Any) -> str | None:
    """A-04：审批单关联的源/目标项目或业务域若已停用/不存在，返回拒绝原因。

    以 ``populate_existing=True`` 实时重读，避免 identity map 复用停用前的旧活跃值。
    """
    from agent_eval.models.workspace import AgentDomain, Project

    project_ids: list[int] = []
    for attr in ("source_project_id", "target_project_id"):
        value = getattr(approval, attr, None)
        if value is not None:
            pid = int(value)
            if pid not in project_ids:
                project_ids.append(pid)
    domain_ids: list[int] = []
    for attr in ("source_domain_id", "target_domain_id"):
        value = getattr(approval, attr, None)
        if value is not None:
            did = int(value)
            if did not in domain_ids:
                domain_ids.append(did)
    for pid in project_ids:
        project = (
            await db.execute(
                select(Project)
                .where(Project.id == pid)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if project is None:
            return f"关联项目 #{pid} 不存在"
        if not project.is_active:
            return f"关联项目 {project.code} 已停用"
        if int(project.domain_id) not in domain_ids:
            domain_ids.append(int(project.domain_id))
    for did in domain_ids:
        domain = (
            await db.execute(
                select(AgentDomain)
                .where(AgentDomain.id == did)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if domain is None:
            return f"关联业务域 #{did} 不存在"
        if not domain.is_active:
            return f"关联业务域 {domain.code} 已停用"
    return None


class ApprovalHandler:
    """按 kind 路由的业务执行器。"""

    kinds: frozenset[str] = frozenset()

    async def prepare(
        self,
        db: AsyncSession,
        *,
        kind: str,
        payload: dict[str, Any],
        user: CurrentUser,
        project: ProjectInfo | None,
    ) -> list[ApprovalDraft]:
        raise NotImplementedError

    async def stale(self, db: AsyncSession, approval: Any) -> bool:
        return False

    async def execute(
        self,
        db: AsyncSession,
        approval: Any,
        *,
        reviewer: CurrentUser,
        action: ReviewAction,
    ) -> int | None:
        raise NotImplementedError


__all__ = [
    "ApprovalDraft",
    "ApprovalHandler",
    "ReviewAction",
    "canonical_hash",
    "inactive_scope_reason",
    "is_non_sensitive_numeric_key",
    "is_secret_key",
    "redact_payload",
]
