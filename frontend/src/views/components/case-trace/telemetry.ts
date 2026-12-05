/** ARCH-006 外部调用链多轨前端工具（纯函数，便于单测）。 */
import type { DataQueryTrace, TelemetryTracks, TurnTrace } from '../../../types'

export interface TelemetryTrackSummary {
  key: string
  label: string
  status: string
  hasThinking: boolean
  sqlCount: number
  cypherCount: number
  otherCount: number
  queryCount: number
}

export interface TelemetrySummary {
  tracks: TelemetryTrackSummary[]
  sqlCount: number
  cypherCount: number
  otherCount: number
  queryCount: number
  hasThinking: boolean
}

export function telemetryTracksOf(
  turn: TurnTrace | { telemetry_tracks?: TelemetryTracks | null } | null | undefined,
): TelemetryTracks {
  const tracks = turn?.telemetry_tracks
  return tracks && typeof tracks === 'object' ? tracks : {}
}

export function summarizeTrack(track: {
  track_key: string
  track_label: string
  status?: string
  model_thinking?: string | null
  data_queries?: DataQueryTrace[]
}): TelemetryTrackSummary {
  const queries = Array.isArray(track?.data_queries)
    ? track.data_queries.filter((item): item is DataQueryTrace => Boolean(item && typeof item === 'object'))
    : []
  const count = (engine: string) =>
    queries.filter((item) => String(item.engine ?? '').toUpperCase() === engine).length
  return {
    key: track?.track_key ?? '',
    label: track?.track_label || track?.track_key || '',
    status: track?.status ?? 'READY',
    hasThinking: Boolean((track?.model_thinking ?? '').trim()),
    sqlCount: count('SQL'),
    cypherCount: count('CYPHER'),
    otherCount: count('OTHER'),
    queryCount: queries.length,
  }
}

export function telemetrySummary(tracks: TelemetryTracks | null | undefined): TelemetrySummary {
  const values = Object.values(tracks ?? {}).filter(
    (track): track is NonNullable<TelemetryTracks[string]> => Boolean(track && typeof track === 'object'),
  )
  const summaries = values.map((track) => summarizeTrack(track))
  return {
    tracks: summaries,
    sqlCount: summaries.reduce((sum, item) => sum + item.sqlCount, 0),
    cypherCount: summaries.reduce((sum, item) => sum + item.cypherCount, 0),
    otherCount: summaries.reduce((sum, item) => sum + item.otherCount, 0),
    queryCount: summaries.reduce((sum, item) => sum + item.queryCount, 0),
    hasThinking: summaries.some((item) => item.hasThinking),
  }
}

/** 抽屉「仅看异常或空结果」过滤：错误、空行、无结果均视为需要关注。 */
export function filterQueries(
  queries: DataQueryTrace[],
  onlyIssues: boolean,
): DataQueryTrace[] {
  if (!onlyIssues) return queries
  return queries.filter((item) => {
    if (String(item.status ?? '').toUpperCase() === 'ERROR') return true
    if (item.error_message) return true
    if (typeof item.row_count === 'number') return item.row_count === 0
    return !Array.isArray(item.rows) || item.rows.length === 0
  })
}

export function trackStatusLabel(status: string): string {
  switch (String(status).toUpperCase()) {
    case 'READY':
      return '已就绪'
    case 'PENDING':
      return '等待中'
    case 'MISSING':
      return '未命中'
    case 'ERROR':
      return '异常'
    default:
      return status || '未知'
  }
}

/** P2-10：只要执行存在且不是 NONE，FAILED / ENRICHED 均允许手工重拉。 */
export function canRefreshTelemetry(
  hasDetail: boolean,
  status: string | null | undefined,
): boolean {
  return hasDetail && String(status ?? 'NONE').toUpperCase() !== 'NONE'
}

export function telemetryStatusLabel(status: string | null | undefined): string {
  switch (String(status ?? 'NONE').toUpperCase()) {
    case 'PENDING':
      return '等待异步回填'
    case 'PARTIAL':
      return '部分轨道已就绪'
    case 'ENRICHED':
      return '全量轨道已补齐'
    case 'FAILED':
      return '回填失败'
    default:
      return ''
  }
}
