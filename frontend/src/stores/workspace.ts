import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { http, setActiveProjectId } from '../api/client'
import type { WorkspaceProject, WorkspaceTree } from '../types'

const LAST_PROJECT_KEY = 'billing_qa_last_project'

export const useWorkspaceStore = defineStore('workspace', () => {
  const domains = ref<WorkspaceTree['domains']>([])
  const currentProject = ref<WorkspaceProject | null>(null)
  const loaded = ref(false)
  const loading = ref(false)

  const projects = computed<WorkspaceProject[]>(() =>
    domains.value.flatMap((group) => group.projects),
  )
  const currentRole = computed(() => currentProject.value?.role ?? null)
  // 权限完全来自后端 /workspaces/my 的真实计算结果，前端不再维护硬编码角色表。
  const projectPermissions = computed<Set<string>>(
    () => new Set(currentProject.value?.permissions ?? []),
  )

  function can(code: string): boolean {
    return projectPermissions.value.has(code)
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
    projectPermissions,
    loaded,
    loading,
    can,
    loadWorkspaces,
    selectProjectByCode,
    currentProjectId,
    reset,
  }
})
