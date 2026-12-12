import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { http, setActiveProjectId } from '../api/client'
import type { WorkspaceDomainGroup, WorkspaceProject, WorkspaceTree } from '../types'
import {
  readLastWorkspace,
  resolveRestoredProject,
  writeLastWorkspace,
} from '../utils/lastWorkspace'

export const useWorkspaceStore = defineStore('workspace', () => {
  const domains = ref<WorkspaceTree['domains']>([])
  const currentProject = ref<WorkspaceProject | null>(null)
  const loaded = ref(false)
  const loading = ref(false)
  const hasDomainRole = ref(false)
  /** 最近一次 /workspaces/my 加载失败的原因；非空表示处于错误态（路由守卫不再重定向造成死循环） */
  const loadError = ref<string | null>(null)

  const projects = computed<WorkspaceProject[]>(() =>
    domains.value.flatMap((group) => group.projects),
  )
  const currentRole = computed(() => currentProject.value?.role ?? null)
  // ARCH-001：角色展示名与来源（PLATFORM / PROJECT / DOMAIN）由后端 /workspaces/my 真实计算
  const currentRoleName = computed(() => currentProject.value?.role_name ?? null)
  const currentRoleSource = computed(() => currentProject.value?.role_source ?? null)
  const currentGroup = computed<WorkspaceDomainGroup | null>(
    () => domains.value.find((group) => group.domain.id === currentProject.value?.domain_id) ?? null,
  )
  const currentDomainRole = computed(() => currentGroup.value?.domain_role ?? null)
  const currentDomainRoleName = computed(() => currentGroup.value?.domain_role_name ?? null)
  const currentDomainPermissions = computed<Set<string>>(
    () => new Set(currentGroup.value?.domain_permissions ?? []),
  )
  // 权限完全来自后端 /workspaces/my 的真实计算结果，前端不再维护硬编码角色表。
  const projectPermissions = computed<Set<string>>(
    () => new Set(currentProject.value?.permissions ?? []),
  )
  // 多项目 / 主管自动解锁「多项目总览」视角（ARCH-001 §6.3）
  const multiProjectView = computed(() => hasDomainRole.value || projects.value.length >= 2)

  function can(code: string): boolean {
    return projectPermissions.value.has(code)
  }

  /** 项目内有效权限（仅来自 /workspaces/my 的当前项目计算结果，不含平台级权限）。 */
  function canInProject(code: string): boolean {
    return projectPermissions.value.has(code)
  }

  function canDomain(code: string): boolean {
    return currentDomainPermissions.value.has(code)
  }

  function applyProject(project: WorkspaceProject): void {
    currentProject.value = project
    // 按当前登录账号记忆上次项目/阶段（退出登录、Token 过期、关闭浏览器后仍可恢复）。
    writeLastWorkspace(project.code)
    setActiveProjectId(project.id)
    window.dispatchEvent(new CustomEvent('workspace:changed', { detail: project.id }))
  }

  function clearCurrentProject(): void {
    // 零项目：保持 loaded=true 且保留 domains / hasDomainRole（域主管可能仅持域角色），
    // 仅清空当前项目上下文，避免路由守卫反复触发加载形成 /403 死循环。
    // 不清除「上次项目」记忆：临时无项目/无权限不应抹掉账号偏好，下次加载会自动回退。
    currentProject.value = null
    setActiveProjectId(null)
    window.dispatchEvent(new CustomEvent('workspace:changed', { detail: null }))
  }

  async function loadWorkspaces(includeInactive = false): Promise<void> {
    loading.value = true
    loadError.value = null
    try {
      const data = await http.get<WorkspaceTree>('/workspaces/my', {
        include_inactive: includeInactive,
      })
      domains.value = data.domains
      hasDomainRole.value = Boolean(data.has_domain_role)
      loaded.value = true
      // 恢复优先级：当前账号上次项目 → 后端 current_project_id → 第一个可访问项目。
      const last = readLastWorkspace()
      const target = resolveRestoredProject(
        projects.value,
        last?.code,
        data.current_project_id,
      )
      if (target) applyProject(target)
      else clearCurrentProject()
    } catch (exc) {
      loadError.value = exc instanceof Error ? exc.message : String(exc)
      throw exc
    } finally {
      loading.value = false
    }
  }

  function selectProjectByCode(code: string): boolean {
    const project = projects.value.find((item) => item.code === code)
    if (!project) return false
    if (currentProject.value?.id !== project.id) applyProject(project)
    return true
  }

  function currentProjectId(): number | undefined {
    return currentProject.value?.id
  }

  function reset(): void {
    domains.value = []
    currentProject.value = null
    hasDomainRole.value = false
    loaded.value = false
    loading.value = false
    loadError.value = null
    // 登出只清当前会话的项目上下文，不删除「上次项目」记忆：
    // 记忆已按账号隔离（agent_eval_last_project:<username>），换号不会串台；
    // 同账号退出/关闭浏览器后重新登录应回到上次的项目/阶段（DEV/QA）。
    setActiveProjectId(null)
    window.dispatchEvent(new CustomEvent('workspace:changed', { detail: null }))
  }

  return {
    domains,
    projects,
    currentProject,
    currentRole,
    currentRoleName,
    currentRoleSource,
    currentGroup,
    currentDomainRole,
    currentDomainRoleName,
    currentDomainPermissions,
    projectPermissions,
    hasDomainRole,
    multiProjectView,
    loaded,
    loading,
    loadError,
    can,
    canInProject,
    canDomain,
    loadWorkspaces,
    selectProjectByCode,
    currentProjectId,
    clearCurrentProject,
    reset,
  }
})
