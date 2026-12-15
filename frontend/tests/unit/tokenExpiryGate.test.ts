/**
 * 令牌过期前端本地拦截：不发注定 401 的请求，直接清理令牌并派发登录失效事件，
 * 避免界面 / 控制台出现 401；公开接口与无法本地判断的令牌仍交给服务端判定。
 */
import assert from 'node:assert/strict'
import { afterEach, test } from 'node:test'

const storage = new Map<string, string>()
const events: string[] = []
const g = globalThis as any
g.localStorage = {
  getItem: (key: string) => storage.get(key) ?? null,
  setItem: (key: string, value: string) => void storage.set(key, value),
  removeItem: (key: string) => void storage.delete(key),
}
g.window = {
  location: { protocol: 'http:', host: '127.0.0.1:5173', href: 'http://127.0.0.1:5173/' },
  setTimeout: (fn: () => void) => setTimeout(fn, 0),
  dispatchEvent: (event: { type: string }) => {
    events.push(event.type)
    return true
  },
}

class FakeWebSocket {
  static created = 0
  constructor(_url: string) {
    FakeWebSocket.created += 1
  }
  close(): void {}
}
g.WebSocket = FakeWebSocket

const client = await import('../../src/api/client.ts')
const TOKEN_KEY = 'agent_eval_token'

function fakeJwt(expSeconds: number): string {
  const encode = (value: object) => Buffer.from(JSON.stringify(value)).toString('base64url')
  return `${encode({ alg: 'HS256' })}.${encode({ sub: '7', iat: expSeconds - 7200, exp: expSeconds })}.sig`
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

const nowSeconds = () => Math.floor(Date.now() / 1000)
const originalFetch = g.fetch

afterEach(() => {
  client.setToken(null)
  events.length = 0
  FakeWebSocket.created = 0
  g.fetch = originalFetch
})

test('本地令牌已过期：不发送请求，清理令牌并派发一次 auth:expired', async () => {
  client.setToken(fakeJwt(nowSeconds() - 60))
  let calls = 0
  g.fetch = async () => {
    calls += 1
    return jsonResponse(200, {})
  }

  await assert.rejects(
    client.request('GET', '/auth/me'),
    (error: unknown) => error instanceof client.ApiError && error.status === 401 && error.code === 'AUTH_EXPIRED',
  )
  assert.equal(calls, 0, '过期令牌不得发出网络请求')
  assert.equal(client.getToken(), null)
  assert.deepEqual(events, ['auth:expired'])
})

test('令牌未过期 / 无法本地判断：照常携带令牌请求', async () => {
  const fresh = fakeJwt(nowSeconds() + 3600)
  client.setToken(fresh)
  const seen: Array<string | null> = []
  g.fetch = async (_input: string | URL, init?: RequestInit) => {
    seen.push((init?.headers as Record<string, string> | undefined)?.Authorization ?? null)
    return jsonResponse(200, { ok: true })
  }
  await client.request('GET', '/auth/me')
  assert.deepEqual(seen, [`Bearer ${fresh}`])

  // 非 JWT 格式（无法解析 exp）交由服务端判定，而不是本地误杀
  seen.length = 0
  client.setToken('opaque-token')
  await client.request('GET', '/auth/me')
  assert.deepEqual(seen, ['Bearer opaque-token'])
})

test('公开接口不受过期拦截：登录页仍可请求登录 / 注册配置', async () => {
  client.setToken(fakeJwt(nowSeconds() - 60))
  const urls: string[] = []
  g.fetch = async (input: string | URL) => {
    urls.push(String(input))
    return jsonResponse(200, {})
  }
  await client.request('POST', '/auth/login', { body: { username: 'a', password: 'b' } })
  await client.request('GET', '/auth/registration-config')
  assert.deepEqual(urls, ['/api/v1/auth/login', '/api/v1/auth/registration-config'])
  assert.equal(client.getToken() !== null, true, '公开接口不得触发登录失效清理')
  assert.deepEqual(events, [])
})

test('未登录：ws-ticket 不再发出网络请求，openWebSocket 直接以 401 拒绝', async () => {
  client.setToken(null)
  let calls = 0
  g.fetch = async () => {
    calls += 1
    return jsonResponse(200, {})
  }
  await assert.rejects(
    client.openWebSocket('/ws/notifications'),
    (error: unknown) => error instanceof client.ApiError && error.status === 401,
  )
  assert.equal(calls, 0)
  assert.equal(FakeWebSocket.created, 0)
})

test('导出下载同样在本地拦截过期令牌', async () => {
  client.setToken(fakeJwt(nowSeconds() - 60))
  let calls = 0
  g.fetch = async () => {
    calls += 1
    return jsonResponse(200, {})
  }
  await assert.rejects(
    client.downloadFile('/cases/export', 'cases.xlsx'),
    (error: unknown) => error instanceof client.ApiError && error.code === 'AUTH_EXPIRED',
  )
  assert.equal(calls, 0)
})
