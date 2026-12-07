import { describe, expect, it, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const mocks = vi.hoisted(() => {
  const openWebSocket = vi.fn(async () => ({
    readyState: 0,
    addEventListener: vi.fn(),
    send: vi.fn(),
    close: vi.fn(),
  }))
  return {
    openWebSocket,
    inbox: {
      items: [
        {
          id: 11,
          event_id: 1,
          delivery_kind: 'INBOX',
          status: 'SENT',
          channel_id: null,
          title: '批量任务完成',
          message: '任务 T-1 完成，通过率 99%',
          level: 'success',
          category: 'TASK',
          event_type: 'task.completed',
          project_id: 1,
          project_code: 'ask-bill-dev',
          domain_id: 1,
          resource_type: 'batch_task',
          resource_id: '1',
          actor_username: 'alice',
          agent_hint: { project_id: 1 },
          payload: { pass_rate: 99 },
          read_at: null,
          sent_at: '2026-12-06T00:00:00',
          http_status: null,
          error_message: null,
          attempts: 0,
          created_at: '2026-12-06T00:00:00',
        },
      ],
      unread_count: 1,
      since_id: null,
    },
    catalog: {
      groups: [
        {
          category: 'TASK',
          label: '批量任务',
          events: [
            {
              event_type: 'task.completed',
              category: 'TASK',
              category_label: '批量任务',
              display_name: '批量任务完成',
              description: '任务完成',
              required_permission: 'task:read',
              scope: 'PROJECT',
              default_level: 'success',
              suggested_tools: ['get_task_progress'],
              suggested_prompt: 'triage_notification_alert',
            },
          ],
        },
      ],
      channels: [
        {
          channel_type: 'GENERIC_WEBHOOK',
          display_name: '通用 Webhook',
          config_schema: {
            type: 'object',
            required: ['url'],
            properties: {
              url: { type: 'string', title: '目标地址' },
              headers: { type: 'object', title: '自定义请求头' },
              signing_secret: { type: 'string', title: 'HMAC 签名密钥', 'x-secret': true },
            },
          },
        },
      ],
      conditions: [],
      defaults: {
        inbox_enabled: true,
        websocket_enabled: true,
        external_push_enabled: false,
        quiet_hours: null,
      },
    },
    prefs: {
      inbox_enabled: true,
      websocket_enabled: true,
      external_push_enabled: false,
      quiet_hours: null,
    },
    subscriptionRows: [] as Array<Record<string, unknown>>,
    tokens: [
      {
        id: 1,
        name: 'ci-agent',
        scope_type: 'PROJECT',
        project_id: 1,
        allowed_project_ids: null,
        token_prefix: 'ae_pat_abc',
        scopes: ['case:read'],
        expires_at: null,
        last_used_at: null,
        revoked_at: null,
        created_at: '2026-12-06T00:00:00',
      },
    ],
  }
})

vi.mock('../../src/api', () => ({
  api: {
    notifications: {
      inbox: vi.fn(async () => mocks.inbox),
      markRead: vi.fn(async () => ({ ok: true, unread_count: 0 })),
      markAllRead: vi.fn(async () => ({ ok: true, unread_count: 0 })),
      catalog: vi.fn(async () => mocks.catalog),
      preferences: vi.fn(async () => mocks.prefs),
      updatePreferences: vi.fn(async () => mocks.prefs),
      subscriptions: vi.fn(async () => mocks.subscriptionRows),
      saveMatrix: vi.fn(async () => []),
      channels: vi.fn(async () => []),
      createChannel: vi.fn(async () => ({})),
      updateChannel: vi.fn(async () => ({})),
      deleteChannel: vi.fn(async () => ({ ok: true })),
      testChannel: vi.fn(async () => ({ ok: true })),
      deliveries: vi.fn(async () => ({ items: [], total: 0, page: 1, page_size: 20 })),
    },
    changePassword: vi.fn(async () => ({})),
  },
}))

vi.mock('../../src/api/onboarding', () => ({
  onboardingApi: {
    tokens: {
      list: vi.fn(async () => mocks.tokens),
      create: vi.fn(async () => mocks.tokens[0]),
      revoke: vi.fn(async () => ({ revoked: true })),
    },
  },
}))

vi.mock('../../src/api/client', () => ({
  ApiError: class ApiError extends Error {},
  getToken: () => 'test-token',
  setToken: vi.fn(),
  openWebSocket: mocks.openWebSocket,
  notifyAuthExpired: vi.fn(),
  notifyTokenRotated: vi.fn(),
}))

import PersonalCenterView from '../../src/views/PersonalCenterView.vue'
import { useWorkspaceStore } from '../../src/stores/workspace'
import { api } from '../../src/api'
import {
  connect,
  disconnect,
  isManualClose,
  reconnectWithFreshToken,
  sendAck,
} from '../../src/composables/useNotificationStream'

interface FakeSocket {
  readyState: number
  addEventListener: ReturnType<typeof vi.fn>
  send: ReturnType<typeof vi.fn>
  close: ReturnType<typeof vi.fn>
  listeners: Record<string, (event: { code?: number }) => void>
}

function fakeSocket(): FakeSocket {
  const listeners: Record<string, (event: { code?: number }) => void> = {}
  return {
    readyState: 0,
    addEventListener: vi.fn((type: string, handler: (event: { code?: number }) => void) => {
      listeners[type] = handler
    }),
    send: vi.fn(),
    close: vi.fn(),
    listeners,
  }
}

function mountView() {
  const pinia = createPinia()
  setActivePinia(pinia)
  const workspace = useWorkspaceStore()
  workspace.loaded = true
  return mount(PersonalCenterView, {
    global: {
      plugins: [pinia],
      stubs: {
        RouterLink: { template: '<a><slot /></a>' },
        MyMcpTokensModal: true,
      },
    },
  })
}

describe('ARCH-007 PersonalCenterView', () => {
  beforeEach(() => {
    mocks.openWebSocket.mockReset()
    mocks.openWebSocket.mockImplementation(async () => fakeSocket() as never)
    mocks.subscriptionRows = []
    vi.mocked(api.notifications.saveMatrix).mockClear()
    vi.mocked(api.notifications.createChannel).mockClear()
    vi.mocked(api.notifications.markRead).mockClear()
  })

  it('渲染 6 个 Tab 与收件箱，并连接 /ws/notifications', async () => {
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.text()).toContain('消息收件箱')
    expect(wrapper.text()).toContain('订阅与推送开关')
    expect(wrapper.text()).toContain('外部接收渠道')
    expect(wrapper.text()).toContain('投递记录')
    expect(wrapper.text()).toContain('账号安全')
    expect(wrapper.text()).toContain('MCP 令牌')
    expect(wrapper.text()).toContain('批量任务完成')
    expect(mocks.openWebSocket).toHaveBeenCalledWith('/ws/notifications', expect.anything())
  })

  it('账号安全与 MCP 令牌拆分为独立页签，MCP 页签展示令牌列表并可发起创建', async () => {
    const wrapper = mountView()
    await flushPromises()
    const securityTab = wrapper.findAll('button').find((button) => button.text() === '账号安全')
    expect(securityTab).toBeTruthy()
    await securityTab!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('修改密码')
    expect(wrapper.text()).toContain('账号信息')
    expect(wrapper.text()).not.toContain('创建 MCP')

    const tokensTab = wrapper.findAll('button').find((button) => button.text() === 'MCP 令牌')
    expect(tokensTab).toBeTruthy()
    await tokensTab!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('我的 MCP 令牌')
    expect(wrapper.text()).toContain('创建 MCP')
    // 列表直接展示已签发令牌，而不是再开一个「管理」弹窗
    expect(wrapper.text()).toContain('ci-agent')
    expect(wrapper.text()).toContain('ae_pat_abc')
    expect(wrapper.text()).not.toContain('修改密码')
  })

  it('点击收件箱「查看资源」即标记已读：通知是信息而非任务', async () => {
    const wrapper = mountView()
    await flushPromises()
    vi.mocked(api.notifications.markRead).mockClear()
    const viewButton = wrapper.findAll('button').find((button) => button.text().includes('查看资源'))
    expect(viewButton).toBeTruthy()
    await viewButton!.trigger('click')
    await flushPromises()
    // 即使对应任务仍待处理，点开通知也必须消红点。
    expect(api.notifications.markRead).toHaveBeenCalledWith(11)
  })

  it('订阅矩阵按分类分组并支持全选 / 反选', async () => {
    const wrapper = mountView()
    await flushPromises()
    const matrixTab = wrapper.findAll('button').find((button) => button.text() === '订阅与推送开关')
    expect(matrixTab).toBeTruthy()
    await matrixTab!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('消息类型 × 投递目标勾选矩阵')
    expect(wrapper.text()).toContain('全选站内')
    const reverse = wrapper.findAll('button').find((button) => button.text() === '反选站内')
    expect(reverse).toBeTruthy()
    const before = wrapper.findAll('input[type="checkbox"]').map((input) => (input.element as HTMLInputElement).checked)
    await reverse!.trigger('click')
    const after = wrapper.findAll('input[type="checkbox"]').map((input) => (input.element as HTMLInputElement).checked)
    expect(before.some(Boolean)).toBe(true)
    expect(after.length).toBeGreaterThan(0)
  })

  it('外部通道表单按 config_schema 动态渲染并掩码 x-secret', async () => {
    const wrapper = mountView()
    await flushPromises()
    const channelTab = wrapper.findAll('button').find((button) => button.text() === '外部接收渠道')
    expect(channelTab).toBeTruthy()
    await channelTab!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('目标地址')
    expect(wrapper.text()).toContain('HMAC 签名密钥')
    expect(wrapper.html()).toContain('留空保持原值，回显 ***')
  })

  it('保存矩阵完整提交显式退订行并保留未编辑条件键', async () => {
    mocks.subscriptionRows = [
      {
        id: 1,
        target_kind: 'INBOX',
        event_type: 'task.completed',
        enabled: false,
        scope_type: 'PROJECT',
        domain_id: null,
        project_id: 3,
        condition_config: { pass_rate_below: 90, min_fail_count: 2 },
      },
    ]
    const wrapper = mountView()
    await flushPromises()
    const matrixTab = wrapper.findAll('button').find((button) => button.text() === '订阅与推送开关')
    await matrixTab!.trigger('click')
    await flushPromises()
    // PROJECT 作用域必须展示具体团队选择器。
    expect(wrapper.html()).toContain('请选择团队')
    const save = wrapper.findAll('button').find((button) => button.text() === '保存矩阵')
    await save!.trigger('click')
    await flushPromises()

    const rows = vi.mocked(api.notifications.saveMatrix).mock.calls[0][0] as Array<Record<string, unknown>>
    const inbox = rows.find(
      (row) => row.target_kind === 'INBOX' && row.event_type === 'task.completed',
    )
    expect(inbox).toBeTruthy()
    expect(inbox!.enabled).toBe(false)
    expect(inbox!.project_id).toBe(3)
    expect(inbox!.condition_config).toEqual({ pass_rate_below: 90, min_fail_count: 2 })
    const websocket = rows.find(
      (row) => row.target_kind === 'WEBSOCKET' && row.event_type === 'task.completed',
    )
    expect(websocket!.enabled).toBe(true)
  })

  it('对象型 headers 配置先解析 JSON 对象再提交', async () => {
    const wrapper = mountView()
    await flushPromises()
    const channelTab = wrapper.findAll('button').find((button) => button.text() === '外部接收渠道')
    await channelTab!.trigger('click')
    await flushPromises()
    await wrapper.find('input[placeholder="我的小助手"]').setValue('测试通道')
    const textarea = wrapper.find('textarea')
    expect(textarea.exists()).toBe(true)
    await textarea.setValue('{bad json')
    const save = wrapper.findAll('button').find((button) => button.text() === '保存通道')
    await save!.trigger('click')
    await flushPromises()
    expect(api.notifications.createChannel).not.toHaveBeenCalled()

    await textarea.setValue('{"X-Api-Key":"secret"}')
    await save!.trigger('click')
    await flushPromises()
    expect(api.notifications.createChannel).toHaveBeenCalledTimes(1)
    const payload = vi.mocked(api.notifications.createChannel).mock.calls[0][0] as Record<string, unknown>
    expect(payload.config).toMatchObject({ headers: { 'X-Api-Key': 'secret' } })
  })

  it('connect 显式复位 manualClose，登出后重登仍可自动重连', async () => {
    disconnect()
    expect(isManualClose()).toBe(true)
    await connect()
    expect(isManualClose()).toBe(false)
  })

  it('N-02 目录加载失败时禁用保存矩阵，绝不提交空 rows 清空订阅', async () => {
    vi.mocked(api.notifications.catalog).mockRejectedValueOnce(new Error('catalog down'))
    const wrapper = mountView()
    await flushPromises()
    const matrixTab = wrapper.findAll('button').find((button) => button.text() === '订阅与推送开关')
    await matrixTab!.trigger('click')
    await flushPromises()
    const save = wrapper.findAll('button').find((button) => button.text() === '保存矩阵')
    expect(save).toBeTruthy()
    expect(save!.attributes('disabled')).toBeDefined()
    await save!.trigger('click')
    await flushPromises()
    expect(api.notifications.saveMatrix).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('N-02 目录为空（groups.length === 0）时同样禁止保存', async () => {
    vi.mocked(api.notifications.catalog).mockResolvedValueOnce({
      ...mocks.catalog,
      groups: [],
    })
    const wrapper = mountView()
    await flushPromises()
    const matrixTab = wrapper.findAll('button').find((button) => button.text() === '订阅与推送开关')
    await matrixTab!.trigger('click')
    await flushPromises()
    const save = wrapper.findAll('button').find((button) => button.text() === '保存矩阵')
    expect(save!.attributes('disabled')).toBeDefined()
    await save!.trigger('click')
    await flushPromises()
    expect(api.notifications.saveMatrix).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('N-04 旧 socket 延迟 close 不会覆盖刚建立的新 socket', async () => {
    const sockets: FakeSocket[] = []
    mocks.openWebSocket.mockImplementation(async () => {
      const socket = fakeSocket()
      sockets.push(socket)
      return socket as never
    })
    disconnect()
    await connect()
    expect(sockets).toHaveLength(1)
    sockets[0].readyState = 1
    expect(sendAck(1)).toBe(true)

    reconnectWithFreshToken()
    await flushPromises()
    expect(sockets).toHaveLength(2)
    sockets[1].readyState = 1

    // 旧 socket 的 close 异步迟到：不得清空新 socket 引用。
    sockets[0].listeners.close?.({ code: 1006 })
    expect(sendAck(2)).toBe(true)
    expect(sockets[1].send).toHaveBeenCalledWith(
      JSON.stringify({ type: 'ack', delivery_id: 2 }),
    )
    disconnect()
  })
})
