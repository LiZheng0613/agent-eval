import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { http, setActiveProjectId } from '../api/client'
import type { WorkspaceDomainGroup, WorkspaceProject, WorkspaceTree } from '../types'

const LAST_PROJECT_KEY = 'billing_qa_last_project'

export const useWorkspaceStore = defineStore('workspace', () => {
  const domains = ref<WorkspaceTree['domains']>([])
  const currentProject = ref<WorkspaceProject | null>(null)
  const loaded = ref(false)
  const loading = ref(false)
  const hasDomainRole = ref(false)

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

  function canDomain(code: string): boolean {
    return currentDomainPermissions.value.has(code)
  }

  function restoreLastProjectCode(): string {
    return localStorage.getItem(LAST_PROJECT_KEY) ?? ''
  }

  function applyProject(project: WorkspaceProject): void {
    currentProject.value = project
    localStorage.setItem(LAST_PROJECT_KEY, project.code)
    setActiveProjectId(project.id)
    window.dispatchEvent(new CustomEvent('workspace:changed', { detail: project.id }))
  }

  async function loadWorkspaces(includeInactive = false): Promise<void> {
    loading.value = true
    try {
      const data = await http.get<WorkspaceTree>('/workspaces/my', {
        include_inactive: includeInactive,
      })
      domains.value = data.domains
      hasDomainRole.value = Boolean(data.has_domain_role)
      loaded.value = true
      const last = restoreLastProjectCode()
      const currentId = data.current_project_id
      const target =
        projects.value.find((item) => item.code === last) ??
        projects.value.find((item) => item.id === currentId) ??
        projects.value[0] ??
        null
      if (target) applyProject(target)
      else reset()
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
    can,
    canDomain,
    loadWorkspaces,
    selectProjectByCode,
    currentProjectId,
    reset,
  }
})
