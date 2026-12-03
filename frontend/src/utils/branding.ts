import type { WorkspaceProject, WorkspaceTree } from '../types'

export const APP_NAME = 'Agent 评测'
export const APP_SUBTITLE = 'AGENT EVALUATION PLATFORM'
export const APP_DESCRIPTION =
  '面向 Agent 的自动化回归与质量评测工作台：用例版本快照、静态/动态多轮模拟、规则校验、混合裁决与全链路 Trace。'

export type WorkspaceDomains = WorkspaceTree['domains']

export function findAgentName(
  domains: WorkspaceDomains,
  project: WorkspaceProject | null | undefined,
): string | null {
  if (!project) return null
  const group = domains.find((item) => item.domain.id === project.domain_id)
  return group?.domain.name ?? null
}

export function buildDocumentTitle(
  pageTitle: string,
  domains: WorkspaceDomains,
  project: WorkspaceProject | null | undefined,
): string {
  const agent = findAgentName(domains, project)
  if (!project) return `${pageTitle} · ${APP_NAME}`
  return `${pageTitle} · ${agent ?? project.name} · ${project.stage} · ${APP_NAME}`
}
