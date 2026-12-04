import assert from 'node:assert/strict'
import { afterEach, test } from 'node:test'

// 极简浏览器全局桩：client.ts 只依赖 window / localStorage / fetch / location
const storage = new Map<string, string>()
const g = globalThis as any
g.localStorage = {
  getItem: (key: string) => storage.get(key) ?? null,
  setItem: (key: string, value: string) => void storage.set(key, value),
  removeItem: (key: string) => void storage.delete(key),
}
const dispatched: string[] = []
g.window = {
  location: { protocol: 'http:', host: '127.0.0.1:5173', href: 'http://127.0.0.1:5173/' },
  setTimeout: (fn: () => void) => setTimeout(fn, 0),
  dispatchEvent: (event: { type: string }) => {
    dispatched.push(event.type)
    return true
  },
}

const client = await import('../../src/api/client.ts')
const downloadFile = client.downloadFile
const getToken = client.getToken
const setToken = client.setToken

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

const originalFetch = g.fetch

async function unauthorized(): Promise<Response> {
  return jsonResponse(401, { code: 'UNAUTHORIZED', message: 'expired' })
}

afterEach(() => {
  storage.clear()
  dispatched.length = 0
  g.fetch = originalFetch
})

test('downloadFile 401 且令牌未轮换：判定登录失效', async () => {
  setToken('old-token')
  g.fetch = unauthorized
  await assert.rejects(() => downloadFile('/tasks/1/export', 'x.xlsx'))
  assert.equal(getToken(), null)
  assert.deepEqual(dispatched, ['auth:expired'])
})

test('downloadFile 401 但令牌已轮换：不清空新 token、不误登出（P2-17）', async () => {
  setToken('old-token')
  g.fetch = async () => {
    // 请求在途期间用户修改密码，令牌已轮换
    setToken('new-token')
    return jsonResponse(401, { code: 'UNAUTHORIZED', message: 'expired' })
  }
  await assert.rejects(() => downloadFile('/tasks/1/export', 'x.xlsx'))
  assert.equal(getToken(), 'new-token')
  assert.deepEqual(dispatched, [])
})

test('downloadFile 发起请求时携带当时的 Bearer 令牌', async () => {
  setToken('snap-token')
  let seenAuth = ''
  g.fetch = async (_url: unknown, init?: RequestInit) => {
    seenAuth = String((init?.headers as Record<string, string>).Authorization)
    return new Response('data', {
      status: 200,
      headers: { 'content-disposition': 'attachment; filename="report.xlsx"' },
    })
  }
  const clicked: string[] = []
  g.URL.createObjectURL = () => 'blob:mock'
  g.URL.revokeObjectURL = () => void 0
  g.document = {
    createElement: () => ({
      set href(value: string) {
        clicked.push(value)
      },
      style: {},
      click() {
        clicked.push('click')
      },
      remove() {
        clicked.push('remove')
      },
    }),
    body: { appendChild() {}, removeChild() {} },
  }
  try {
    await downloadFile('/tasks/1/export', 'report.xlsx')
  } finally {
    delete g.document
  }
  assert.equal(seenAuth, 'Bearer snap-token')
  assert.deepEqual(clicked, ['blob:mock', 'click', 'remove'])
  assert.deepEqual(dispatched, [])
})
