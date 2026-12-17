/**
 * 通知通道脱敏配置编辑辅助（R1-D10）。
 *
 * 后端回显的敏感 URL / header 值以 `***` 脱敏：
 * - URL 与当前脱敏回显完全一致：前端不发送该字段，保持原存储值；
 * - URL 含 `***` 但与回显不同：属于局部修改，直接阻止并提示重新输入完整 URL；
 * - headers 保持 `***` 的键表示沿用原密文；从 JSON 中删除的键会在提交字典中消失，
 *   由后端按真实删除处理。
 */
export function containsMaskPlaceholder(value: unknown): boolean {
  if (typeof value !== 'string') return false
  return value.includes('***') || value.toUpperCase().includes('%2A%2A%2A')
}

export interface MaskedUrlEditResult {
  ok: boolean
  /** 保持原值不变时前端不应把脱敏 URL 发回后端。 */
  preserve: boolean
  message?: string
}

export function evaluateMaskedUrlEdit(
  originalUrl: string,
  currentUrl: string,
  editing: boolean,
): MaskedUrlEditResult {
  if (!editing) return { ok: true, preserve: false }
  const original = typeof originalUrl === 'string' ? originalUrl.trim() : ''
  const current = typeof currentUrl === 'string' ? currentUrl.trim() : ''
  const originalMasked = containsMaskPlaceholder(original)
  if (originalMasked && current === original) {
    return { ok: true, preserve: true }
  }
  if (containsMaskPlaceholder(current)) {
    return {
      ok: false,
      preserve: false,
      message: '含脱敏占位符的 URL 不支持局部修改，请重新输入完整 URL 或保持原值不变',
    }
  }
  return { ok: true, preserve: false }
}

/**
 * 规范化对象型 JSON 字段提交值：
 * 空文本时 headers 提交 `{}`（从而真实删除所有旧 header key），其余字段保留 null 清空语义。
 */
export function emptyJsonFieldValue(key: string): Record<string, never> | null {
  return key === 'headers' ? {} : null
}
