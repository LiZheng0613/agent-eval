import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  canRefreshTelemetry,
  filterQueries,
  summarizeTrack,
  telemetryStatusLabel,
  telemetrySummary,
  telemetryTracksOf,
} from '../../src/views/components/case-trace/telemetry.ts'

const queries = [
  {
    seq: 1,
    engine: 'CYPHER',
    tool_name: 'graph',
    statement: 'MATCH (n) RETURN n',
    status: 'SUCCESS',
    row_count: 4,
    columns: ['n'],
    rows: [[1], [2], [3], [4]],
  },
  {
    seq: 2,
    engine: 'SQL',
    tool_name: 'bill',
    statement: 'SELECT 1',
    status: 'SUCCESS',
    row_count: 0,
    columns: ['a'],
    rows: [],
  },
  {
    seq: 3,
    engine: 'SQL',
    tool_name: 'bill',
    statement: 'SELECT broken',
    status: 'ERROR',
    error_message: 'syntax error',
    columns: [],
    rows: [],
  },
]

test('多轨摘要统计 SQL / Cypher 次数与思考标记', () => {
  const tracks = {
    session_sync: {
      track_key: 'session_sync',
      track_label: '底座会话链 · 实时',
      status: 'READY',
      model_thinking: '实时思考',
      data_queries: queries.slice(0, 1),
      nodes: [],
    },
    detail_async: {
      track_key: 'detail_async',
      track_label: '底座深度链 · 异步详情',
      status: 'READY',
      model_thinking: null,
      data_queries: queries.slice(1),
      nodes: [],
    },
  }
  const summary = telemetrySummary(tracks as never)
  assert.equal(summary.tracks.length, 2)
  assert.equal(summary.sqlCount, 2)
  assert.equal(summary.cypherCount, 1)
  assert.equal(summary.queryCount, 3)
  assert.equal(summary.hasThinking, true)
})

test('仅看异常或空结果过滤：错误与 0 行命中', () => {
  const issues = filterQueries(queries as never, true)
  assert.deepEqual(issues.map((item) => item.seq), [2, 3])
  assert.equal(filterQueries(queries as never, false).length, 3)
})

test('FAILED / ENRICHED 均允许手工重拉，NONE 与无详情不允许', () => {
  assert.equal(canRefreshTelemetry(true, 'FAILED'), true)
  assert.equal(canRefreshTelemetry(true, 'ENRICHED'), true)
  assert.equal(canRefreshTelemetry(true, 'PARTIAL'), true)
  assert.equal(canRefreshTelemetry(true, 'NONE'), false)
  assert.equal(canRefreshTelemetry(false, 'FAILED'), false)
})

test('空轨道与状态文案降级', () => {
  assert.deepEqual(telemetryTracksOf(null), {})
  assert.deepEqual(telemetryTracksOf({ telemetry_tracks: null }), {})
  assert.equal(telemetryStatusLabel('PENDING'), '等待异步回填')
  assert.equal(telemetryStatusLabel('ENRICHED'), '全量轨道已补齐')
  const track = summarizeTrack({
    track_key: 'k',
    track_label: '轨道',
    status: 'ERROR',
    data_queries: [],
  })
  assert.equal(track.status, 'ERROR')
  assert.equal(track.queryCount, 0)
})
