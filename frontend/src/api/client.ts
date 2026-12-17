/**
 * 轻量 fetch 封装：统一鉴权、错误结构、查询参数与 401 处理。
 * 后端错误体为 { code, message, path?, detail? }。
 */

const TOKEN_KEY = 'agent_eval_token'
const BASE_URL = '/api/v1'

export class ApiError extends Error {
  readonly status: number
  readonly code: string
  readonly detail: unknown

  constructor(status: number, code: string, message: string, detail?: unknown) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
    this.detail = detail
  }
}

export type QueryValue = string | number | boolean | null | undefined

export interface RequestOptions {
  query?: Record<string, QueryValue>
  body?: unknown
  formData?: FormData
  signal?: AbortSignal
  /** R1-D01：Onboarding / 全局审批等免项目请求不携带任何陈旧 X-Project-Id 头。 */
  skipProjectHeader?: boolean
}

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY)
}

/** 令牌过期时前端本地直接判定登录失效所用的统一错误信息（toast 层据此静默，不再弹红色提示）。 */
export const AUTH_EXPIRED_MESSAGE = '登录已过期，请重新登录'

/** 无需登录即可访问的接口：即使本地令牌已过期也照常发出（如登录页拉取注册配置）。 */
const PUBLIC_PATH_PREFIXES = ['/auth/login', '/auth/registration-config', '/auth/register']

/** 解析 JWT 的过期时间（秒）；非 JWT 或缺失时返回 null（交由服务端判定）。 */
function tokenExpiresAt(token: string | null): number | null {
  if (!token) return null
  const segments = token.split('.')
  if (segments.length !== 3) return null
  try {
    const payload = JSON.parse(atob(segments[1].replace(/-/g, '+').replace(/_/g, '/'))) as Record<string, unknown>
    const exp = Number(payload.exp)
    return Number.isFinite(exp) ? exp : null
  } catch {
    return null
  }
}

function isPublicPath(path: string): boolean {
  const normalized = path.startsWith('/') ? path : `/${path}`
  return PUBLIC_PATH_PREFIXES.some((prefix) => normalized.startsWith(prefix))
}

/**
 * 本地令牌已过期：不再发送注定 401 的请求（避免界面与控制台出现 401），
 * 直接清理令牌并派发登录失效事件，由 App 统一跳转登录页。
 */
function rejectExpiredToken(token: string | null, path: string): void {
  if (!token || isPublicPath(path)) return
  const exp = tokenExpiresAt(token)
  if (exp !== null && exp <= Date.now() / 1000) {
    notifyAuthExpired(token)
    throw new ApiError(401, 'AUTH_EXPIRED', AUTH_EXPIRED_MESSAGE)
  }
}

export function setToken(token: string | null): void {
  if (token) {
    localStorage.setItem(TOKEN_KEY, token)
  } else {
    localStorage.removeItem(TOKEN_KEY)
  }
}

/**
 * 清理本地令牌并去重派发登录失效事件（并发 401 只通知一次）。
 * 若传入触发 401/4401 时的旧令牌，且当前已轮换为新令牌（如刚修改密码），则忽略过期通知。
 */
export function notifyAuthExpired(failedToken?: string | null): void {
  const current = getToken()
  if (failedToken && current && current !== failedToken) {
    return
  }
  const hadToken = Boolean(current)
  setToken(null)
  if (hadToken) {
    window.dispatchEvent(new CustomEvent('auth:expired'))
  }
}

/** 令牌轮换（例如修改密码签发新 JWT）后通知在途 WebSocket 立即用新令牌重连。 */
export function notifyTokenRotated(): void {
  window.dispatchEvent(new CustomEvent('auth:token-rotated'))
}

function buildUrl(path: string, query?: Record<string, QueryValue>): string {
  const normalized = path.startsWith('/') ? path : `/${path}`
  const url = `${BASE_URL}${normalized}`
  if (!query) return url
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === '') continue
    params.append(key, String(value))
  }
  const qs = params.toString()
  return qs ? `${url}?${qs}` : url
}

const PLATFORM_PATH_PREFIXES = [
  '/auth/login',
  '/auth/registration-config',
  '/auth/register',
  '/auth/me',
  '/auth/tokens',
  '/auth/change-password',
  '/auth/logout',
  '/auth/ws-ticket',
  '/notifications',
  '/users',
  '/roles',
  '/grader',
  '/ops',
  // 注意：/audit-logs 不在平台前缀列表中——项目态查询必须携带 X-Project-Id；
  // 全平台查询由下方 `scope === 'all'` 分支显式去掉项目头。
  '/workspaces/my',
  '/workspaces/roles',
  '/workspaces/directory',
  '/workspaces/domains/overview',
  '/workspaces/invites',
  '/workspaces/domains',
]

// 每个 Tab 独立的内存态，彻底杜绝 localStorage 多标签页互相覆写导致串租户。
let activeProjectId: number | null = null

export function setActiveProjectId(id: number | null): void {
  activeProjectId = id
}

export function currentProjectId(): number | null {
  return activeProjectId
}

function projectHeader(path: string, query?: Record<string, QueryValue>): Record<string, string> {
  const normalized = path.startsWith('/') ? path : `/${path}`
  if (PLATFORM_PATH_PREFIXES.some((prefix) => normalized.startsWith(prefix))) return {}
  // 全平台审计视图由平台管理员跨项目查询，不携带当前项目头。
  if (normalized.startsWith('/audit-logs') && query?.scope === 'all') return {}
  const id = currentProjectId()
  return id ? { 'X-Project-Id': String(id) } : {}
}

async function parseBody(response: Response): Promise<unknown> {
  const contentType = response.headers.get('content-type') ?? ''
  if (contentType.includes('application/json')) {
    try {
      return await response.json()
    } catch {
      return null
    }
  }
  const text = await response.text()
  return text || null
}

function extractError(status: number, payload: unknown): ApiError {
  if (payload && typeof payload === 'object') {
    const body = payload as Record<string, unknown>
    const code = typeof body.code === 'string' ? body.code : `HTTP_${status}`
    let message =
      typeof body.message === 'string' ? body.message : `请求失败（HTTP ${status}）`
    if (Array.isArray(body.detail) && body.detail.length > 0) {
      const first = body.detail[0] as Record<string, unknown> | undefined
      if (first && typeof first.msg === 'string') {
        const location = Array.isArray(first.loc) ? first.loc.join('.') : ''
        message = location ? `${message}: ${location} ${first.msg}` : `${message}: ${first.msg}`
      }
    }
    return new ApiError(status, code, message, body.detail)
  }
  return new ApiError(status, `HTTP_${status}`, `请求失败（HTTP ${status}）`, payload)
}

export async function request<T>(
  method: string,
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  const headers: Record<string, string> = {
    Accept: 'application/json',
    ...(options.skipProjectHeader ? {} : projectHeader(path, options.query)),
  }
  const token = getToken()
  rejectExpiredToken(token, path)
  if (token) headers.Authorization = `Bearer ${token}`

  let body: BodyInit | undefined
  if (options.formData) {
    body = options.formData
  } else if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json'
    body = JSON.stringify(options.body)
  }

  let response: Response
  try {
    response = await fetch(buildUrl(path, options.query), {
      method,
      headers,
      body,
      signal: options.signal,
    })
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error
    throw new ApiError(0, 'NETWORK_ERROR', '无法连接后端服务，请确认 API 已启动')
  }

  const payload = response.status === 204 ? null : await parseBody(response)
  if (!response.ok) {
    if (response.status === 401 && path !== '/auth/login') {
      notifyAuthExpired(token)
    }
    throw extractError(response.status, payload)
  }
  return payload as T
}

export const http = {
  get: <T>(path: string, query?: Record<string, QueryValue>, signal?: AbortSignal) =>
    request<T>('GET', path, { query, signal }),
  post: <T>(path: string, body?: unknown, query?: Record<string, QueryValue>) =>
    request<T>('POST', path, { body, query }),
  put: <T>(path: string, body?: unknown) => request<T>('PUT', path, { body }),
  patch: <T>(path: string, body?: unknown) => request<T>('PATCH', path, { body }),
  delete: <T>(path: string) => request<T>('DELETE', path),
  upload: <T>(path: string, formData: FormData, query?: Record<string, QueryValue>) =>
    request<T>('POST', path, { formData, query }),
}

/** 不携带任何 X-Project-Id 的平台/Onboarding 请求（R1-D01 严格校验配套）。 */
export const platformHttp = {
  get: <T>(path: string, query?: Record<string, QueryValue>, signal?: AbortSignal) =>
    request<T>('GET', path, { query, signal, skipProjectHeader: true }),
  post: <T>(path: string, body?: unknown, query?: Record<string, QueryValue>) =>
    request<T>('POST', path, { body, query, skipProjectHeader: true }),
  put: <T>(path: string, body?: unknown) =>
    request<T>('PUT', path, { body, skipProjectHeader: true }),
  patch: <T>(path: string, body?: unknown) =>
    request<T>('PATCH', path, { body, skipProjectHeader: true }),
  delete: <T>(path: string) =>
    request<T>('DELETE', path, { skipProjectHeader: true }),
}

/** 生成带 token 的 WebSocket 地址（开发环境走 Vite 代理）。
 *  仅作兼容保留；新代码请使用 openWebSocket()，避免 JWT 经 URL 泄露到访问日志。 */
export function buildWebSocketUrl(path: string, params: Record<string, string | number> = {}): string {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) search.append(key, String(value))
  const token = getToken()
  if (token) search.append('token', token)
  const projectId = currentProjectId()
  if (projectId) search.append('project_id', String(projectId))
  const normalized = path.startsWith('/') ? path : `/${path}`
  return `${protocol}//${window.location.host}/api/v1${normalized}?${search.toString()}`
}

/**
 * 建立带鉴权的 WebSocket（P2-11）：先申请 60s 一次性票据，再以 ticket 查询参数握手，
 * JWT 不再出现在 URL / 访问日志中；服务端消费票据后仍按原周期复验账号状态。
 */
export async function openWebSocket(
  path: string,
  extra?: Record<string, string | number>,
): Promise<WebSocket> {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  const search = new URLSearchParams()
  const projectId = currentProjectId()
  if (projectId) search.append('project_id', String(projectId))
  for (const [key, value] of Object.entries(extra ?? {})) {
    if (value !== undefined && value !== null && String(value) !== '') {
      search.append(key, String(value))
    }
  }
  // 未登录直接拒绝，不再发起注定 401 的票据申请（否则登出后会按重连退避持续打接口）
  if (!getToken()) {
    throw new ApiError(401, 'UNAUTHORIZED', AUTH_EXPIRED_MESSAGE)
  }
  try {
    const issued = await request<{ ticket: string; expires_in: number }>(
      'POST',
      '/auth/ws-ticket',
      {},
    )
    search.append('ticket', issued.ticket)
  } catch (exc) {
    // AUDIT-043：仅当明确 404（旧后端没有 ws-ticket 端点）才回退 query token；
    // 429 / 5xx / 网络抖动等非 404 错误必须直接抛出交由重连退避处理，
    // 绝不能把明文 JWT 拼进 WS URL 泄露到反向代理访问日志。
    if (exc instanceof ApiError && exc.status === 401) notifyAuthExpired()
    if (!(exc instanceof ApiError) || exc.status !== 404) throw exc
    const token = getToken()
    if (token) search.append('token', token)
  }
  const normalized = path.startsWith('/') ? path : `/${path}`
  return new WebSocket(`${protocol}//${window.location.host}/api/v1${normalized}?${search.toString()}`)
}

/**
 * 下载导出文件：带 Bearer 令牌发起 fetch，先校验 HTTP 状态并透传 4xx/5xx 业务错误，
 * 成功后再触发浏览器下载保存，避免 422/403 错误被静默保存为损坏文件并误报成功。
 */
export async function downloadFile(path: string, filename: string, query?: Record<string, QueryValue>): Promise<void> {
  const headers: Record<string, string> = { ...projectHeader(path) }
  // P2-17：快照发起请求时的令牌；401 时仅在令牌未轮换的情况下才判定登录失效，
  // 与常规 request() 对齐，避免修改密码后在途的旧下载 401 误登出。
  const requestToken = getToken()
  rejectExpiredToken(requestToken, path)
  if (requestToken) headers.Authorization = `Bearer ${requestToken}`

  let response: Response
  try {
    response = await fetch(buildUrl(path, query), { method: 'GET', headers })
  } catch {
    throw new ApiError(0, 'NETWORK_ERROR', '无法连接后端服务，请确认 API 已启动')
  }

  if (!response.ok) {
    const payload = await parseBody(response)
    if (response.status === 401) notifyAuthExpired(requestToken)
    throw extractError(response.status, payload)
  }

  let resolvedName = filename
  const disposition = response.headers.get('content-disposition') ?? ''
  const utf8Match = /filename\*=UTF-8''([^;\n]+)/i.exec(disposition)
  const plainMatch = /filename="?([^";\n]+)"?/i.exec(disposition)
  if (utf8Match?.[1]) {
    try {
      resolvedName = decodeURIComponent(utf8Match[1])
    } catch {
      resolvedName = filename
    }
  } else if (plainMatch?.[1]) {
    resolvedName = plainMatch[1]
  }

  const blob = await response.blob()
  const objectUrl = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = objectUrl
  anchor.download = resolvedName
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 10_000)
}
