import { beforeEach, describe, expect, it, vi } from 'vitest'

const httpMock = vi.hoisted(() => ({ get: vi.fn(async () => ({})) }))

vi.mock('../../src/api/client', () => ({
  http: httpMock,
}))

import { caseWorkbenchApi } from '../../src/api/caseWorkbench'

describe('R1-D04 caseWorkbench facets API', () => {
  beforeEach(() => {
    httpMock.get.mockClear()
  })

  it('传递当前执行环境 exec_env_id；未选择环境时仅提交 facet_field', async () => {
    await caseWorkbenchApi.facets('exec_status', 1771)
    expect(httpMock.get).toHaveBeenLastCalledWith('/cases/facets', {
      facet_field: 'exec_status',
      exec_env_id: 1771,
    })
    await caseWorkbenchApi.facets('case_tier')
    expect(httpMock.get).toHaveBeenLastCalledWith('/cases/facets', {
      facet_field: 'case_tier',
    })
    await caseWorkbenchApi.facets('case_tier', null)
    expect(httpMock.get).toHaveBeenLastCalledWith('/cases/facets', {
      facet_field: 'case_tier',
    })
  })
})
