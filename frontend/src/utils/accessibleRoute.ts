/**
 * 默认落地路由计算（R2 FINAL-05）：同时参考平台级权限与项目级权限。
 *
 * 后端 `/auth/me` 只返回平台级权限集；项目成员的真实权限来自 `/workspaces/my`。
 * 纯项目成员（非管理员）没有任何平台级权限，若只看 `auth.can` 会被误导至 403。
 */
export interface PermissionReader {
  can(code: string): boolean
}

const OPS_PERMISSIONS = [
  'stats:read',
  'candidate:read',
  'grader:run',
  'caliber:read',
  'capability:read',
] as const

const SETTINGS_PERMISSIONS = ['environment:read', 'model:read', 'maintenance:read'] as const

export function firstAccessiblePath(
  auth: PermissionReader,
  workspace?: PermissionReader | null,
): string {
  const can = (code: string): boolean => auth.can(code) || Boolean(workspace?.can(code))
  const canAny = (codes: readonly string[]): boolean => codes.some(can)

  if (can('dashboard:read')) return '/'
  if (can('task:read')) return '/tasks'
  if (can('case:read')) return '/cases'
  if (can('prompt:read')) return '/prompts'
  if (canAny(OPS_PERMISSIONS)) return '/ops'
  if (can('user:read')) return '/admin/users'
  if (can('role:read')) return '/admin/roles'
  if (can('audit:read')) return '/admin/audit'
  if (canAny(SETTINGS_PERMISSIONS)) return '/settings'
  // 纯项目成员可能只有项目级权限：交给根路由按当前项目重定向，而不是直接 403。
  return '/'
}
