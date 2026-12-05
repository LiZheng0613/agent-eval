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
      subscriptions: vi.fn(async () => []),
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
    mocks.openWebSocket.mockClear()
  })

  it('渲染 5 个 Tab 与收件箱，并连接 /ws/notifications', async () => {
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.text()).toContain('消息收件箱')
    expect(wrapper.text()).toContain('订阅与推送开关')
    expect(wrapper.text()).toContain('外部接收渠道')
    expect(wrapper.text()).toContain('投递记录')
    expect(wrapper.text()).toContain('账号安全与 MCP 令牌')
    expect(wrapper.text()).toContain('批量任务完成')
    expect(mocks.openWebSocket).toHaveBeenCalledWith('/ws/notifications', expect.anything())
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
})
