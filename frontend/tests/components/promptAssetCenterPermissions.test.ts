import { beforeEach, describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

import PromptAssetCenter from '../../src/views/components/PromptAssetCenter.vue'
import { useAuthStore } from '../../src/stores/auth'
import { useWorkspaceStore } from '../../src/stores/workspace'
import type { PromptTemplate } from '../../src/types'

function makeTemplate(scope: 'DOMAIN' | 'PLATFORM' | 'STAGE'): PromptTemplate {
  return {
    id: 9,
    code: 'shared-prompt',
    name: '共享模板',
    description: '',
    template_type: 'USER_SIMULATOR',
    scope_type: scope,
    is_builtin: false,
    is_active: true,
    deprecated_at: null,
    forked_from_id: null,
    forked_from_version: null,
    current_version: 2,
    ref_count: 0,
    created_at: '2026-12-10T00:00:00',
    updated_at: '2026-12-10T00:00:00',
    versions: [
      {
        id: 1,
        version: 1,
        content: 'v1',
        changelog: '',
        variables: [],
        created_by: 'admin',
        created_at: '2026-12-10T00:00:00',
      },
      {
        id: 2,
        version: 2,
        content: 'v2',
        changelog: '',
        variables: [],
        created_by: 'admin',
        created_at: '2026-12-11T00:00:00',
      },
    ],
  } as unknown as PromptTemplate
}

describe('PromptAssetCenter SR-28 权限门控回归', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    if (typeof window.matchMedia !== 'function') {
      Object.defineProperty(window, 'matchMedia', {
        writable: true,
        value: (query: string) => ({
          matches: false,
          media: query,
          onchange: null,
          addListener: () => {},
          removeListener: () => {},
          addEventListener: () => {},
          removeEventListener: () => {},
          dispatchEvent: () => false,
        }),
      })
    }
  })

  it.each(['DOMAIN', 'PLATFORM'] as const)(
    '普通 prompt:write 成员查看 %s 模板可沙盒试用/派生，但不可编辑/删除/回滚',
    (scope) => {
      const pinia = createPinia()
      setActivePinia(pinia)
      const auth = useAuthStore()
      auth.user = {
        id: 2,
        username: 'member',
        display_name: 'Member',
        roles: ['PROJECT_MEMBER'],
        permissions: ['prompt:write'],
        must_change_password: false,
      } as never
      const workspace = useWorkspaceStore()
      workspace.currentProject = {
        id: 1,
        code: 'ask-bill-dev',
        name: 'Dev',
        stage: 'DEV',
        domain_id: 1,
        permissions: ['prompt:write'],
        can_manage_domain: false,
      } as never

      const wrapper = mount(PromptAssetCenter, {
        props: { template: makeTemplate(scope), loading: false },
        global: { plugins: [pinia] },
      })
      const buttons = wrapper.findAll('button').map((item) => item.text().trim())

      expect(buttons).toContain('沙盒试用')
      expect(buttons).toContain('复制到本团队')
      expect(buttons).toContain('用此版本试用')
      expect(buttons).not.toContain('发布新版本')
      expect(buttons).not.toContain('编辑')
      expect(buttons).not.toContain('删除')
      expect(buttons).not.toContain('下线停用')
      expect(buttons.some((label) => label.includes('回滚到此版本'))).toBe(false)
    },
  )
})
