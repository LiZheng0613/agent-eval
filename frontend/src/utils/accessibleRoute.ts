/**
 * 默认落地路由计算（R2 FINAL-05）：同时参考平台级权限与项目级权限。
 *
 * 后端 `/auth/me` 只返回平台级权限集；项目成员的真实权限来自 `/workspaces/my`。
 * 纯项目成员（非管理员）没有任何平台级权限，若只看 `auth.can` 会被误导至 403。
 *
 * ARCH-001 §6.2：零项目、零平台权限的用户落到 `/onboarding` 项目与领域中心（彻底消灭 /403 死循环）。
 */
export interface PermissionReader {
  can(code: string): boolean
  canPlatform?(code: string): boolean
}

function canPlatformOf(auth: PermissionReader): (code: string) => boolean {
  return auth.canPlatform ? (code) => Boolean(auth.canPlatform?.(code)) : (code) => auth.can(code)
}

const PROJECT_OPS_PERMISSIONS = [
  'stats:read',
  'candidate:read',
  'caliber:read',
  'capability:read',
] as const

const PLATFORM_OPS_PERMISSIONS = [
  'ops:workers:read',
  'ops:platform:read',
  'grader:run',
] as const

const SETTINGS_PERMISSIONS = [
  'environment:read',
  'model:read',
  'maintenance:read',
] as const

const PROMOTION_PERMISSIONS = [
  'case_flow:pull',
  'case_flow:promote_submit',
  'case_flow:promote_approve',
] as const

export function firstAdminAccessPath(auth: PermissionReader): string | null {
  const canPlatform = canPlatformOf(auth)
  if (canPlatform('user:read')) return '/admin/users'
  if (canPlatform('role:read')) return '/admin/roles'
  if (canPlatform('audit:read')) return '/admin/audit'
  if (PLATFORM_OPS_PERMISSIONS.some((code) => canPlatform(code))) return '/admin/ops'
  return null
}

export function firstProjectEntryPath(
  projectCode: string,
  auth: PermissionReader & { isAdmin?: boolean },
  workspace?: PermissionReader | null,
): string {
  const prefix = `/p/${encodeURIComponent(projectCode)}`
  if (auth.isAdmin) return `${prefix}/dashboard`
  const can = (code: string): boolean => auth.can(code) || Boolean(workspace?.can(code))
  const canPlatform = canPlatformOf(auth)
  const canAny = (codes: readonly string[]): boolean => codes.some(can)
  const canAnyPlatform = (codes: readonly string[]): boolean =>
    codes.some((code) => canPlatform(code))
  if (can('dashboard:read')) return `${prefix}/dashboard`
  if (can('task:read')) return `${prefix}/tasks`
  if (can('case:read')) return `${prefix}/cases`
  if (can('prompt:read')) return `${prefix}/prompts`
  if (canAny(PROJECT_OPS_PERMISSIONS) || canAnyPlatform(PLATFORM_OPS_PERMISSIONS)) {
    return `${prefix}/ops`
  }
  if (canAny(SETTINGS_PERMISSIONS)) return `${prefix}/settings`
  if (can('project:read')) return `${prefix}/settings/project`
  if (canAny(PROMOTION_PERMISSIONS)) return '/approvals?category=CASE'
  return '/onboarding'
}

export interface WorkspaceProjectAware {
  projects?: readonly unknown[]
}

export function firstAccessiblePath(
  auth: PermissionReader,
  workspace?: (PermissionReader & WorkspaceProjectAware) | null,
): string {
  const can = (code: string): boolean => auth.can(code) || Boolean(workspace?.can(code))
  const canPlatform = canPlatformOf(auth)
  const canAny = (codes: readonly string[]): boolean => codes.some(can)
  const canAnyPlatform = (codes: readonly string[]): boolean =>
    codes.some((code) => canPlatform(code))

  if (can('dashboard:read')) return '/'
  if (can('task:read')) return '/tasks'
  if (can('case:read')) return '/cases'
  if (can('prompt:read')) return '/prompts'
  if (canAny(PROJECT_OPS_PERMISSIONS)) return '/ops'
  if (canPlatform('user:read')) return '/admin/users'
  if (canPlatform('role:read')) return '/admin/roles'
  if (canPlatform('audit:read')) return '/admin/audit'
  // AUDIT-032：判定依据是「是否存在可进入的项目」而非「是否传入了 workspace store」——
  // 生产调用方总会传入 store 对象，零项目的平台运维角色此前被误导向裸 /ops 再回落 /onboarding。
  if (canAnyPlatform(PLATFORM_OPS_PERMISSIONS)) {
    return workspace?.projects?.length ? '/ops' : '/admin/ops'
  }
  if (canAny(SETTINGS_PERMISSIONS)) return '/settings'
  if (can('project:read')) return '/settings/project'
  if (canAny(PROMOTION_PERMISSIONS)) return '/approvals?category=CASE'
  // 既无平台权限也无项目权限：引导至入驻中心，而不是 403。
  return '/onboarding'
}
