/**
 * 认证身份判定（R1-A04）：
 * 个人访问令牌（PAT：`ae_pat_*` / `ae_adm_*`）即使持有人是 SYSTEM_ADMIN，
 * 也不得在前端被误判为全权平台管理员。除令牌前缀兜底外，同时兼容后端
 * `/auth/me` 返回的 `is_pat` / `token_kind` / `restricted` / `role` 受限标识。
 */
export interface AuthIdentityProfile {
  roles?: string[] | null
  role?: string | null
  is_pat?: boolean | null
  token_kind?: string | null
  restricted?: boolean | null
  is_restricted?: boolean | null
}

const TOKEN_PREFIXES = ['ae_pat_', 'ae_adm_']

const RESTRICTED_ROLE_VALUES = new Set([
  'PAT',
  'RESTRICTED_PAT',
  'API_TOKEN',
  'PERSONAL_ACCESS_TOKEN',
  'RESTRICTED',
  'RESTRICTED_TOKEN',
  'TOKEN',
  'SERVICE_ACCOUNT',
])

export function isPatTokenString(token: string | null | undefined): boolean {
  if (!token) return false
  return TOKEN_PREFIXES.some((prefix) => token.startsWith(prefix))
}

export function isRestrictedTokenProfile(
  profile: AuthIdentityProfile | null | undefined,
  token?: string | null,
): boolean {
  if (isPatTokenString(token)) return true
  if (!profile) return false
  if (profile.is_pat === true || profile.restricted === true || profile.is_restricted === true) {
    return true
  }
  const kind = String(profile.token_kind ?? '').trim().toUpperCase()
  if (kind && kind !== 'JWT' && kind !== 'SESSION' && kind !== 'PASSWORD') return true
  const role = String(profile.role ?? '').trim().toUpperCase()
  if (role && RESTRICTED_ROLE_VALUES.has(role)) return true
  // SR-24：仅精确枚举受限角色，杜绝 PATCH_ADMIN / DISPATCHER 等正常角色被误判。
  if (role === 'PAT' || role === 'RESTRICTED_PAT' || role === 'TOKEN') return true
  return false
}

export function isPlatformAdminProfile(
  profile: AuthIdentityProfile | null | undefined,
  token?: string | null,
): boolean {
  if (isRestrictedTokenProfile(profile, token)) return false
  if (!profile) return false
  if (Array.isArray(profile.roles) && profile.roles.includes('SYSTEM_ADMIN')) return true
  return String(profile.role ?? '').trim().toUpperCase() === 'SYSTEM_ADMIN'
}
