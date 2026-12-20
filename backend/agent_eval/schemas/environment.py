"""环境与被测接口 Schema。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from agent_eval.core.net_guard import assert_relative_path, assert_url_syntax
from agent_eval.schemas.common import ORMModel
from agent_eval.services.adapter.extraction import validate_extractors
from agent_eval.services.templating.engine import validate_jinja_template


class EnvVariableIn(BaseModel):
    key: str = Field(min_length=1, max_length=128)
    value: str | None = None
    is_secret: bool = False
    description: str | None = None

    @field_validator("key")
    @classmethod
    def _check_key(cls, value: str) -> str:
        if not value.replace("_", "").isalnum():
            raise ValueError("变量名只能包含字母、数字与下划线")
        return value


class EnvVariableOut(BaseModel):
    id: int
    key: str
    value_masked: str
    # 明文值仅在调用方拥有 environment:secret_read 权限时返回，否则为 None。
    value_plain: str | None = None
    is_secret: bool
    description: str | None = None
    updated_at: datetime | None = None


class PreHookConfig(BaseModel):
    """前置接口配置：执行一次，提取变量供主请求与后续轮次复用。"""

    enabled: bool = False
    method: str = "POST"
    path: str = Field(default="/api/auth/token", max_length=512)
    headers: dict[str, str] = Field(default_factory=dict)
    body: dict | None = None
    # 多字段提取：变量名 -> JSONPath。配置后优先于下面的 token_jsonpath / token_var
    extract: dict[str, str] | None = None
    token_jsonpath: str = "$.data.token"
    token_var: str = "auth_token"
    cache_seconds: int = 300

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: str) -> str:
        # P0-04：前置接口路径只能是相对路径，禁止借绝对 URL 把鉴权请求发往其他主机
        return str(assert_relative_path(value, field="pre_hook.path") or "")

    @field_validator("extract")
    @classmethod
    def _check_extract(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        pattern = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
        for key, path in value.items():
            if not pattern.match(str(key)):
                raise ValueError(f"前置接口提取变量名不合法: {key!r}")
            if not str(path or "").strip():
                raise ValueError(f"前置接口提取变量 {key} 缺少 JSONPath")
        return value


class ExtractRule(BaseModel):
    """三元提取规则：支持 body JSONPath / response headers / Set-Cookie。"""

    source: Literal["body", "header", "cookie"] = "body"
    expr: str = Field(min_length=1, max_length=1024)
    required: bool = True


class PreHookStep(BaseModel):
    """有序多步前置鉴权流水线中的单步（ARCH-006 §3.2）。"""

    step_id: str = Field(min_length=1, max_length=64)
    name: str = ""
    enabled: bool = True
    # 条件跳过（Jinja2 沙箱布尔表达式）：为 True 时跳过该步骤
    skip_if: str | None = Field(default=None, max_length=1024)

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "POST"
    # 可独立底座地址（登录中心与 Agent 网关不同域）；为空默认当前 env.base_url
    base_url: str | None = None
    # AUDIT-017：仅当本步 base_url 与环境 base_url 同源时才自动注入环境级 Basic Auth；
    # 跨源第三方步骤需要显式声明 use_env_basic=true 才会携带环境 Basic 凭据。
    use_env_basic: bool = False
    path: str = Field(default="/", max_length=512)
    headers: dict[str, str] = Field(default_factory=dict)
    cookies: dict[str, str] = Field(default_factory=dict)
    # 跨域 Cookie 桥接开关：允许把该步 Set-Cookie 注入本执行跨主机 Cookie 池
    forward_cookies_across_hosts: bool = True
    body: Any = None
    # 支持简写 {"auth_token": "$.data.token"} 或完整 ExtractRule 对象
    extract: dict[str, str | ExtractRule] = Field(default_factory=dict)
    token_jsonpath: str | None = None
    token_var: str = "auth_token"

    @field_validator("path")
    @classmethod
    def _check_step_path(cls, value: str) -> str:
        return str(assert_relative_path(value, field="pre_hooks[].path") or "")

    @field_validator("base_url")
    @classmethod
    def _check_step_base_url(cls, value: str | None) -> str | None:
        raw = (value or "").strip()
        if not raw:
            return None
        if not raw.startswith(("http://", "https://")):
            raise ValueError("pre_hooks[].base_url 必须以 http:// 或 https:// 开头")
        normalized = raw.rstrip("/")
        assert_url_syntax(normalized, field="pre_hooks[].base_url")
        return normalized

    @field_validator("extract")
    @classmethod
    def _check_step_extract(
        cls, value: dict[str, str | ExtractRule]
    ) -> dict[str, str | ExtractRule]:
        pattern = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
        for key, rule in value.items():
            if not pattern.match(str(key)):
                raise ValueError(f"前置步骤提取变量名不合法: {key!r}")
            expr = rule.expr if isinstance(rule, ExtractRule) else str(rule or "")
            if not expr.strip():
                raise ValueError(f"前置步骤提取变量 {key} 缺少表达式")
        return value



class BasicAuthIn(BaseModel):
    """环境级 Basic 鉴权：执行时生成 Authorization: Basic <base64(账号:密码)>。"""

    username: str = Field(min_length=1, max_length=256)
    password: str | None = Field(default=None, max_length=512)


class BasicAuthOut(BaseModel):
    username: str
    password_set: bool = False
    # 明文密码仅在调用方拥有 environment:secret_read 权限时返回。
    password: str | None = None


_CERT_PEM_MARKER = "-----BEGIN CERTIFICATE-----"
_KEY_PEM_MARKERS = (
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN RSA PRIVATE KEY-----",
    "-----BEGIN EC PRIVATE KEY-----",
    "-----BEGIN ENCRYPTED PRIVATE KEY-----",
)


class MtlsAuthIn(BaseModel):
    """环境级 mTLS 双向证书：客户端证书 + 私钥，可选私钥口令与自定义 CA。

    留空表示沿用已保存的内容；无 environment:secret_read 权限时接口不回显敏感 PEM，
    有权限的账号编辑时可见明文原值。
    """

    client_cert_pem: str | None = Field(default=None, max_length=65536)
    client_key_pem: str | None = Field(default=None, max_length=65536)
    key_password: str | None = Field(default=None, max_length=512)
    ca_cert_pem: str | None = Field(default=None, max_length=65536)

    @field_validator("client_cert_pem", "ca_cert_pem")
    @classmethod
    def _check_cert_pem(cls, value: str | None) -> str | None:
        text = (value or "").strip()
        if text and _CERT_PEM_MARKER not in text:
            raise ValueError("证书内容需为 PEM 格式（包含 -----BEGIN CERTIFICATE-----）")
        return text or None

    @field_validator("client_key_pem")
    @classmethod
    def _check_key_pem(cls, value: str | None) -> str | None:
        text = (value or "").strip()
        if text and not any(marker in text for marker in _KEY_PEM_MARKERS):
            raise ValueError("私钥内容需为 PEM 格式（-----BEGIN ... PRIVATE KEY-----）")
        return text or None


class MtlsAuthOut(BaseModel):
    enabled: bool = False
    cert_set: bool = False
    key_set: bool = False
    key_password_set: bool = False
    ca_set: bool = False
    # 明文 PEM / 口令仅在调用方拥有 environment:secret_read 权限时返回。
    client_cert_pem: str | None = None
    client_key_pem: str | None = None
    key_password: str | None = None
    ca_cert_pem: str | None = None


DEFAULT_BODY_TEMPLATE: dict = {
    "query": "{{query}}",
    "session_id": "{{session_id}}",
    "history": "{{history}}",
}

DEFAULT_EXTRACTORS: dict = {
    "final_answer": "$.data.answer",
    "session_id": "$.data.session_id",
    "intent": "$.data.intent",
    "generated_sql": "$.data.generated_sql",
    "api_params": "$.data.api_params",
    "raw_db_data": "$.data.raw_db_data",
}


class EnvironmentBase(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    description: str | None = None
    base_url: str = Field(min_length=1, max_length=512)
    health_path: str = Field(default="/health", max_length=256)
    api_method: str = "POST"
    api_path: str = Field(default="/api/chat", max_length=256)
    headers_template: dict[str, str] | None = None
    body_template: dict | str | None = Field(default_factory=lambda: dict(DEFAULT_BODY_TEMPLATE))
    is_stream: bool = False
    extractors: dict | None = Field(default_factory=lambda: dict(DEFAULT_EXTRACTORS))
    pre_hook: PreHookConfig | None = None
    # ---- ARCH-006：多步前置鉴权链 / Cookie 模板 / 外部底座绑定 ----
    pre_hooks: list[PreHookStep] | None = None
    cookies_template: dict[str, str] | None = None
    telemetry_provider_id: int | None = Field(default=None, ge=1)
    telemetry_binding: dict | None = None
    basic_auth: BasicAuthIn | None = None
    mtls: MtlsAuthIn | None = None
    session_mode: Literal["SERVER_RETURNED", "CLIENT_GENERATED"] = "SERVER_RETURNED"
    timeout_seconds: float = Field(default=60.0, gt=0, le=3600)
    max_concurrency: int = Field(default=10, ge=1, le=1000)
    verify_ssl: bool = True
    is_active: bool = True

    @field_validator("base_url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("base_url 必须以 http:// 或 https:// 开头")
        normalized = value.rstrip("/")
        # P0-04：保存时即拒绝非法 scheme / 嵌入凭据 / IP 字面量与 localhost 命中禁网段
        assert_url_syntax(normalized, field="base_url")
        return normalized

    @field_validator("health_path", "api_path")
    @classmethod
    def _check_relative_path(cls, value: str) -> str:
        # P0-04：路径字段只能是相对路径，禁止借绝对 URL 把请求发往其他主机
        return str(assert_relative_path(value, field="路径字段") or "")

    @field_validator("extractors")
    @classmethod
    def _check_extractors(cls, value: dict | None) -> dict | None:
        """条件规则对象严格校验（非法 422）；字符串表达式保持历史宽松行为。"""
        return validate_extractors(value)

    @field_validator("body_template")
    @classmethod
    def _check_body_template(cls, value: dict | str | None) -> dict | str | None:
        """字符串形态作为整段 Jinja2 模板校验语法（非法 422）；对象形态保持兼容。"""
        if isinstance(value, str):
            if not value.strip():
                return None
            return validate_jinja_template(value, where="body_template")
        return value

    @field_validator("api_method")
    @classmethod
    def _check_method(cls, value: str) -> str:
        method = value.upper()
        if method not in {"GET", "POST", "PUT", "PATCH"}:
            raise ValueError("仅支持 GET/POST/PUT/PATCH")
        return method


class EnvironmentCreate(EnvironmentBase):
    variables: list[EnvVariableIn] = Field(default_factory=list)
    visibility: Literal["SHARED", "PERSONAL"] | None = None
    # ARCH-001 §4.4 环境跨阶段协作双通道开关（服务端按阶段 / 权限强校验）
    allow_dev_debug: bool = False
    share_template_in_domain: bool = False

    @field_validator("variables")
    @classmethod
    def _unique_variable_keys(cls, items: list[EnvVariableIn]) -> list[EnvVariableIn]:
        seen: set[str] = set()
        for item in items:
            if item.key in seen:
                raise ValueError(f"环境变量名重复: {item.key}")
            seen.add(item.key)
        return items


class EnvironmentUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = None
    base_url: str | None = None
    health_path: str | None = Field(default=None, max_length=256)
    api_method: str | None = None
    api_path: str | None = Field(default=None, max_length=256)
    headers_template: dict[str, str] | None = None
    body_template: dict | str | None = None
    is_stream: bool | None = None
    extractors: dict | None = None

    @field_validator("base_url")
    @classmethod
    def _check_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.startswith(("http://", "https://")):
            raise ValueError("base_url 必须以 http:// 或 https:// 开头")
        normalized = value.rstrip("/")
        assert_url_syntax(normalized, field="base_url")
        return normalized

    @field_validator("health_path", "api_path")
    @classmethod
    def _check_relative_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return assert_relative_path(value, field="路径字段")

    @field_validator("api_method")
    @classmethod
    def _check_method(cls, value: str | None) -> str | None:
        if value is None:
            return None
        method = value.upper()
        if method not in {"GET", "POST", "PUT", "PATCH"}:
            raise ValueError("仅支持 GET/POST/PUT/PATCH")
        return method

    @field_validator("extractors")
    @classmethod
    def _check_extractors(cls, value: dict | None) -> dict | None:
        """条件规则对象严格校验（非法 422）；字符串表达式保持历史宽松行为。"""
        return validate_extractors(value)

    @field_validator("body_template")
    @classmethod
    def _check_body_template(cls, value: dict | str | None) -> dict | str | None:
        """字符串形态作为整段 Jinja2 模板校验语法（非法 422）；对象形态保持兼容。"""
        if isinstance(value, str):
            if not value.strip():
                return None
            return validate_jinja_template(value, where="body_template")
        return value

    pre_hook: PreHookConfig | None = None
    pre_hooks: list[PreHookStep] | None = None
    cookies_template: dict[str, str] | None = None
    telemetry_provider_id: int | None = Field(default=None, ge=1)
    telemetry_binding: dict | None = None
    basic_auth: BasicAuthIn | None = None
    mtls: MtlsAuthIn | None = None
    session_mode: Literal["SERVER_RETURNED", "CLIENT_GENERATED"] | None = None
    timeout_seconds: float | None = Field(default=None, gt=0, le=3600)
    max_concurrency: int | None = Field(default=None, ge=1, le=1000)
    verify_ssl: bool | None = None
    is_active: bool | None = None
    visibility: Literal["SHARED", "PERSONAL"] | None = None
    # ARCH-001 §4.4 环境跨阶段协作双通道开关
    allow_dev_debug: bool | None = None
    share_template_in_domain: bool | None = None


class EnvironmentOut(ORMModel):
    id: int
    code: str
    name: str
    description: str | None
    base_url: str
    health_path: str
    api_method: str
    api_path: str
    headers_template: dict | None
    body_template: dict | str | None
    is_stream: bool
    extractors: dict | None
    pre_hook: dict | None
    pre_hooks: list[dict] | None = None
    cookies_template: dict | None = None
    telemetry_provider_id: int | None = None
    telemetry_binding: dict | None = None
    basic_auth: BasicAuthOut | None = None
    mtls: MtlsAuthOut | None = None
    session_mode: str
    timeout_seconds: float
    max_concurrency: int = 10
    verify_ssl: bool
    is_active: bool
    visibility: str
    owner_user_id: int | None = None
    # ARCH-001 §4.4（存量行 / 测试桩可能为 None，序列化时按 False 处理）
    allow_dev_debug: bool | None = False
    share_template_in_domain: bool | None = False
    last_used_at: datetime | None = None
    is_archived: bool = False
    last_health_status: str | None
    last_health_latency_ms: float | None
    last_health_at: datetime | None
    last_health_message: str | None
    created_at: datetime
    updated_at: datetime
    variables: list[EnvVariableOut] = Field(default_factory=list)


class HealthCheckResult(BaseModel):
    ok: bool
    status_code: int | None = None
    latency_ms: float | None = None
    message: str
    checked_at: datetime

    model_config = {"from_attributes": True}


class EnvironmentUsage(BaseModel):
    environment_id: int
    case_count: int
    task_count: int


class VariableBatchUpdate(BaseModel):
    variables: list[EnvVariableIn]

    @model_validator(mode="after")
    def _unique_keys(self) -> VariableBatchUpdate:
        keys = [item.key for item in self.variables]
        if len(keys) != len(set(keys)):
            raise ValueError("变量名重复")
        return self


class DebugHistoryMessage(BaseModel):
    """交互式多轮调试历史消息（白名单 role 与长度上限）。"""

    role: Literal["user", "assistant"]
    content: str = Field(max_length=8000)


class EnvPreviewRequest(BaseModel):
    """请求报文预览：选一条示例用例，支持 T1 首轮或模拟续聊轮次（T2+）。"""

    case_id: int = Field(ge=1, description="示例用例 id")
    turn: int = Field(default=1, ge=1, le=20, description="预览轮次（>=2 时注入样例 session_id 与 history）")
    session_id: str | None = Field(default=None, max_length=256, description="可选自定义会话 ID")
    history: list[DebugHistoryMessage] = Field(
        default_factory=list, max_length=40, description="可选自定义历史对话消息"
    )


class EnvDebugChatRequest(BaseModel):
    """探活与交互式多轮调试：支持无用例直聊，或携带 session_id + history 续接多轮会话（不落库）。"""

    case_id: int | None = Field(default=None, ge=1, description="可选参考用例 id（带入其请求变量与默认提问）")
    query: str | None = Field(
        default=None, max_length=4000, description="调试消息内容，留空则使用用例配置的提问"
    )
    # 临时调试变量（如 ToC 临时测试账号 username/password），不写回环境配置
    debug_variables: dict[str, str] | None = Field(
        default=None, description="试跑临时变量，覆盖用例 request_variables"
    )
    session_id: str | None = Field(
        default=None, max_length=256, description="多轮续聊会话 ID（续传上轮返回的 session_id）"
    )
    history: list[DebugHistoryMessage] = Field(
        default_factory=list, max_length=40, description="多轮历史对话（user/assistant 交替）"
    )
    turn: int = Field(default=1, ge=1, le=40, description="当前多轮轮次（从 1 开始）")


class EnvDebugChatResult(BaseModel):
    """一次调试发送的请求报文与响应结果（只读，不落库）。"""

    ok: bool
    message: str
    persisted: bool = False
    query: str
    turn: int = 1
    latency_ms: float | None = None
    status_code: int | None = None
    session_mode_resolved: str
    session_id: str | None = None
    final_answer: str | None = None
    intent: str | None = None
    generated_sql: str | None = None
    api_params: Any = None
    raw_db_data: Any = None
    tool_calls: list | None = None
    request_preview: dict[str, Any] = Field(default_factory=dict)
    response: dict[str, Any] = Field(default_factory=dict)


class EnvPreviewResponse(BaseModel):
    """渲染后的请求报文与占位符来源标注（只读，不落库）。"""

    headers: dict[str, Any] = Field(default_factory=dict)
    body: Any = None
    origins: dict[str, str] = Field(default_factory=dict)
    session_mode_resolved: str
    session_id: str | None = None
    query: str | None = None
    turn: int = 1
    warnings: list[str] = Field(default_factory=list)
