<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { DataQueryTrace, TelemetryStepNode, TelemetryTrack } from '../../../types'
import { copyText } from '../../../utils/clipboard'
import { filterQueries, trackStatusLabel } from './telemetry'

const props = defineProps<{ track: TelemetryTrack }>()

const thinkingOpen = ref(true)
const onlyIssues = ref(false)
const rawOpen = ref(false)
const openNodes = ref<Set<string>>(new Set())
const openRows = ref<Set<string>>(new Set())

const PAGE_ROWS = 20

const rawQueries = computed(() =>
  Array.isArray(props.track?.data_queries)
    ? props.track.data_queries.filter((item): item is DataQueryTrace => Boolean(item && typeof item === 'object'))
    : [],
)
const queries = computed(() => filterQueries(rawQueries.value, onlyIssues.value))
const issueCount = computed(() => filterQueries(rawQueries.value, true).length)
const nodes = computed(() =>
  Array.isArray(props.track?.nodes)
    ? props.track.nodes.filter((item): item is TelemetryStepNode => Boolean(item && typeof item === 'object'))
    : [],
)
function queryColumns(query: DataQueryTrace): string[] {
  return Array.isArray(query.columns) ? query.columns : []
}

function queryKey(query: DataQueryTrace): string {
  return `${query.seq}-${query.engine}-${query.tool_name}`
}

function toggleRow(key: string): void {
  const next = new Set(openRows.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  openRows.value = next
}

function toggleNode(node: TelemetryStepNode): void {
  const next = new Set(openNodes.value)
  if (next.has(node.node_id)) next.delete(node.node_id)
  else next.add(node.node_id)
  openNodes.value = next
}

function formatCell(value: unknown): string {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value)
    } catch {
      return String(value)
    }
  }
  return String(value)
}

async function copy(value: unknown): Promise<void> {
  const text = typeof value === 'string' ? value : JSON.stringify(value, null, 2)
  await copyText(text ?? '')
}

function latencyText(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—'
  return value >= 1000 ? `${(value / 1000).toFixed(2)}s` : `${Math.round(value)}ms`
}

const statusLabel = computed(() => trackStatusLabel(props.track?.status))

// P2-10：切换轮次/轨道时重置所有展开态与筛选态，避免上一轨道的 openRows/openNodes 串到新轨道。
function resetPanelState(): void {
  thinkingOpen.value = true
  onlyIssues.value = false
  rawOpen.value = false
  openNodes.value = new Set()
  openRows.value = new Set()
}
watch(() => props.track, resetPanelState)
</script>

<template>
  <div class="tp">
    <div class="tp-head">
      <span class="tp-title">{{ track?.track_label || track?.track_key }}</span>
      <span class="tp-status" :class="String(track?.status).toLowerCase()">{{ statusLabel }}</span>
      <span class="sp" />
      <span class="tp-meta">{{ queries.length }} 条查询 · {{ nodes.length }} 个节点</span>
    </div>

    <!-- 1) 模型思考过程 -->
    <section v-if="track.model_thinking" class="tp-sec">
      <div class="tp-sec-head">
        <button type="button" class="tp-toggle" @click="thinkingOpen = !thinkingOpen">
          <span class="tp-chev" :class="{ open: thinkingOpen }">›</span>
          模型思考过程
        </button>
        <span class="sp" />
        <button type="button" class="tp-copy" @click="copy(track.model_thinking)">复制</button>
      </div>
      <pre v-if="thinkingOpen" class="tp-thinking">{{ track.model_thinking }}</pre>
    </section>

    <!-- 2) SQL / Cypher 多次执行与查询结果 -->
    <section class="tp-sec">
      <div class="tp-sec-head">
        <span class="tp-sec-title">SQL / Cypher 多次执行与查询结果</span>
        <span class="sp" />
        <span class="tp-meta">{{ queries.length }} / {{ rawQueries.length }}</span>
        <button
          type="button"
          class="tp-chip"
          :class="{ on: onlyIssues }"
          :disabled="!issueCount"
          @click="onlyIssues = !onlyIssues"
        >
          仅看异常或空结果（{{ issueCount }}）
        </button>
      </div>
      <div v-if="!queries.length" class="tp-empty">
        {{ onlyIssues ? '没有异常或空结果查询' : '本轨道没有 SQL / Cypher 查询记录' }}
      </div>
      <div v-for="query in queries" :key="queryKey(query)" class="tp-query">
        <div class="tp-query-head">
          <span class="tp-seq">#{{ query.seq }}</span>
          <span class="tp-engine" :class="String(query.engine).toLowerCase()">{{ query.engine }}</span>
          <span class="tp-tool">{{ query.tool_name || '查询' }}</span>
          <span class="tp-meta">{{ latencyText(query.latency_ms) }}</span>
          <span v-if="typeof query.row_count === 'number'" class="tp-meta">返回 {{ query.row_count }} 行</span>
          <span
            class="tp-state"
            :class="String(query.status ?? 'SUCCESS').toLowerCase()"
          >{{ query.status === 'ERROR' ? '异常' : '成功' }}</span>
          <span class="sp" />
          <button type="button" class="tp-copy" @click="copy(query.statement)">复制语句</button>
        </div>
        <pre class="tp-code">{{ query.statement }}</pre>
        <div class="tp-query-meta">
          <span v-if="query.datasource">数据源：{{ query.datasource }}</span>
          <span v-if="query.params">
            params：<code>{{ JSON.stringify(query.params) }}</code>
          </span>
        </div>

        <div v-if="query.status === 'ERROR'" class="tp-error">
          {{ query.error_message || '执行失败（后端未回传错误详情）' }}
        </div>
        <template v-else-if="queryColumns(query).length">
          <div class="tp-table-wrap">
            <table class="tp-table">
              <thead>
                <tr>
                  <th v-for="column in queryColumns(query)" :key="column">{{ column }}</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="(row, rowIndex) in (Array.isArray(query.rows) ? query.rows : []).slice(0, PAGE_ROWS)"
                  :key="rowIndex"
                >
                  <td v-for="(column, columnIndex) in queryColumns(query)" :key="column">
                    {{
                      formatCell(
                        Array.isArray(row)
                          ? row[columnIndex]
                          : row && typeof row === 'object'
                            ? (row as Record<string, unknown>)[column]
                            : row,
                      )
                    }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="tp-meta">
            共 {{ query.row_count ?? (Array.isArray(query.rows) ? query.rows : []).length }} 行
            <template v-if="(Array.isArray(query.rows) ? query.rows : []).length > PAGE_ROWS">
              · 已截断展示前 {{ PAGE_ROWS }} 行
            </template>
            <template v-else-if="query.rows_truncated">
              · 后端已按冷盘体积预算截断
            </template>
          </div>
        </template>
        <template v-else-if="query.rows">
          <button type="button" class="tp-toggle" @click="toggleRow(queryKey(query))">
            <span class="tp-chev" :class="{ open: openRows.has(queryKey(query)) }">›</span>
            查看格式化结果
          </button>
          <pre v-if="openRows.has(queryKey(query))" class="tp-code">{{ JSON.stringify(query.rows, null, 2) }}</pre>
        </template>
        <div v-else class="tp-empty">本次执行没有结果行</div>
      </div>
    </section>

    <!-- 3) 完整底座调用链步骤 -->
    <section class="tp-sec">
      <div class="tp-sec-head">
        <span class="tp-sec-title">完整底座调用链步骤</span>
        <span class="sp" />
        <span class="tp-meta">{{ nodes.length }} 个节点</span>
      </div>
      <div v-if="!nodes.length" class="tp-empty">本轨道没有节点记录</div>
      <div v-for="node in nodes" :key="node.node_id" class="tp-node">
        <button type="button" class="tp-node-head" @click="toggleNode(node)">
          <span class="tp-chev" :class="{ open: openNodes.has(node.node_id) }">›</span>
          <span class="tp-node-kind">{{ node.kind }}</span>
          <span class="tp-node-name">{{ node.name }}</span>
          <span v-if="node.hidden" class="tp-hidden">隐藏调用</span>
          <span class="sp" />
          <span class="tp-meta">{{ latencyText(node.latency_ms) }}</span>
          <span class="tp-state">{{ node.status || 'OK' }}</span>
        </button>
        <div v-if="openNodes.has(node.node_id)" class="tp-node-body">
          <div class="tp-node-kv">
            <span>输入</span>
            <pre class="tp-code">{{ JSON.stringify(node.input_data ?? null, null, 2) }}</pre>
          </div>
          <div class="tp-node-kv">
            <span>输出</span>
            <pre class="tp-code">{{ JSON.stringify(node.output_data ?? null, null, 2) }}</pre>
          </div>
        </div>
      </div>
    </section>

    <section v-if="track.raw_payload" class="tp-sec">
      <button type="button" class="tp-toggle" @click="rawOpen = !rawOpen">
        <span class="tp-chev" :class="{ open: rawOpen }">›</span>
        本轨道原始返回 raw_payload
      </button>
      <pre v-if="rawOpen" class="tp-code">{{ JSON.stringify(track.raw_payload, null, 2) }}</pre>
    </section>
  </div>
</template>

<style scoped>
.tp { display: flex; flex-direction: column; gap: 14px; }
.tp-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 11px; }
.tp-title { font-weight: 600; color: #111827; }
.tp-status { border-radius: 999px; padding: 1px 7px; border: 1px solid #e5e7eb; background: #fff; color: #6b7280; font-size: 9.5px; }
.tp-status.ready { background: #ecfdf5; border-color: #a7f3d0; color: #047857; }
.tp-status.error { background: #fff1f2; border-color: #fecdd3; color: #be123c; }
.tp-status.pending { background: #fffbeb; border-color: #fde68a; color: #b45309; }
.tp-meta { color: #6b7280; font-size: 10px; }
.sp { flex: 1; }
.tp-sec { border: 1px solid #eef0f4; border-radius: 10px; padding: 10px 12px; background: #fff; }
.tp-sec-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 11px; color: #374151; }
.tp-sec-title { font-weight: 600; }
.tp-toggle { display: inline-flex; align-items: center; gap: 5px; border: 0; background: none; color: #4f46e5; font-size: 11px; cursor: pointer; padding: 0; }
.tp-copy { border: 1px solid #e5e7eb; background: #fff; border-radius: 6px; padding: 1px 7px; color: #6b7280; font-size: 9.5px; cursor: pointer; }
.tp-copy:hover { color: #4f46e5; border-color: #c7d2fe; }
.tp-chev { display: inline-block; transition: transform 0.15s; }
.tp-chev.open { transform: rotate(90deg); }
.tp-thinking { white-space: pre-wrap; word-break: break-word; background: #f8fafc; border-radius: 8px; padding: 8px 10px; margin: 8px 0 0; font-size: 11px; line-height: 1.7; color: #334155; max-height: 40vh; overflow: auto; }
.tp-chip { border: 1px solid #e5e7eb; background: #fff; border-radius: 999px; padding: 1px 9px; font-size: 9.5px; color: #6b7280; cursor: pointer; }
.tp-chip.on { background: #fff1f2; border-color: #fecdd3; color: #be123c; }
.tp-chip:disabled { opacity: 0.5; cursor: default; }
.tp-empty { color: #9ca3af; font-size: 10.5px; padding: 8px 0; }
.tp-query { border: 1px solid #f0f0f4; border-radius: 9px; padding: 8px 10px; margin-top: 9px; background: #fcfcfd; }
.tp-query-head { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; font-size: 10px; color: #6b7280; }
.tp-seq { font-family: Consolas, monospace; color: #4f46e5; font-weight: 700; }
.tp-engine { border-radius: 5px; padding: 1px 6px; background: #eef2ff; color: #4338ca; font-size: 9px; }
.tp-engine.cypher { background: #ecfdf5; color: #047857; }
.tp-tool { font-family: Consolas, monospace; color: #374151; }
.tp-state { border-radius: 5px; padding: 1px 6px; background: #ecfdf5; color: #047857; font-size: 9px; }
.tp-state.error { background: #fff1f2; color: #be123c; }
.tp-code { white-space: pre-wrap; word-break: break-word; background: #0f172a; color: #e2e8f0; border-radius: 8px; padding: 8px 10px; font-size: 10.5px; line-height: 1.6; overflow: auto; max-height: 32vh; margin: 6px 0; }
.tp-query-meta { display: flex; gap: 12px; flex-wrap: wrap; color: #6b7280; font-size: 9.5px; }
.tp-query-meta code { font-family: Consolas, monospace; color: #374151; }
.tp-table-wrap { max-width: 100%; overflow: auto; margin-top: 7px; border: 1px solid #e5e7eb; border-radius: 8px; }
.tp-table { width: 100%; table-layout: fixed; border-collapse: collapse; font-size: 10.5px; }
.tp-table th, .tp-table td { border-bottom: 1px solid #f1f5f9; padding: 4px 9px; text-align: left; white-space: normal; overflow-wrap: anywhere; }
.tp-table th { background: #f8fafc; color: #475569; font-weight: 600; position: sticky; top: 0; }
.tp-error { background: #fff1f2; border: 1px solid #fecdd3; color: #be123c; border-radius: 8px; padding: 7px 9px; font-size: 10.5px; margin-top: 6px; }
.tp-node { border-bottom: 1px dashed #eef0f4; padding: 6px 0; }
.tp-node:last-child { border-bottom: 0; }
.tp-node-head { display: flex; align-items: center; gap: 7px; width: 100%; border: 0; background: none; padding: 2px 0; cursor: pointer; font-size: 10.5px; color: #374151; text-align: left; flex-wrap: wrap; }
.tp-node-kind { border-radius: 5px; padding: 0 5px; background: #f1f5f9; color: #475569; font-size: 9px; }
.tp-node-name { font-weight: 500; }
.tp-hidden { border-radius: 5px; padding: 0 5px; background: #fef3c7; color: #b45309; font-size: 9px; }
.tp-node-body { display: grid; gap: 6px; margin-top: 4px; }
.tp-node-kv { display: grid; gap: 2px; font-size: 9.5px; color: #6b7280; }
</style>
