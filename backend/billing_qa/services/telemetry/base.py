"""可插拔外部调用链回填 SPI 契约（ARCH-006 §5.2）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar, Literal, Protocol, runtime_checkable

import httpx

TrackStatus = Literal["READY", "PENDING", "MISSING", "ERROR"]
ResultStatus = Literal["COMPLETE", "RETRY_LATER", "PERMANENT_ERROR"]


@dataclass(frozen=True, slots=True)
class TurnInputSnapshot:
    """交给插件的最小轮次快照（不含任何底座私有结构）。"""

    turn_index: int
    query: str
    final_answer: str | None
    session_id: str | None
    started_at: datetime
    finished_at: datetime | None
    request_payload: dict[str, Any] | None = None
    response_metadata: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class TelemetryCollectContext:
    """一次回填调用的只读上下文；``http_client`` 由平台托管。"""

    execution_id: int
    trace_uid: str
    project_id: int
    session_id: str | None
    started_at: datetime
    finished_at: datetime | None
    hook_variables: dict[str, Any]
    request_variables: dict[str, Any]
    binding_config: dict[str, Any]
    provider_config: dict[str, Any]
    turns: tuple[TurnInputSnapshot, ...]
    http_client: httpx.AsyncClient


@dataclass(slots=True)
class DataQueryTrace:
    """单轮内每次 SQL / Cypher 查询语句与结果的标准化条目。"""

    seq: int
    engine: Literal["SQL", "CYPHER", "OTHER"]
    tool_name: str
    statement: str
    datasource: str | None = None
    params: dict[str, Any] | list[Any] | None = None
    status: Literal["SUCCESS", "ERROR"] = "SUCCESS"
    latency_ms: float | None = None
    row_count: int | None = None
    columns: list[str] | None = None
    rows: list[Any] | None = None
    raw_result: Any = None
    error_message: str | None = None
    #: P1-3：``rows`` 是否因冷盘体积预算被截断（``row_count`` 仍为完整行数）。
    rows_truncated: bool = False


@dataclass(slots=True)
class TelemetryStepNode:
    """外部运行底座步骤节点（保留异构结构，不与主 tool_calls 混杂）。"""

    node_id: str
    kind: str
    name: str
    parent_id: str | None = None
    status: str = "OK"
    latency_ms: float | None = None
    hidden: bool = False
    input_data: Any = None
    output_data: Any = None
    raw: dict[str, Any] | None = None


@dataclass(slots=True)
class TelemetryTrackPayload:
    """单套外部调用链轨道（多轨按 ``track_key`` 独立共存）。"""

    track_key: str
    track_label: str
    status: TrackStatus = "READY"
    model_thinking: str | None = None
    data_queries: list[DataQueryTrace] = field(default_factory=list)
    nodes: list[TelemetryStepNode] = field(default_factory=list)
    trace_url: str | None = None
    raw_payload: dict[str, Any] | None = None


@dataclass(slots=True)
class TurnTelemetryPatch:
    turn_index: int
    tracks: dict[str, TelemetryTrackPayload] = field(default_factory=dict)
    extra: dict[str, Any] | None = None


@dataclass(slots=True)
class TelemetryCollectResult:
    """插件统一返回结果：框架据此推进状态机与退避重试。"""

    status: ResultStatus = "COMPLETE"
    patches: list[TurnTelemetryPatch] = field(default_factory=list)
    reason: str | None = None
    is_partial: bool = False
    meta: dict[str, Any] | None = None

    @classmethod
    def complete(
        cls,
        patches: list[TurnTelemetryPatch] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> TelemetryCollectResult:
        return cls(status="COMPLETE", patches=list(patches or []), meta=meta)

    @classmethod
    def partial(
        cls,
        patches: list[TurnTelemetryPatch] | None = None,
        *,
        reason: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> TelemetryCollectResult:
        return cls(
            status="RETRY_LATER",
            patches=list(patches or []),
            reason=reason,
            is_partial=True,
            meta=meta,
        )

    @classmethod
    def retry_later(
        cls,
        reason: str | None = None,
        patches: list[TurnTelemetryPatch] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> TelemetryCollectResult:
        return cls(
            status="RETRY_LATER",
            patches=list(patches or []),
            reason=reason,
            meta=meta,
        )

    @classmethod
    def permanent_error(
        cls, reason: str | None = None, meta: dict[str, Any] | None = None
    ) -> TelemetryCollectResult:
        return cls(status="PERMANENT_ERROR", reason=reason, meta=meta)


@runtime_checkable
class BaseTelemetryProvider(Protocol):
    """Python SPI 插件契约（模式 B）。"""

    provider_type: str
    display_name: str
    config_schema: dict[str, Any]

    async def health_check(
        self, client: httpx.AsyncClient, config: dict[str, Any]
    ) -> tuple[bool, str]: ...

    async def collect_session_sync(
        self, ctx: TelemetryCollectContext
    ) -> TelemetryCollectResult: ...

    async def collect_turns_async(
        self, ctx: TelemetryCollectContext
    ) -> TelemetryCollectResult: ...


class TelemetryProviderContractTest:
    """插件录制样本离线回归基类：传入工厂与录制 JSON，本地零外部依赖。

    子类只需设置 ``provider_factory`` 与 ``recorded_case``（含
    ``session_payload`` / ``list_payload`` / ``detail_payload``），即可复用
    统一断言：轨道 key、查数条目字段完整性与多轨互不覆盖。
    """

    provider_factory: Any = None
    recorded_case: ClassVar[dict[str, Any]] = {}

    @staticmethod
    def assert_track(patch: TurnTelemetryPatch, track_key: str) -> TelemetryTrackPayload:
        assert track_key in patch.tracks, f"缺少轨道 {track_key}"
        track = patch.tracks[track_key]
        assert track.track_key == track_key
        assert track.track_label
        return track

    @staticmethod
    def assert_data_query_fields(query: DataQueryTrace) -> None:
        assert query.engine in {"SQL", "CYPHER", "OTHER"}
        assert query.statement
        assert query.seq >= 1
        if query.status == "SUCCESS":
            assert query.row_count is None or query.row_count >= 0


__all__ = [
    "BaseTelemetryProvider",
    "DataQueryTrace",
    "ResultStatus",
    "TelemetryCollectContext",
    "TelemetryCollectResult",
    "TelemetryProviderContractTest",
    "TelemetryStepNode",
    "TelemetryTrackPayload",
    "TrackStatus",
    "TurnInputSnapshot",
    "TurnTelemetryPatch",
]
