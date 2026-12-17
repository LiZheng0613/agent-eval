/**
 * 统一通知跳转链接解析（R1-A35 / ARCH-009 §8.1）。
 *
 * 顶部铃铛（AppShell）与个人中心收件箱（PersonalCenterView）必须共享同一套
 * `payload.deep_link` 安全校验与 `approval.*` / `task.*` / `telemetry.*` 回退映射，
 * 避免同一通知在不同入口跳到不同页面。
 */
export interface NotificationLinkSource {
  event_type: string
  resource_id?: string | number | null
  project_code?: string | null
  payload?: Record<string, unknown> | null
}

/** SEC-06：只允许站内相对路径，拒绝 //evil.com、javascript:、反斜杠等注入。 */
export function safeDeepLink(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const link = value.trim()
  if (!link.startsWith('/') || link.startsWith('//') || link.includes('\\')) return null
  if (/[\u0000-\u001f\u007f]/.test(link)) return null
  return link
}

export function notificationLink(item: NotificationLinkSource): string {
  const deepLink = safeDeepLink(item.payload?.deep_link)
  if (deepLink) return deepLink
  const prefix = item.project_code ? `/p/${encodeURIComponent(item.project_code)}` : ''
  if (item.event_type.startsWith('task.')) {
    return `${prefix}/tasks/${item.resource_id ?? ''}`
  }
  if (item.event_type.startsWith('approval.')) {
    const id = Number(item.resource_id)
    return Number.isFinite(id) && id > 0 ? `/approvals?id=${id}` : '/approvals'
  }
  if (item.event_type.includes('case_promotion') || item.event_type.includes('case_transfer')) {
    return '/approvals?category=CASE'
  }
  if (item.event_type.startsWith('telemetry.')) {
    const execId = Number(item.resource_id)
    if (Number.isFinite(execId) && execId > 0) {
      return `${prefix}/traces/${execId}?execution=${execId}`
    }
    return `${prefix}/settings?tab=telemetry`
  }
  return '/me'
}
