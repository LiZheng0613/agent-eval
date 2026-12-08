import assert from 'node:assert/strict'
import { afterEach, test } from 'node:test'

const storage = new Map<string, string>()
const g = globalThis as any
g.localStorage = {
  getItem: (key: string) => storage.get(key) ?? null,
  setItem: (key: string, value: string) => void storage.set(key, value),
  removeItem: (key: string) => void storage.delete(key),
}
g.window = {
  location: { protocol: 'http:', host: '127.0.0.1:5173', href: 'http://127.0.0.1:5173/' },
  setTimeout: (fn: () => void) => setTimeout(fn, 0),
  dispatchEvent: () => true,
}

class FakeWebSocket {
  static last: FakeWebSocket | null = null
  url: string
  constructor(url: string) {
    this.url = url
    FakeWebSocket.last = this
  }
  close(): void {}
}
g.WebSocket = FakeWebSocket

const client = await import('../../src/api/client.ts')
client.setToken('jwt-secret-token')

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

const originalFetch = g.fetch

afterEach(() => {
  FakeWebSocket.last = null
  g.fetch = originalFetch
})

test('ws-ticket 返回 500/429 时不得把明文 JWT 拼进 WS URL', async () => {
  for (const status of [500, 429]) {
    g.fetch = async () => jsonResponse(status, { code: 'X', message: 'boom' })
    await assert.rejects(client.openWebSocket('/ws/tasks'))
    assert.equal(FakeWebSocket.last, null, `status=${status} 不应建立 socket`)
  }
})

test('ws-ticket 明确 404（旧后端）才允许回退 query token', async () => {
  g.fetch = async () => jsonResponse(404, { code: 'NOT_FOUND', message: 'no ticket' })
  await client.openWebSocket('/ws/tasks')
  assert.ok(FakeWebSocket.last)
  assert.ok(FakeWebSocket.last?.url.includes('token=jwt-secret-token'))
})