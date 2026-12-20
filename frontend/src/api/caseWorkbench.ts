import { http } from './client'
import type {
  CaseBatchFieldsPayload,
  CaseBatchFieldsResult,
  CaseFacets,
  CaseFieldDefinition,
  CaseFieldDefinitionPayload,
  CaseSavedView,
  CaseSavedViewPayload,
  MultiTurnPreset,
} from '../types'

const BASE = '/cases'

export const caseWorkbenchApi = {
  multiTurnPresets: () => http.get<MultiTurnPreset[]>(`${BASE}/multi-turn-presets`),

  facets: (facetField: string, execEnvId?: number | null) =>
    http.get<CaseFacets>(`${BASE}/facets`, {
      facet_field: facetField,
      ...(execEnvId && execEnvId > 0 ? { exec_env_id: execEnvId } : {}),
    }),

  fields: () => http.get<CaseFieldDefinition[]>(`${BASE}/fields`),
  createField: (payload: CaseFieldDefinitionPayload) =>
    http.post<CaseFieldDefinition>(`${BASE}/fields`, payload),
  updateField: (id: number, payload: Partial<CaseFieldDefinitionPayload>) =>
    http.put<CaseFieldDefinition>(`${BASE}/fields/${id}`, payload),
  deleteField: (id: number) =>
    http.delete<{ id: number; deleted: boolean }>(`${BASE}/fields/${id}`),

  views: () => http.get<CaseSavedView[]>(`${BASE}/views`),
  createView: (payload: CaseSavedViewPayload) =>
    http.post<CaseSavedView>(`${BASE}/views`, payload),
  updateView: (id: number, payload: Partial<CaseSavedViewPayload>) =>
    http.put<CaseSavedView>(`${BASE}/views/${id}`, payload),
  deleteView: (id: number) =>
    http.delete<{ id: number; deleted: boolean }>(`${BASE}/views/${id}`),
  copyView: (id: number) => http.post<CaseSavedView>(`${BASE}/views/${id}/copy`),
  exportView: (id: number) =>
    http.get<{ schema_version: string; payload: Record<string, unknown> }>(
      `${BASE}/views/${id}/export`,
    ),
  importView: (payload: Record<string, unknown>, scope?: 'PERSONAL' | 'TEAM') =>
    http.post<CaseSavedView>(`${BASE}/views/import`, { payload }, scope ? { scope } : undefined),
  defaultView: () =>
    http.get<{ view_id: number | null; view?: CaseSavedView }>(`${BASE}/views/default`),
  setDefaultView: (viewId: number | null) =>
    http.put<{ view_id: number | null }>(`${BASE}/views/default`, { view_id: viewId }),

  batchFields: (payload: CaseBatchFieldsPayload) =>
    http.post<CaseBatchFieldsResult>(`${BASE}/batch-fields`, payload),
}
