/** ARCH-006 环境多步鉴权链前端纯函数（便于单测）。 */
import type { PreHookStep } from '../types'

export function createPreHookStep(index: number): PreHookStep {
  return {
    step_id: `step_${index + 1}`,
    name: '',
    enabled: true,
    skip_if: null,
    method: 'POST',
    base_url: null,
    path: '/',
    headers: {},
    cookies: {},
    forward_cookies_across_hosts: true,
    body: null,
    extract: {},
  }
}

export function movePreHookStep(
  steps: PreHookStep[],
  index: number,
  delta: number,
): PreHookStep[] {
  const target = index + delta
  if (index < 0 || index >= steps.length || target < 0 || target >= steps.length) {
    return steps
  }
  const next = steps.slice()
  const [item] = next.splice(index, 1)
  next.splice(target, 0, item)
  return next
}

export function togglePreHookStep(steps: PreHookStep[], index: number): PreHookStep[] {
  return steps.map((item, current) =>
    current === index ? { ...item, enabled: item.enabled === false } : item,
  )
}

export function normalizePreHookSteps(steps: PreHookStep[]): PreHookStep[] {
  return steps.map((item, index) => ({
    ...item,
    step_id: (item.step_id || `step_${index + 1}`).trim(),
    name: item.name ?? '',
    enabled: item.enabled !== false,
    method: item.method || 'POST',
    path: item.path || '/',
    headers: item.headers ?? {},
    cookies: item.cookies ?? {},
    forward_cookies_across_hosts: item.forward_cookies_across_hosts !== false,
    extract: item.extract ?? {},
  }))
}

/** 前置步骤提取变量名（用于变量来源标注）。 */
export function preHookVariableKeys(steps: PreHookStep[]): string[] {
  const names: string[] = []
  steps.forEach((step) => {
    if (step.enabled === false) return
    const keys = Object.keys(step.extract ?? {})
    if (keys.length) names.push(...keys)
    else if (step.token_var) names.push(step.token_var)
  })
  return [...new Set(names)]
}

export function parseCookieTemplate(text: string): Record<string, string> {
  const trimmed = text.trim()
  if (!trimmed) return {}
  const parsed = JSON.parse(trimmed) as unknown
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('Cookie 模板必须是 JSON 对象')
  }
  return Object.fromEntries(
    Object.entries(parsed as Record<string, unknown>).map(([key, value]) => [
      key,
      typeof value === 'string' ? value : JSON.stringify(value),
    ]),
  )
}
