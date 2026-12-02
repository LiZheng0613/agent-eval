import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { http } from '../api/client'
import type { WorkspaceProject, WorkspaceTree } from '../types'

const LAST_PROJECT_KEY = 'billing_qa_last_project'
const CURRENT_PROJECT_ID_KEY = 'billing_qa_current_project_id'

const READ_PERMS = [
  'dashboard:read',
  'case:read',
  'task:read',
  'execution:read',
  'prompt:read',
  'environment:read',
  'model:read',
  'capability:read',
  'caliber:read',
  'candidate:read',
  'stats:read',
  'maintenance:read',
  'project:read',
]
const RUNNER_PERMS = [
  ...READ_PERMS,
  'case:create',
  'case:update',
  'case:import',
  'case:export',
  'case:debug',
  'task:create',
  'task:stop',
  'task:export',
  'execution:retry',
  'execution:export',
  'execution:annotate',
  'prompt:write',
  'environment:write',
  'capability:execute',
  'candidate:triage',
  'candidate:promote',
  'case_flow:pull',
  'case_flow:promote_submit',
  'project:tokens:manage',
]
const MAINTAINER_PERMS = [
  ...RUNNER_PERMS,
  'case:review',
  'case:freeze',
  'case:rollback',
  'prompt:rollback',
  'environment:secret_read',
  'model:secret_read',
  'capability:write',
  'caliber:write',
  'maintenance:write',
  'env:manage_shared',
  'case_flow:promote_approve',
  'case:tier_golden',
]
const OWNER_PERMS = [...MAINTAINER_PERMS, 'project:manage', 'project:members:manage']

const ROLE_PERMS: Record<string, string[]> = {
  PROJECT_VIEWER: READ_PERMS,
  PROJECT_RUNNER: RUNNER_PERMS,
  PROJECT_MAINTAINER: MAINTAINER_PERMS,
  PROJECT_OWNER: OWNER_PERMS,
}

export const useWorkspaceStore = defineStore('workspace', () => {
  const domains = ref<WorkspaceTree['domains']>([])
  const currentProject = ref<WorkspaceProject | null>(null)
  const loaded = ref(false)
  const loading = ref(false)

  const projects = computed<WorkspaceProject[]>(() =>
    domains.value.flatMap((group) => group.projects),
  )
  const currentRole = computed(() => currentProject.value?.role ?? null)
  const projectPermissions = computed<Set<string>>(() => {
    const role = currentRole.value
    if (!role) return new Set<string>()
    return new Set(ROLE_PERMS[role] ?? [])
  })

  function can(code: string): boolean {
    return projectPermissions.value.has(code)
  }

  function restoreLastProjectCode(): string {
    return localStorage.getItem(LAST_PROJECT_KEY) ?? ''
  }

  function applyProject(project: WorkspaceProject): void {
    currentProject.value = project
    localStorage.setItem(LAST_PROJECT_KEY, project.code)
    localStorage.setItem(CURRENT_PROJECT_ID_KEY, String(project.id))
  }

  async function loadWorkspaces(): Promise<void> {
    loading.value = true
    try {
      const data = await http.get<WorkspaceTree>('/workspaces/my')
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
      else {
        currentProject.value = null
        localStorage.removeItem(CURRENT_PROJECT_ID_KEY)
      }
    } finally {
      loading.value = false
    }
  }

  function selectProjectByCode(code: string): boolean {
    const project = projects.value.find((item) => item.code === code)
    if (!project) return false
    if (currentProject.value?.id !== project.id) {
      applyProject(project)
      window.dispatchEvent(new CustomEvent('workspace:changed', { detail: project.id }))
    }
    return true
  }

  function currentProjectId(): number | undefined {
    if (currentProject.value) return currentProject.value.id
    const raw = localStorage.getItem(CURRENT_PROJECT_ID_KEY)
    return raw ? Number(raw) : undefined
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
  }
})
