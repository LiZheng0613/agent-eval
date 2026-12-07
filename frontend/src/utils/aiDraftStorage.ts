/**
 * AI 用例草稿本地存储键（AUDIT-034）。
 *
 * 草稿包含用户自由输入的 prompt 与模型生成的业务内容，此前以全局固定键
 * `agent-eval:ai-draft:v1` 明文落在 localStorage：同一浏览器换号登录后，下一位用户打开
 * 「新建用例」会直接恢复上一位用户的草稿。现改为按「用户 id + 项目 id」隔离存储，
 * 并在登出时清理当前用户的全部草稿键（含旧固定键）。
 */
export const LEGACY_AI_DRAFT_STORAGE_KEY = 'agent-eval:ai-draft:v1'
const AI_DRAFT_KEY_PREFIX = 'agent-eval:ai-draft:v2'

export function aiDraftStorageKey(userId: number | null | undefined, projectId: number | null | undefined): string {
  return `${AI_DRAFT_KEY_PREFIX}:u:${userId ?? 'anon'}:p:${projectId ?? 'none'}`
}

function storage(): Storage | null {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage
  } catch {
    return null
  }
}

/** 清理指定用户的全部 AI 草稿（跨项目）以及旧版全局固定键。 */
export function clearAiDraftsForUser(userId: number | null | undefined): number {
  const store = storage()
  if (!store) return 0
  let removed = 0
  const userPrefix = `${AI_DRAFT_KEY_PREFIX}:u:${userId ?? 'anon'}:`
  const keys: string[] = []
  for (let index = 0; index < store.length; index += 1) {
    const key = store.key(index)
    if (key && (key.startsWith(userPrefix) || key === LEGACY_AI_DRAFT_STORAGE_KEY)) keys.push(key)
  }
  for (const key of keys) {
    store.removeItem(key)
    removed += 1
  }
  return removed
}
