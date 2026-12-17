import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'

const mocks = vi.hoisted(() => ({
  openWebSocket: vi.fn(),
}))

vi.mock('../../src/api/client', () => ({
  getToken: () => 'test-token',
  openWebSocket: mocks.openWebSocket,
  notifyAuthExpired: vi.fn(),
  ApiError: class ApiError extends Error {
    status = 0
    code = ''
  },
}))

import {
  connect,
  disconnect,
  lastDelivery,
  resetLastDelivery,
} from '../../src/composables/useNotificationStream'

interface FakeSocket {
  readyState: number
  addEventListener: ReturnType<typeof vi.fn>
  close: ReturnType<typeof vi.fn>
  listeners: Record<string, (event: { data?: string; code?: number }) => void>
}

function fakeSocket(): FakeSocket {
  const listeners: Record<string, (event: { data?: string; code?: number }) => void> = {}
  return {
    readyState: 0,
    addEventListener: vi.fn(
      (type: string, handler: (event: { data?: string; code?: number }) => void) => {
        listeners[type] = handler
      },
    ),
    close: vi.fn(),
    listeners,
  }
}

describe('useNotificationStream R2-A44 / R2-D13', () => {
  beforeEach(() => {
    resetLastDelivery()
    mocks.openWebSocket.mockReset()
    mocks.openWebSocket.mockResolvedValue(fakeSocket())
  })

  afterEach(() => {
    disconnect()
  })

  it('统一使用 inbox_delivery_id 作为补推游标，并在 replay_truncated 时派发 REST 补齐事件', async () => {
    const socket = fakeSocket()
    mocks.openWebSocket.mockResolvedValueOnce(socket)
    const events: Array<Event> = []
    const listener = (event: Event) => events.push(event)
    window.addEventListener('notifications:replay-truncated', listener)
    try {
      await connect()
      socket.listeners.message?.({
        data: JSON.stringify({
          type: 'notification.created',
          data: { delivery_id: 9, inbox_delivery_id: 55 },
        }),
      })
      expect(lastDelivery()).toBe(55)
      socket.listeners.message?.({
        data: JSON.stringify({
          type: 'notification.replay_truncated',
          data: { replay_truncated: true, missed_count: 3 },
        }),
      })
      expect(events).toHaveLength(1)
      expect((events[0] as CustomEvent).detail).toEqual({ missed_count: 3 })
    } finally {
      window.removeEventListener('notifications:replay-truncated', listener)
    }
  })
})
