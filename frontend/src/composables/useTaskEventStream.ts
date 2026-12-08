/**
 * 批量任务实时事件流（全局单连接）。
 *
 * 多个页面（任务列表 / 测试大盘 / 用例详情 / 执行详情）共用一条 `/ws/tasks`
 * WebSocket，按需订阅与退订；最后一个订阅者离开时关闭连接。
 * 页面不再使用定时器轮询，刷新完全由服务端事件驱动。
 */

import { onBeforeUnmount, onMounted } from 'vue'

import { getToken, notifyAuthExpired, openWebSocket } from '../api/client'
import type { TaskProgressEvent } from '../types'

type EventHandler = (event: TaskProgressEvent) => void
type OpenHandler = () => void

const handlers = new Set<EventHandler>()
const openHandlers = new Set<OpenHandler>()
let socket: WebSocket | null = null
let reconnectTimer: number | null = null
let connecting = false
// AUDIT-059：与 useNotificationStream 一致的连接代次；换票 / 卸载期间迟到的
// 异步握手结果必须立即丢弃并关闭，杜绝孤儿 `/ws/tasks` 连接。
let connectionGeneration = 0
// 指数退避重连：1s 起步、每次翻倍、30s 封顶，连接成功后归零。
// 固定 3s 无限重连会在后端重启/网络抖动时形成重连风暴，
// 且每次连上都会触发订阅页的全量数据 reload，恰好在服务端最脆弱的时刻加压。
const RECONNECT_BASE_MS = 1_000
const RECONNECT_MAX_MS = 30_000
let reconnectAttempts = 0

function scheduleReconnect(): void {
  if (reconnectTimer !== null || handlers.size === 0) return
  const delay = Math.min(RECONNECT_BASE_MS * 2 ** reconnectAttempts, RECONNECT_MAX_MS)
  reconnectAttempts += 1
  reconnectTimer = window.setTimeout(() => {
    reconnectTimer = null
    connect()
  }, delay)
}

function reconnectWithFreshToken(): void {
  connectionGeneration += 1
  if (reconnectTimer !== null) {
    window.clearTimeout(reconnectTimer)
    reconnectTimer = null
  }
  reconnectAttempts = 0
  if (socket) {
    socket.onopen = null
    socket.onmessage = null
    socket.onclose = null
    socket.onerror = null
    socket.close()
    socket = null
  }
  connecting = false
  if (handlers.size > 0 && getToken()) {
    connect()
  }
}

if (typeof window !== 'undefined') {
  window.addEventListener('auth:token-rotated', reconnectWithFreshToken)
  window.addEventListener('workspace:changed', reconnectWithFreshToken)
}

function connect(): void {
  const wsToken = getToken()
  if (socket || connecting || handlers.size === 0 || !wsToken) return
  connecting = true
  const generation = ++connectionGeneration
  // P2-11：先申请一次性票据再握手，JWT 不再出现在 URL 中
  void openWebSocket('/ws/tasks')
    .then((ws) => {
      if (generation !== connectionGeneration || handlers.size === 0) {
        // 握手期间发生换票 / 卸载 / 新连接：丢弃这条迟到的 socket。
        try {
          ws.close()
        } catch {
          // ignore
        }
        return
      }
      socket = ws
      ws.onopen = () => {
        if (socket !== ws) return
        connecting = false
        reconnectAttempts = 0
        openHandlers.forEach((handler) => handler())
      }
      ws.onmessage = (message) => {
        if (socket !== ws) return
        try {
          const event = JSON.parse(String(message.data)) as TaskProgressEvent
          handlers.forEach((handler) => handler(event))
        } catch {
          // 忽略非 JSON 帧
        }
      }
      ws.onerror = () => {
        try {
          ws.close()
        } catch {
          // ignore
        }
      }
      ws.onclose = (event) => {
        if (socket === ws) {
          connecting = false
          socket = null
        }
        // 4401=鉴权失效（若是旧令牌被改密轮换则用新令牌重连，否则触发登出），4403=无任务读权限
        if (event.code === 4401) {
          const latest = getToken()
          if (latest && latest !== wsToken) {
            reconnectAttempts = 0
            connect()
            return
          }
          notifyAuthExpired(wsToken)
          return
        }
        if (event.code === 4403) return
        scheduleReconnect()
      }
    })
    .catch(() => {
      if (generation !== connectionGeneration) return
      connecting = false
      scheduleReconnect()
    })
}

function closeIfIdle(): void {
  if (handlers.size > 0) return
  connectionGeneration += 1
  if (reconnectTimer !== null) {
    window.clearTimeout(reconnectTimer)
    reconnectTimer = null
  }
  reconnectAttempts = 0
  if (socket) {
    socket.onopen = null
    socket.onmessage = null
    socket.onclose = null
    socket.onerror = null
    socket.close()
    socket = null
  }
  connecting = false
}

export function useTaskEventStream(
  onEvent: EventHandler,
  options: { onOpen?: OpenHandler } = {},
): void {
  handlers.add(onEvent)
  if (options.onOpen) openHandlers.add(options.onOpen)
  onMounted(connect)
  onBeforeUnmount(() => {
    handlers.delete(onEvent)
    if (options.onOpen) openHandlers.delete(options.onOpen)
    closeIfIdle()
  })
}
