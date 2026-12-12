"""MCP 工具统一的强类型返回模型。

这些模型同时驱动两件事：

1. 官方 Python MCP SDK 依据返回类型注解自动生成 ``outputSchema``；
2. 工具实际返回的 ``structuredContent`` 必须与 ``outputSchema`` 完全一致。

因此所有 42 个工具都返回 :class:`McpToolResult`，业务失败通过
``ok=False`` + :class:`McpErrorDetail` 表达，而不是抛出裸异常。
每次结果的 ``project`` 字段回显本次调用实际生效的项目（平台级调用为 ``None``）。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class McpPagination(BaseModel):
    """分页元信息。"""

    page: int = Field(description="当前页码，从 1 开始")
    page_size: int = Field(description="每页条数")
    total: int = Field(description="符合条件的总条数")
    has_more: bool = Field(description="是否还有下一页")


class McpErrorDetail(BaseModel):
    """可恢复的后端业务错误。"""

    code: str = Field(description="平台错误码，如 VALIDATION_ERROR / NOT_FOUND / CONFLICT")
    status_code: int = Field(description="后端 HTTP 状态码")
    message: str = Field(description="可读错误描述")
    hint: str | None = Field(default=None, description="下一步修正建议")


class McpResourceRef(BaseModel):
    """只读 MCP Resource 引用。"""

    uri: str = Field(description="关联的 agent-eval:// MCP Resource URI")
    name: str = Field(description="资源名称")
    mime_type: str = Field(default="application/json")


class McpToolResult(BaseModel):
    """所有 MCP 工具的统一结构化返回。"""

    ok: bool = True
    summary: str = Field(description="简明中文结论，便于 Agent 快速决策")
    data: dict[str, Any] | list[Any] | None = Field(
        default=None, description="结构化核心数据"
    )
    project: dict[str, Any] | None = Field(
        default=None,
        description="本次调用实际生效的项目（id / code / name）；平台级调用为 null",
    )
    pagination: McpPagination | None = None
    truncated: bool = Field(default=False, description="是否因上下文预算触发截断")
    web_url: str | None = Field(default=None, description="平台 Web 端直达或下载链接")
    resource_links: list[McpResourceRef] = Field(
        default_factory=list,
        description="按需通过 resources/read 展开的只读资源引用",
    )
    hints: list[str] = Field(default_factory=list, description="推荐的下一步操作提示")
    error: McpErrorDetail | None = None
