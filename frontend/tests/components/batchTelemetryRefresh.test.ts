import { beforeAll, describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

import BatchMonitor from '../../src/views/components/BatchMonitor.vue'
import { useWorkspaceStore } from '../../src/stores/workspace'
import type { BatchTask } from '../../src/types'

beforeAll(() => {
  // jsdom 不实现 matchMedia；BatchMonitor 用它判断「减少动效」偏好。
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => undefined,
      removeListener: () => undefined,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
      dispatchEvent: () => false,
    }),
  })
})

function makeTask(overrides: Partial<BatchTask> = {}): BatchTask {
  return {
    id: 1,
    code: 'BATCH-R1',
    name: '批量重拉调用链',
    description: null,
    status: 'COMPLETED',
    task_role: 'RUN',
    available_actions: [],
    control_state: 'FINISHED',
    environment_id: 1,
    case_ids: [1, 2],
    total_cases: 2,
    finished_cases: 2,
    pass_count: 2,
    fail_count: 0,
    error_count: 0,
    max_turns_count: 0,
    concurrency: 2,
    qps_limit: 10,
    retry_on_env_error: false,
    max_env_retries: 0,
    retry_backoff_seconds: 1,
    retry_on_error: false,
    max_error_retries: 0,
    enable_self_check: false,
    schedule_type: 'IMMEDIATE',
    scheduled_at: null,
    schedule_time: null,
    schedule_weekdays: null,
    next_run_at: null,
    last_run_at: null,
    schedule_active: false,
    schedule_source_id: null,
    repeat_rounds: 1,
    round_index: 1,
    created_by: 'tester',
    created_at: '2026-12-14T00:00:00Z',
    started_at: '2026-12-14T00:00:00Z',
    finished_at: '2026-12-14T00:10:00Z',
    summary: null,
    error_message: null,
    ...overrides,
  }
}

function mountMonitor(
  task: BatchTask,
  props: Record<string, unknown> = {},
  permissions: string[] = ['execution:retry'],
) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const workspace = useWorkspaceStore()
  // 仅项目级权限生效（与 usePermissions.canInProject 的口径一致）
  workspace.currentProject = {
    id: 1,
    permissions,
    domain_permissions: [],
  } as never
  return mount(BatchMonitor, {
    props: { task, metrics: null, executions: [], ...props },
    global: {
      plugins: [pinia],
      stubs: {
        PaginationBar: true,
        RollingNumber: true,
        MetricValue: true,
        SwapText: true,
        StatusPill: true,
        SelectButton: true,
      },
    },
  })
}

function refreshButton(wrapper: ReturnType<typeof mountMonitor>) {
  return wrapper.findAll('button').find((button) => button.text().includes('重拉'))
}

describe('BatchMonitor · 批量重拉调用链', () => {
  it('已结束的具体批次展示「重拉调用链」并派发 refresh-telemetry', async () => {
    const wrapper = mountMonitor(makeTask())
    const button = refreshButton(wrapper)
    expect(button, '已完成批次应展示重拉入口').toBeTruthy()
    await button!.trigger('click')
    expect(wrapper.emitted('refresh-telemetry')).toHaveLength(1)
  })

  it('执行中的批次仍可重拉（后端只跳过在途执行）', () => {
    expect(refreshButton(mountMonitor(makeTask({ status: 'RUNNING', control_state: 'RUNNING' })))).toBeTruthy()
  })

  it('计划配置行 / 等待启动的批次不展示重拉入口', () => {
    expect(
      refreshButton(
        mountMonitor(
          makeTask({
            task_role: 'PLAN',
            status: 'SCHEDULED',
            schedule_type: 'DAILY',
            schedule_time: '02:00',
            schedule_active: true,
          }),
        ),
      ),
    ).toBeUndefined()
    expect(refreshButton(mountMonitor(makeTask({ status: 'PENDING', finished_cases: 0 })))).toBeUndefined()
  })

  it('无 execution:retry 权限不展示；请求进行中按钮禁用并显示「重拉中…」', () => {
    expect(refreshButton(mountMonitor(makeTask(), {}, ['task:read']))).toBeUndefined()
    const wrapper = mountMonitor(makeTask(), { refreshingTelemetry: true })
    const button = refreshButton(wrapper)
    expect(button?.text()).toContain('重拉中…')
    expect(button?.attributes('disabled')).toBeDefined()
  })
})
