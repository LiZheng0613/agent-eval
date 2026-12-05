/**
 * 角色权限进度 / 复制角色权限裁剪（ARCH-001 审计尾项 FIX-07）。
 *
 * 权限树严格按所选角色作用域过滤，但角色详情 ``permission_codes`` 可能含跨作用域权限
 * （如 SYSTEM_ADMIN 持全平台权限）。统计与复制时必须按作用域对齐，避免出现 >100% 或后端 422。
 */
import type { Permission } from '../types'

export type RoleScope = 'PLATFORM' | 'DOMAIN' | 'PROJECT'

export interface RolePermissionProgress {
  /** 分子：已授权且计入当前统计口径的权限数 */
  selected: number
  /** 分母：当前统计口径下的全部权限数（恒 >= selected） */
  total: number
  /** 0 ~ 100 的整数百分比 */
  percent: number
}

function permissionScope(item: Permission): string {
  return item.scope ?? 'PROJECT'
}

/**
 * 仅保留属于指定作用域的权限码（保持原顺序、去重）。
 */
export function filterPermissionCodesByScope(codes: readonly string[], permissions: readonly Permission[], scope: RoleScope): string[] {
  const allowed = new Set(permissions.filter((item) => permissionScope(item) === scope).map((item) => item.code))
  const seen = new Set<string>()
  const result: string[] = []
  for (const code of codes) {
    if (allowed.has(code) && !seen.has(code)) {
      seen.add(code)
      result.push(code)
    }
  }
  return result
}

/**
 * 计算角色权限授权进度。
 *
 * - 普通角色：分子 = ``selectedCodes`` 与当前 scope 权限的交集数量，分母 = 当前 scope 权限总数；
 * - ``isAdmin``（SYSTEM_ADMIN 持全平台全量权限）：分子 = 全部已选权限数，分母 = 全部权限数；
 *
 * 两种口径均保证 ``selected <= total``、``percent <= 100``。
 */
export function rolePermissionProgress(
  selectedCodes: readonly string[],
  permissions: readonly Permission[],
  scope: RoleScope,
  { isAdmin = false }: { isAdmin?: boolean } = {},
): RolePermissionProgress {
  const scoped = permissions.filter((item) => permissionScope(item) === scope)
  const selected = isAdmin
    ? selectedCodes.length
    : filterPermissionCodesByScope(selectedCodes, permissions, scope).length
  const total = isAdmin ? permissions.length : scoped.length
  const percent = total > 0 ? Math.min(100, Math.round((Math.min(selected, total) / total) * 100)) : 0
  return { selected: Math.min(selected, total), total, percent }
}
