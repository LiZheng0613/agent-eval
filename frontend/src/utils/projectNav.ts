/**
 * 项目内导航路径拼接（ARCH-001 审计修复 P0-11）。
 *
 * 侧边栏项目内链接必须显式携带当前 Tab 的项目前缀 `/p/<code>/...`，
 * 不再依赖 localStorage「上次项目」记忆对裸路径做重定向，杜绝跨 Tab 租户串台。
 */
export function projectNavPath(itemPath: string, projectCode: string | null | undefined): string {
  if (!projectCode) return itemPath
  if (itemPath === '/' || itemPath === '') return `/p/${projectCode}/dashboard`
  const suffix = itemPath.startsWith('/') ? itemPath : `/${itemPath}`
  return `/p/${projectCode}${suffix.replace(/\/$/, '')}`
}
