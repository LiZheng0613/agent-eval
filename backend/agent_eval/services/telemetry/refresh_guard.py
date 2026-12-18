"""手工 / 批量「重拉调用链」的前置守卫（D5-02 / D5-03）。

阶段 B 收敛（ENRICHED / FAILED）时会立即删除阶段 A 的动态密钥旁路文件（P1-05），
但「重拉调用链」会把同一记录重新推回阶段 B 并再次写盘：

* D5-02：若该执行曾携带运行期动态密钥，重拉后新写入的 Trace 将失去动态凭据脱敏集；
* D5-03：冷盘 Trace 已被保留期清理时，重拉会「复活」一个只含遥测的孤儿 Trace 文件。

两个入口（单笔 ``executions.refresh_execution_telemetry`` 与任务级
``telemetry.batch_refresh``）在重置 ``telemetry_status`` 之前都必须先经过本守卫。
"""

from __future__ import annotations

from agent_eval.services.storage.trace_store import TraceStorageError, trace_store

#: 冷盘根键 telemetry 中的元数据标记（由 scheduler._commit_result 写入，不含密钥值）。
RUNTIME_SECRETS_DISCARDED_KEY = "runtime_secrets_discarded"

TRACE_MISSING_REASON = (
    "冷盘 Trace 文件已不存在（可能已被保留期清理），重拉会复活仅含遥测的孤儿文件，已拒绝"
)
TRACE_CORRUPT_REASON = (
    "冷盘 Trace 文件损坏或格式非法，无法校验重拉安全性，已拒绝"
)
RUNTIME_SECRETS_DISCARDED_REASON = (
    "该执行的阶段 A 运行期动态密钥已随阶段 B 收敛删除，重拉写入的 Trace 将失去动态凭据脱敏，已拒绝"
)
RUNTIME_SECRETS_PRESENT_REASON = (
    "该执行仍保留阶段 A 运行期动态密钥旁路文件（尚未安全收敛丢弃），"
    "重拉写入可能导致动态凭据脱敏不一致，已拒绝"
)


async def telemetry_refresh_block_reason(
    *,
    project_id: int,
    trace_ref: str | None,
    domain_code: str | None = None,
    stage: str | None = None,
    telemetry_status: str | None = None,
) -> str | None:
    """返回不可重拉的原因；``None`` 表示可以重拉。

    没有冷盘引用的记录阶段 B 不会写盘（直接收敛），不构成风险，直接放行。
    """
    if not trace_ref:
        return None
    size = await trace_store.estimate_decompressed_size(
        project_id=int(project_id), ref=str(trace_ref), domain_code=domain_code, stage=stage
    )
    if size is None:
        # D5-03：行仍在、文件已删 —— 不得让 _save_sync(merge=True) 重新创建文件。
        return TRACE_MISSING_REASON
    try:
        data = await trace_store.read_execution_trace(
            project_id=int(project_id), ref=str(trace_ref), domain_code=domain_code, stage=stage
        )
    except TraceStorageError:
        # R1-A15：坏冷盘 Trace 不阻断刷新检查（也不 500），按不可安全重拉拒绝。
        return TRACE_CORRUPT_REASON
    telemetry = (data or {}).get("telemetry")
    if isinstance(telemetry, dict) and telemetry.get(RUNTIME_SECRETS_DISCARDED_KEY):
        # D5-02：动态密钥旁路文件已删除，重拉写盘无法再对运行期凭据脱敏。
        return RUNTIME_SECRETS_DISCARDED_REASON
    # R2-A30 / SR-09：仅当执行已处于收敛终态（ENRICHED / FAILED）且 .secrets.enc
    # 仍残留磁盘时才拒绝重拉；PENDING / PARTIAL 仍在退避重试链路中，必须正常放行。
    status = (
        str(telemetry_status).upper()
        if telemetry_status is not None
        else None
    )
    terminal = status is None or status in {"ENRICHED", "FAILED"}
    if terminal and await trace_store.execution_secrets_exist(
        project_id=int(project_id), ref=str(trace_ref), domain_code=domain_code, stage=stage
    ):
        return RUNTIME_SECRETS_PRESENT_REASON
    return None


__all__ = [
    "RUNTIME_SECRETS_DISCARDED_KEY",
    "RUNTIME_SECRETS_DISCARDED_REASON",
    "RUNTIME_SECRETS_PRESENT_REASON",
    "TRACE_CORRUPT_REASON",
    "TRACE_MISSING_REASON",
    "telemetry_refresh_block_reason",
]
