/** ARCH-006 环境多步鉴权链前端纯函数（便于单测）。 */
import type { PreHookStep } from '../types'

export function nextPreHookStepId(steps: PreHookStep[]): string {
  let maxSuffix = 0
  const used = new Set<string>()
  for (const step of steps) {
    const stepId = String(step.step_id ?? '').trim()
    if (!stepId) continue
    used.add(stepId)
    const match = /^step_(\d+)$/.exec(stepId)
    if (match) maxSuffix = Math.max(maxSuffix, Number(match[1]))
  }
  let candidate = `step_${maxSuffix + 1}`
  let suffix = maxSuffix + 1
  while (used.has(candidate)) {
    suffix += 1
    candidate = `step_${suffix}`
  }
  return candidate
}

export function createPreHookStep(indexOrSteps: number | PreHookStep[] = 0): PreHookStep {
  const stepId = Array.isArray(indexOrSteps)
    ? nextPreHookStepId(indexOrSteps)
    : `step_${indexOrSteps + 1}`
  return {
    step_id: stepId,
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
  const used = new Set<string>()
  let maxSuffix = 0
  for (const item of steps) {
    const stepId = String(item.step_id ?? '').trim()
    const match = /^step_(\d+)$/.exec(stepId)
    if (match) maxSuffix = Math.max(maxSuffix, Number(match[1]))
  }
  return steps.map((item) => {
    let stepId = String(item.step_id ?? '').trim()
    if (!stepId || used.has(stepId)) {
      do {
        maxSuffix += 1
        stepId = `step_${maxSuffix}`
      } while (used.has(stepId))
    }
    used.add(stepId)
    return {
      ...item,
      step_id: stepId,
      name: item.name ?? '',
      enabled: item.enabled !== false,
      method: item.method || 'POST',
      path: item.path || '/',
      headers: item.headers ?? {},
      cookies: item.cookies ?? {},
      forward_cookies_across_hosts: item.forward_cookies_across_hosts !== false,
      extract: item.extract ?? {},
    }
  })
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
