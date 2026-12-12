/**
 * 「上次项目 / 阶段」记忆（按账号隔离）。
 *
 * 用户退出登录、Token 过期或关闭浏览器后重新登录时，应直接回到上次所在的项目
 * （DEV / QA 阶段），而不是从第一个可访问项目开始、再手动切换。
 *
 * 安全约束：
 * - 存储键按登录名隔离（`agent_eval_last_project:<username>`），同一浏览器换账号
 *   不会继承上一个账号的项目；
 * - 该记忆只用于默认落地，不参与接口租户头（X-Project-Id），显式 `/p/:code/...`
 *   URL 始终优先。
 */

/** 当前登录账号的 localStorage 键（与 auth store 共用，避免重复硬编码）。 */
export const CURRENT_USER_KEY = 'agent_eval_user'

/** 旧版本全局键：仅用于升级时迁移到账号级键。 */
const LEGACY_LAST_PROJECT_KEY = 'agent_eval_last_project'
const LAST_PROJECT_PREFIX = 'agent_eval_last_project:'

export interface LastWorkspaceMemory {
  /** 上次所在项目编码（DEV / QA 各对应一个项目）。 */
  code: string
}

interface ProjectLike {
  id: number
  code: string
}

function readStorage(): Storage | null {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage
  } catch {
    return null
  }
}

function normalizeUsername(username: string): string {
  return username.trim().toLowerCase()
}

function currentUsername(): string {
  const storage = readStorage()
  if (!storage) return ''
  return storage.getItem(CURRENT_USER_KEY) ?? ''
}

export function lastWorkspaceStorageKey(username: string): string {
  return `${LAST_PROJECT_PREFIX}${normalizeUsername(username)}`
}

/**
 * 读取当前账号上次所在项目。
 *
 * 若账号级键不存在但旧全局键存在（从旧版本升级），在已登录（存在用户名）时把旧值
 * 迁移到当前账号并删除旧键；无法确定账号时不做迁移，避免串台。
 */
export function readLastWorkspace(username = currentUsername()): LastWorkspaceMemory | null {
  const storage = readStorage()
  const normalized = normalizeUsername(username)
  if (!storage || !normalized) return null

  const scopedKey = lastWorkspaceStorageKey(normalized)
  const scoped = (storage.getItem(scopedKey) ?? '').trim()
  if (scoped) return { code: scoped }

  const legacy = (storage.getItem(LEGACY_LAST_PROJECT_KEY) ?? '').trim()
  if (!legacy) return null
  storage.setItem(scopedKey, legacy)
  storage.removeItem(LEGACY_LAST_PROJECT_KEY)
  return { code: legacy }
}

/** 记录当前账号上次所在项目编码。 */
export function writeLastWorkspace(code: string, username = currentUsername()): void {
  const storage = readStorage()
  const normalized = normalizeUsername(username)
  const value = code.trim()
  if (!storage || !normalized || !value) return
  storage.setItem(lastWorkspaceStorageKey(normalized), value)
  storage.removeItem(LEGACY_LAST_PROJECT_KEY)
}

/**
 * 在可访问项目中选择恢复目标：上次项目 → 后端 `current_project_id` → 第一个可访问项目。
 * 上次项目已被移除或失去权限时自动回退，不产生 403 死循环。
 */
export function resolveRestoredProject<T extends ProjectLike>(
  projects: readonly T[],
  lastCode: string | null | undefined,
  currentId: number | null | undefined,
): T | null {
  const remembered = lastCode
    ? projects.find((project) => project.code === lastCode)
    : undefined
  if (remembered) return remembered

  const backendCurrent =
    currentId === null || currentId === undefined
      ? undefined
      : projects.find((project) => project.id === currentId)
  return backendCurrent ?? projects[0] ?? null
}
