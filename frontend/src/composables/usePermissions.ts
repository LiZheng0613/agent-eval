import { useAuthStore } from '../stores/auth'
import { useWorkspaceStore } from '../stores/workspace'

/**
 * 统一鉴权辅助（P1-07）。
 *
 * - `canInProject(code)`：项目资源（用例 / 任务 / 环境 / 模型 / Prompt / 能力 / 大盘 ...）
 *   的操作权限。后端 `/auth/me` 不带项目头，只返回平台级权限集；项目成员的真实权限
 *   来自 `/workspaces/my` 的 `project.permissions`。二者任一命中即可，平台管理员直通。
 * - `canPlatform(code)`：仅平台级管理（用户 / 角色 / 审计 / Worker 运维）使用。
 */
export function usePermissions() {
  const auth = useAuthStore()
  const workspace = useWorkspaceStore()

  /**
   * 项目资源权限严格收敛为 `auth.isAdmin || workspace.can(code)`（ARCH-001 §3.3）。
   * `/auth/me` 返回的是平台级权限集（platform scope），绝不能用于项目资源判定，
   * 否则平台审计员等角色会被前端误放行项目页面。
   */
  function canInProject(code: string): boolean {
    return auth.isAdmin || workspace.can(code)
  }

  function canInProjectAny(codes: string[]): boolean {
    return codes.some(canInProject)
  }

  function canPlatform(code: string): boolean {
    return auth.isAdmin || auth.canPlatform(code)
  }

  function canPlatformAny(codes: string[]): boolean {
    return codes.some(canPlatform)
  }

  function canDomain(code: string): boolean {
    return auth.isAdmin || workspace.canDomain(code)
  }

  return { canInProject, canInProjectAny, canPlatform, canPlatformAny, canDomain }
}
