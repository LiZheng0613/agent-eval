/** 证据渲染用的小工具：JSON 高亮、字节数、长度截断。 */

export function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

export function textOf(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

export function pretty(value: unknown): string {
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value, null, 2) ?? ''
  } catch {
    return String(value)
  }
}

/** 极简 JSON 高亮：先对原始 JSON 分词再逐段转义着色，避免 &quot; 破坏匹配且安全防 XSS。 */
export function highlightJson(value: unknown): string {
  const raw = pretty(value)
  if (!raw) return '<span class="j-nul">—</span>'
  const tokenRe =
    /("(?:\\u[a-fA-F0-9]{4}|\\[^u]|[^\\"])*"(\s*:)?|\b(?:true|false)\b|\bnull\b|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)/g
  let out = ''
  let lastIndex = 0
  for (const m of raw.matchAll(tokenRe)) {
    const idx = m.index ?? 0
    if (idx > lastIndex) out += escapeHtml(raw.slice(lastIndex, idx))
    const match = m[0]
    const safe = escapeHtml(match)
    if (match.startsWith('"')) {
      out += match.trimEnd().endsWith(':')
        ? `<span class="j-key">${safe}</span>`
        : `<span class="j-str">${safe}</span>`
    } else if (match === 'true' || match === 'false') {
      out += `<span class="j-bool">${safe}</span>`
    } else if (match === 'null') {
      out += `<span class="j-nul">${safe}</span>`
    } else {
      out += `<span class="j-num">${safe}</span>`
    }
    lastIndex = idx + match.length
  }
  if (lastIndex < raw.length) out += escapeHtml(raw.slice(lastIndex))
  return out
}

export function byteSize(value: unknown): string {
  const text = typeof value === 'string' ? value : pretty(value)
  if (!text) return '0 B'
  try {
    return `${new Blob([text]).size} B`
  } catch {
    return `${text.length} B`
  }
}

export function lineCount(value: unknown): number {
  const text = typeof value === 'string' ? value : pretty(value)
  if (!text) return 0
  return text.split('\n').length
}

export function shortHash(value: string | null | undefined, keep = 10): string {
  if (!value) return '—'
  return value.length <= keep + 4 ? value : `${value.slice(0, keep)}…${value.slice(-4)}`
}

export function statusText(status: string | null | undefined): string {
  const map: Record<string, string> = {
    DONE: '已追问',
    SKIPPED: '未触发',
    ERROR: '追问失败',
    PENDING: '等待中',
    RUNNING: '执行中',
    SUCCEEDED: '成功',
    FAILED: '失败',
    PASSED: '通过',
  }
  if (!status) return '—'
  return map[status] ?? status
}

export function inputSourceText(source: string | null | undefined): string {
  const map: Record<string, string> = {
    SIMULATOR: '模拟用户',
    STATIC: '用例脚本',
    INITIAL: '用例首问',
    MANUAL: '人工输入',
  }
  if (!source) return '—'
  return map[source] ?? source
}

// ---------------------------------------------------------------- 原始报文

type Json = Record<string, unknown>

function asRecord(value: unknown): Json | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Json) : null
}

function headerPairs(payload: Json | null): Array<[string, string]> {
  const headers = asRecord(payload?.headers)
  if (!headers) return []
  return Object.entries(headers).map(([key, value]) => [key, String(value)] as [string, string])
}

function shellQuote(value: string): string {
  return `'${value.replace(/'/g, `'\\''`)}'`
}

/** 请求体既可能是对象也可能是已渲染好的字符串，统一按原文输出。 */
function bodyText(value: unknown): string {
  if (value === null || value === undefined) return ''
  return typeof value === 'string' ? value : textOf(value)
}

function splitUrl(url: string): { host: string; target: string } {
  try {
    const parsed = new URL(url)
    return { host: parsed.host, target: `${parsed.pathname}${parsed.search}` }
  } catch {
    return { host: '', target: url }
  }
}

/** 生成可直接粘到终端跑的 cURL，包含方法、地址、请求头与请求体。 */
export function buildCurl(payload: Json | null | undefined): string {
  if (!payload) return ''
  const method = String(payload.method || 'POST').toUpperCase()
  let url = String(payload.url || '')
  if (!url) return ''
  const body = payload.body
  const search = new URLSearchParams()
  if (method === 'GET' && asRecord(body)) {
    for (const [key, value] of Object.entries(asRecord(body) ?? {})) {
      if (value === null || value === undefined) continue
      search.append(key, typeof value === 'object' ? textOf(value) : String(value))
    }
    if (search.toString()) url += `${url.includes('?') ? '&' : '?'}${search.toString()}`
  }
  const lines = [`curl -X ${method} ${shellQuote(url)}`]
  for (const [key, value] of headerPairs(payload)) {
    lines.push(`  -H ${shellQuote(`${key}: ${value}`)}`)
  }
  if (method !== 'GET') {
    const text = bodyText(body)
    if (text) lines.push(`  --data-raw ${shellQuote(text)}`)
  }
  return lines.join(' \\\n')
}

/** 原始 HTTP 请求报文：请求行 + Host + 请求头 + 空行 + body。 */
export function buildHttpRequest(payload: Json | null | undefined): string {
  if (!payload) return ''
  const method = String(payload.method || 'POST').toUpperCase()
  const url = String(payload.url || '')
  const { host, target } = splitUrl(url)
  const lines = [`${method} ${target || '/'} HTTP/1.1`]
  if (host) lines.push(`Host: ${host}`)
  for (const [key, value] of headerPairs(payload)) lines.push(`${key}: ${value}`)
  const text = bodyText(payload.body)
  if (text) lines.push('', text)
  return lines.join('\n')
}

/** 原始 HTTP 响应报文：状态行 + 响应头 + 空行 + body（SSE 用聚合内容）。 */
export function buildHttpResponse(payload: Json | null | undefined): string {
  if (!payload) return ''
  const status = payload.status_code ?? payload.status ?? '—'
  const lines = [`HTTP/1.1 ${status}`]
  for (const [key, value] of headerPairs(payload)) lines.push(`${key}: ${value}`)
  const text =
    String(payload.mode ?? '') === 'sse'
      ? bodyText(payload.content)
      : bodyText(payload.body ?? payload.content)
  if (text) lines.push('', text)
  return lines.join('\n')
}

/** 流式响应只落库最后若干帧，这里按原始顺序拼接，供复制到其他工具比对。 */
export function buildFrames(frames: unknown[] | null | undefined): string {
  if (!frames?.length) return ''
  return frames.map((frame) => bodyText(frame)).filter(Boolean).join('\n\n')
}
