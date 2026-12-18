/**
 * ARCH-007：个人通知全局单连接 WebSocket。
 *
 * - 所有登录用户共享一条 `/ws/notifications` 长连接（浏览器 ws-ticket 鉴权）；
 * - 指数退避重连；`auth:token-rotated` / `workspace:changed` 自动换票重连；
 * - 收到 `notification.created` 实时更新铃铛未读与个人中心列表；
 * - 上行 `{"type":"ack","delivery_id":...}` 标记已读并跨端同步。
 */
import { onBeforeUnmount, onMounted } from 'vue'
import { getToken, notifyAuthExpired, openWebSocket } from '../api/client'

export interface NotificationStreamFrame {
  type: string
  data?: Record<string, unknown>
}

type Handler = (frame: NotificationStreamFrame) => void

const handlers = new Set<Handler>()
const unreadHandlers = new Set<(count: number) => void>()
const openHandlers = new Set<() => void>()

let socket: WebSocket | null = null
let connecting = false
let reconnectTimer: ReturnType<typeof setTimeout> | null = null
let backoffMs = 1000
let lastDeliveryId: number | null = null
let manualClose = false
// N-04：每条连接独立的递增代号，旧 socket 延迟到达的 close / error 回调
// 只能作用于自己，绝不能清空或覆盖刚建立的新 socket。
let connectionGeneration = 0
// SR-26：同一连接周期内 ready(replay_truncated=true) 与紧随其后的 replay_truncated
// 帧只触发一次 REST 刷新，避免重复拉取。
let replayTruncatedNotifiedGeneration = -1
// 组件引用计数：区分「最后一个子组件卸载」与「用户主动登出」。
let consumerCount = 0
const MAX_BACKOFF_MS = 30000

function currentUnread(frame: NotificationStreamFrame): number | null {
  const data = frame.data ?? {}
  const value = data.unread_count
  return typeof value === 'number' ? value : null
}

function isReplayTruncatedFrame(frame: NotificationStreamFrame): boolean {
  if (frame.type === 'notification.replay_truncated' || frame.type === 'replay_truncated') {
    return true
  }
  return frame.data?.replay_truncated === true
}

function dispatch(frame: NotificationStreamFrame): void {
  if (frame.type === 'notification.created') {
    const data = frame.data ?? {}
    // R2-A44 / R2-D13：游标语义统一为 INBOX 投递行 id，优先 inbox_delivery_id。
    const inboxId =
      typeof data.inbox_delivery_id === 'number'
        ? data.inbox_delivery_id
        : typeof data.delivery_id === 'number'
          ? data.delivery_id
          : null
    if (inboxId !== null && (lastDeliveryId === null || inboxId > lastDeliveryId)) {
      lastDeliveryId = inboxId
    }
  }
  let duplicateReplayTruncated = false
  if (isReplayTruncatedFrame(frame)) {
    if (replayTruncatedNotifiedGeneration === connectionGeneration) {
      duplicateReplayTruncated = true
    } else {
      replayTruncatedNotifiedGeneration = connectionGeneration
      // 补推窗口被截断：通知消费方通过 REST 收件箱补齐缺失事件与未读数。
      window.dispatchEvent(
        new CustomEvent('notifications:replay-truncated', {
          detail: { missed_count: Number(frame.data?.missed_count ?? 0) },
        }),
      )
    }
  }
  const unread = currentUnread(frame)
  if (unread !== null) {
    for (const handler of unreadHandlers) handler(unread)
  }
  if (duplicateReplayTruncated) return
  for (const handler of handlers) handler(frame)
}

function clearReconnect(): void {
  if (reconnectTimer !== null) {
    clearTimeout(reconnectTimer)
    reconnectTimer = null
  }
}

function scheduleReconnect(): void {
  // 未登录（令牌已过期被清理 / 已登出）时不再重连：否则会按 30s 上限无限申请票据并持续产生 401
  if (manualClose || !getToken() || handlers.size === 0 || reconnectTimer !== null) return
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null
    void connect()
  }, backoffMs)
  backoffMs = Math.min(backoffMs * 2, MAX_BACKOFF_MS)
}

export async function connect(): Promise<void> {
  // P2-08：任何一次显式 connect 都必须清除上一轮卸载 / 登出留下的 manualClose，
  // 否则重连建立后 close 事件会被永久拦截。
  manualClose = false
  if (!getToken()) return
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
    return
  }
  if (connecting) return
  connecting = true
  clearReconnect()
  const generation = ++connectionGeneration
  try {
    const ws = await openWebSocket('/ws/notifications', {
      since_id: lastDeliveryId ?? '',
    })
    if (generation !== connectionGeneration) {
      // 连接建立期间又发生 disconnect / 换票重连：丢弃这条迟到的 socket。
      try {
        ws.close()
      } catch {
        // 忽略关闭异常
      }
      return
    }
    socket = ws
    ws.addEventListener('open', () => {
      if (socket !== ws) return
      backoffMs = 1000
      for (const handler of openHandlers) handler()
    })
    ws.addEventListener('message', (event) => {
      if (socket !== ws) return
      try {
        const frame = JSON.parse(String(event.data)) as NotificationStreamFrame
        dispatch(frame)
      } catch {
        // 忽略非 JSON 心跳
      }
    })
    ws.addEventListener('close', (event) => {
      // N-04：旧 socket 的延迟 close 绝不能清空新 socket 引用。
      if (socket !== ws) return
      socket = null
      connecting = false
      if (event.code === 4401) {
        notifyAuthExpired()
        return
      }
      if (event.code === 4403) return
      scheduleReconnect()
    })
    ws.addEventListener('error', () => {
      // close 事件会统一处理重连；旧 socket 的错误同样直接忽略。
      if (socket !== ws) return
    })
  } catch {
    if (generation === connectionGeneration) scheduleReconnect()
  } finally {
    if (generation === connectionGeneration) connecting = false
  }
}

export function disconnect(): void {
  manualClose = true
  connectionGeneration += 1
  connecting = false
  backoffMs = 1000
  clearReconnect()
  if (socket) {
    socket.close()
    socket = null
  }
}

export function reconnectWithFreshToken(): void {
  manualClose = false
  connectionGeneration += 1
  connecting = false
  if (socket) {
    socket.close()
    socket = null
  }
  backoffMs = 1000
  void connect()
}

export function sendAck(deliveryId: number): boolean {
  if (!socket || socket.readyState !== WebSocket.OPEN) return false
  socket.send(JSON.stringify({ type: 'ack', delivery_id: deliveryId }))
  return true
}

export function sendPing(): boolean {
  if (!socket || socket.readyState !== WebSocket.OPEN) return false
  socket.send(JSON.stringify({ type: 'ping' }))
  return true
}

export function lastDelivery(): number | null {
  return lastDeliveryId
}

/** 登出时立即关闭通知连接，避免卸载前异步帧回写旧用户的 lastDeliveryId。 */
export function disconnectNotificationStream(): void {
  disconnect()
}

/** 测试与重连场景下重置游标。 */
export function resetLastDelivery(): void {
  lastDeliveryId = null
  replayTruncatedNotifiedGeneration = -1
  backoffMs = 1000
}

export function isManualClose(): boolean {
  return manualClose
}

export function useNotificationStream(
  onEvent: Handler,
  options: { onUnread?: (count: number) => void; onOpen?: () => void } = {},
): void {
  handlers.add(onEvent)
  consumerCount += 1
  if (options.onUnread) unreadHandlers.add(options.onUnread)
  if (options.onOpen) openHandlers.add(options.onOpen)

  const onRotate = () => reconnectWithFreshToken()
  const onWorkspace = () => reconnectWithFreshToken()

  onMounted(() => {
    window.addEventListener('auth:token-rotated', onRotate)
    window.addEventListener('workspace:changed', onWorkspace)
    void connect()
  })

  onBeforeUnmount(() => {
    window.removeEventListener('auth:token-rotated', onRotate)
    window.removeEventListener('workspace:changed', onWorkspace)
    handlers.delete(onEvent)
    consumerCount = Math.max(0, consumerCount - 1)
    if (options.onUnread) unreadHandlers.delete(options.onUnread)
    if (options.onOpen) openHandlers.delete(options.onOpen)
    if (consumerCount === 0 && handlers.size === 0) disconnect()
  })
}
