import { http } from './client'
import type {
  CaseCategory,
  CaseFieldDefinition,
  CaseFieldDefinitionPayload,
  CaseSavedView,
  CaseSavedViewPayload,
} from '../types'

const BASE = '/cases'

export const caseWorkbenchApi = {
  categories: () => http.get<CaseCategory[]>(`${BASE}/categories`),
  createCategory: (payload: { name: string; parent_id?: number | null; color?: string | null; sort_order?: number | null }) =>
    http.post<CaseCategory>(`${BASE}/categories`, payload),
  updateCategory: (id: number, payload: { name?: string; color?: string | null; sort_order?: number | null }) =>
    http.patch<CaseCategory>(`${BASE}/categories/${id}`, payload),
  moveCategory: (id: number, targetParentId: number | null) =>
    http.post<CaseCategory>(`${BASE}/categories/${id}/move`, { target_parent_id: targetParentId }),
  deleteCategory: (
    id: number,
    payload: { strategy?: 'uncategorize' | 'move_parent' | 'move_target'; target_category_id?: number | null },
  ) => http.delete<{ id: number; moved_cases: number; moved_children: number }>(`${BASE}/categories/${id}`, payload),
  batchCategorize: (payload: { case_ids: number[]; category_id: number | null }) =>
    http.post<{ moved: number; category_id: number | null }>(`${BASE}/batch-categorize`, payload),

  fields: () => http.get<CaseFieldDefinition[]>(`${BASE}/fields`),
  createField: (payload: CaseFieldDefinitionPayload) =>
    http.post<CaseFieldDefinition>(`${BASE}/fields`, payload),
  updateField: (id: number, payload: Partial<CaseFieldDefinitionPayload>) =>
    http.put<CaseFieldDefinition>(`${BASE}/fields/${id}`, payload),
  deleteField: (id: number) => http.delete<{ id: number; deleted: boolean }>(`${BASE}/fields/${id}`),

  views: () => http.get<CaseSavedView[]>(`${BASE}/views`),
  createView: (payload: CaseSavedViewPayload) => http.post<CaseSavedView>(`${BASE}/views`, payload),
  updateView: (id: number, payload: Partial<CaseSavedViewPayload>) =>
    http.put<CaseSavedView>(`${BASE}/views/${id}`, payload),
  deleteView: (id: number) => http.delete<{ id: number; deleted: boolean }>(`${BASE}/views/${id}`),
  copyView: (id: number) => http.post<CaseSavedView>(`${BASE}/views/${id}/copy`),
  exportView: (id: number) =>
    http.get<{ schema_version: string; payload: Record<string, unknown> }>(`${BASE}/views/${id}/export`),
  importView: (payload: Record<string, unknown>, scope?: 'PERSONAL' | 'TEAM') =>
    http.post<CaseSavedView>(`${BASE}/views/import`, { payload }, scope ? { scope } : undefined),
  defaultView: () =>
    http.get<{ view_id: number | null; view?: CaseSavedView }>(`${BASE}/views/default`),
  setDefaultView: (viewId: number | null) =>
    http.put<{ view_id: number | null }>(`${BASE}/views/default`, { view_id: viewId }),
}