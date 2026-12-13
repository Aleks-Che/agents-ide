import { request } from './client'
import type { ApiSchemas } from './generated'

export type ActivityStatus = ApiSchemas['ActivityStatus']
export type SidebarActivity = ApiSchemas['SidebarActivity']
export type AttentionItem = ApiSchemas['AttentionItem']

export function getSidebarActivity(): Promise<SidebarActivity> {
  return request<SidebarActivity>('/sidebar/activity')
}

export function getAttentionItems(): Promise<AttentionItem[]> {
  return request<AttentionItem[]>('/sidebar/attention')
}
