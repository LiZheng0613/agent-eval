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
    token: 'test-token' as string | null,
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
      total: 1,
      page: 1,
      page_size: 20,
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
              method: { type: 'string', title: '请求方法', enum: ['POST', 'PUT'], default: 'POST' },
              headers: { type: 'object', title: '自定义请求头' },
              signing_secret: { type: 'string', title: 'HMAC 签名密钥', 'x-secret': true },
              body_template: {
                title: '请求体模板',
                description: '留空发送标准 JSON 信封；填写时经 Jinja2 沙箱渲染',
                anyOf: [{ type: 'object' }, { type: 'string' }],
              },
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
  getToken: () => mocks.token,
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

/** 通道表单通过 BaseModal 渲染到 body，需在 document.body 上查询。 */
function modalElement(): HTMLElement | null {
  return document.body.querySelector('[role="dialog"]')
}

function modalButton(label: string): HTMLButtonElement | null {
  return (
    Array.from(document.body.querySelectorAll('button')).find(
      (button) => (button.textContent ?? '').trim() === label,
    ) ?? null
  )
}

function setNativeValue(el: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  el.value = value
  el.dispatchEvent(new Event('input'))
}

async function openChannelTab(wrapper: ReturnType<typeof mountView>): Promise<void> {
  const channelTab = wrapper.findAll('button').find((button) => button.text() === '外部接收渠道')
  await channelTab!.trigger('click')
  await flushPromises()
}

async function openCreateChannelModal(wrapper: ReturnType<typeof mountView>): Promise<void> {
  const create = wrapper.findAll('button').find((button) => button.text() === '新建通道')
  await create!.trigger('click')
  await flushPromises()
}

describe('ARCH-007 PersonalCenterView', () => {
  beforeEach(() => {
    mocks.openWebSocket.mockReset()
    mocks.openWebSocket.mockImplementation(async () => fakeSocket() as never)
    mocks.token = 'test-token'
    mocks.subscriptionRows = []
    vi.mocked(api.notifications.inbox).mockClear()
    vi.mocked(api.notifications.inbox).mockImplementation(async () => mocks.inbox)
    vi.mocked(api.notifications.saveMatrix).mockClear()
    vi.mocked(api.notifications.createChannel).mockClear()
    vi.mocked(api.notifications.markRead).mockClear()
    document.body.innerHTML = ''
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

  it('收件箱改为滚动加载：加载更多追加下一页且不重置已读列表', async () => {
    vi.mocked(api.notifications.inbox)
      .mockResolvedValueOnce({ ...mocks.inbox, total: 45 })
      .mockResolvedValueOnce({
        ...mocks.inbox,
        items: [{ ...mocks.inbox.items[0], id: 12, title: '第二页通知' }],
        total: 45,
      })
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.text()).toContain('共 45 条')

    const more = wrapper.findAll('button').find((button) => button.text() === '加载更多')
    expect(more).toBeTruthy()
    await more!.trigger('click')
    await flushPromises()
    expect(api.notifications.inbox).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 2, page_size: 20 }),
    )
    expect(wrapper.text()).toContain('第二页通知')
    expect(wrapper.text()).toContain('批量任务完成')
  })

  it('收件箱底部哨兵进入视口时自动加载下一页', async () => {
    let trigger: (() => void) | null = null
    class FakeObserver {
      root = null
      rootMargin = ''
      thresholds = []
      constructor(handler: IntersectionObserverCallback) {
        trigger = () => handler([{ isIntersecting: true } as IntersectionObserverEntry], this as never)
      }
      observe(): void {}
      unobserve(): void {}
      disconnect(): void {}
      takeRecords(): IntersectionObserverEntry[] {
        return []
      }
    }
    vi.stubGlobal('IntersectionObserver', FakeObserver)
    try {
      vi.mocked(api.notifications.inbox)
        .mockResolvedValueOnce({ ...mocks.inbox, total: 45 })
        .mockResolvedValueOnce({
          ...mocks.inbox,
          items: [{ ...mocks.inbox.items[0], id: 13, title: '滚动加载通知' }],
          total: 45,
        })
      const wrapper = mountView()
      await flushPromises()
      expect(trigger).toBeTruthy()
      trigger!()
      await flushPromises()
      expect(api.notifications.inbox).toHaveBeenLastCalledWith(
        expect.objectContaining({ page: 2, page_size: 20 }),
      )
      expect(wrapper.text()).toContain('滚动加载通知')
    } finally {
      vi.unstubAllGlobals()
    }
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

  it('外部通道表单在弹窗中按 config_schema 动态渲染并掩码 x-secret', async () => {
    const wrapper = mountView()
    await flushPromises()
    await openChannelTab(wrapper)
    expect(wrapper.text()).toContain('尚未配置外部通道')
    await openCreateChannelModal(wrapper)
    const dialog = modalElement()
    expect(dialog).toBeTruthy()
    expect(dialog!.textContent).toContain('目标地址')
    expect(dialog!.textContent).toContain('HMAC 签名密钥')
    expect(dialog!.textContent).toContain('请求体模板')
    expect(dialog!.innerHTML).toContain('留空保持原值，回显 ***')
  })

  it('请求体模板提供可订阅事件 tips 并支持一键插入', async () => {
    const wrapper = mountView()
    await flushPromises()
    await openChannelTab(wrapper)
    await openCreateChannelModal(wrapper)
    const dialog = modalElement()!
    // 模板提示区常驻可见，明确告诉用户能订阅哪些事件、可用哪些变量。
    expect(dialog.textContent).toContain('可订阅事件')
    expect(dialog.textContent).toContain('{{event.title}}')
    expect(dialog.textContent).toContain('task.completed')
    const bodyTextarea = Array.from(dialog.querySelectorAll('textarea')).find((el) =>
      el.placeholder.includes('msgtype'),
    ) as HTMLTextAreaElement
    expect(bodyTextarea).toBeTruthy()
    // 请求体模板字段内的 tips 入口可打开变量面板，包含可订阅事件分组并可一键插入。
    const field = bodyTextarea.closest('div.rounded-xl')!
    const tips = Array.from(field.querySelectorAll('button')).find((button) =>
      (button.textContent ?? '').includes('可用变量'),
    )
    expect(tips).toBeTruthy()
    tips!.click()
    await flushPromises()
    expect(document.body.textContent).toContain('可订阅事件 (1)')
    const eventItem = Array.from(document.body.querySelectorAll('button')).find((button) =>
      (button.textContent ?? '').includes('批量任务完成'),
    )
    expect(eventItem).toBeTruthy()
    eventItem!.click()
    await flushPromises()
    expect(bodyTextarea.value).toBe("'task.completed'")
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
    await openChannelTab(wrapper)
    await openCreateChannelModal(wrapper)
    const nameInput = modalElement()!.querySelector('input[placeholder="我的小助手"]') as HTMLInputElement
    setNativeValue(nameInput, '测试通道')
    const textarea = Array.from(modalElement()!.querySelectorAll('textarea')).find((el) =>
      el.placeholder.includes('Authorization'),
    ) as HTMLTextAreaElement
    expect(textarea).toBeTruthy()
    setNativeValue(textarea, '{bad json')
    await flushPromises()
    modalButton('保存通道')!.click()
    await flushPromises()
    expect(api.notifications.createChannel).not.toHaveBeenCalled()

    setNativeValue(textarea, '{"X-Api-Key":"secret"}')
    await flushPromises()
    modalButton('保存通道')!.click()
    await flushPromises()
    expect(api.notifications.createChannel).toHaveBeenCalledTimes(1)
    const payload = vi.mocked(api.notifications.createChannel).mock.calls[0][0] as Record<string, unknown>
    expect(payload.config).toMatchObject({ headers: { 'X-Api-Key': 'secret' } })
  })

  it('对象型请求体模板回显为格式化 JSON 而非 [object Object]', async () => {
    vi.mocked(api.notifications.channels).mockResolvedValueOnce([
      {
        id: 7,
        name: '企微机器人',
        channel_type: 'GENERIC_WEBHOOK',
        is_active: true,
        config: {
          url: 'https://example.com/hook',
          body_template: { msgtype: 'text', text: { content: '{{event.title}}' } },
        },
        quiet_hours: null,
        last_test_at: null,
        last_test_status: null,
        last_error: null,
        created_at: '2026-12-06T00:00:00',
        updated_at: '2026-12-06T00:00:00',
      },
    ])
    const wrapper = mountView()
    await flushPromises()
    await openChannelTab(wrapper)
    const card = Array.from(wrapper.findAll('button')).find((button) => button.text().includes('企微机器人'))
    expect(card).toBeTruthy()
    await card!.trigger('click')
    await flushPromises()
    const dialog = modalElement()!
    const bodyTextarea = Array.from(dialog.querySelectorAll('textarea')).find((el) =>
      el.value.includes('msgtype'),
    ) as HTMLTextAreaElement
    expect(bodyTextarea).toBeTruthy()
    expect(bodyTextarea.value).toBe(JSON.stringify({ msgtype: 'text', text: { content: '{{event.title}}' } }, null, 2))
    expect(dialog.innerHTML).not.toContain('[object Object]')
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

  it('登出后本地无令牌：不再申请票据、不安排重连（杜绝 30s 一次的 401 循环）', async () => {
    mocks.token = null
    disconnect()
    await connect()
    await flushPromises()
    expect(mocks.openWebSocket).not.toHaveBeenCalled()

    mocks.token = 'test-token'
    const sockets: FakeSocket[] = []
    mocks.openWebSocket.mockImplementation(async () => {
      const socket = fakeSocket()
      sockets.push(socket)
      return socket as never
    })
    await connect()
    expect(sockets).toHaveLength(1)
    // 连接关闭时令牌已被清除：不得退避重连
    mocks.token = null
    sockets[0].listeners.close?.({ code: 1006 })
    await flushPromises()
    expect(mocks.openWebSocket).toHaveBeenCalledTimes(1)
    mocks.token = 'test-token'
    disconnect()
  })
})
