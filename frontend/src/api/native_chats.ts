import { request } from './client'
import type { ApiSchemas } from './generated'

export type SourceKind = 'ide' | 'codex' | 'opencode'
export type SourceFilter = 'all' | SourceKind
export type SessionKind = 'main' | 'branch' | 'service'

export type UnifiedProjectList = ApiSchemas['UnifiedProjectList']
export type UnifiedProjectItem = ApiSchemas['UnifiedProjectItem']
export type UnifiedProjectSource = ApiSchemas['UnifiedProjectSource']
export type ProfileProjectPage = ApiSchemas['ProfileProjectPage']
export type ProfileProjectItem = ApiSchemas['ProfileProjectItem']
export type NativeSessionPage = ApiSchemas['NativeSessionPage']
export type NativeSessionItem = ApiSchemas['NativeSessionItem']
export type NativeMessagePage = ApiSchemas['NativeMessagePage']
export type NativeMessageItem = ApiSchemas['NativeMessageItem']
export type NativeMessagePart = ApiSchemas['NativeMessagePart']
export type NativeTurnRecord = ApiSchemas['NativeTurnRecord']
export type CreateNativeSessionRequest =
  ApiSchemas['CreateNativeSessionRequest']
export type SendNativeTurnRequest = ApiSchemas['SendNativeTurnRequest']
export type InspectWorkspaceRequest = ApiSchemas['InspectWorkspaceRequest']
export type WorkspaceInspection = ApiSchemas['WorkspaceInspection']
export type WorkspaceComparison = ApiSchemas['WorkspaceComparison']
export type WorkspaceInspectionResponse =
  ApiSchemas['WorkspaceInspectionResponse']

export interface UnifiedProjectsQuery {
  sourceFilter?: SourceFilter
  profileId?: string | null
  includeHidden?: boolean
}

export interface UnifiedSessionsQuery {
  sourceFilter?: SourceFilter
  profileId?: string | null
  localProjectId?: string | null
  cwd?: string | null
  archived?: boolean
  sessionKind?: SessionKind | null
  cursor?: string | null
  limit?: number
}

export interface ProfileProjectsQuery {
  cursor?: string | null
  limit?: number
  includeHidden?: boolean
}

export interface ProfileSessionsQuery {
  projectId?: string | null
  cwd?: string | null
  archived?: boolean
  sessionKind?: SessionKind | null
  cursor?: string | null
  limit?: number
}

export interface SessionMessagesQuery {
  cursor?: string | null
  limit?: number
}

function withSignal(signal?: AbortSignal): RequestInit {
  return signal ? { signal } : {}
}

export const nativeChatsApi = {
  listUnifiedProjects(
    query: UnifiedProjectsQuery = {},
    signal?: AbortSignal,
  ): Promise<UnifiedProjectList> {
    const params = new URLSearchParams()
    if (query.sourceFilter) params.set('source_filter', query.sourceFilter)
    if (query.profileId) params.set('profile_id', query.profileId)
    if (query.includeHidden) params.set('include_hidden', 'true')
    const search = params.toString()
    return request<UnifiedProjectList>(
      `/catalog/projects${search ? `?${search}` : ''}`,
      withSignal(signal),
    )
  },

  listUnifiedSessions(
    query: UnifiedSessionsQuery = {},
    signal?: AbortSignal,
  ): Promise<NativeSessionPage> {
    const params = new URLSearchParams()
    if (query.sourceFilter) params.set('source_filter', query.sourceFilter)
    if (query.profileId) params.set('profile_id', query.profileId)
    if (query.localProjectId)
      params.set('local_project_id', query.localProjectId)
    if (query.cwd) params.set('cwd', query.cwd)
    if (query.archived) params.set('archived', 'true')
    if (query.sessionKind) params.set('session_kind', query.sessionKind)
    if (query.cursor) params.set('cursor', query.cursor)
    if (query.limit !== undefined) params.set('limit', String(query.limit))
    const search = params.toString()
    return request<NativeSessionPage>(
      `/catalog/sessions${search ? `?${search}` : ''}`,
      withSignal(signal),
    )
  },

  listProfileProjects(
    profileId: string,
    query: ProfileProjectsQuery = {},
    signal?: AbortSignal,
  ): Promise<ProfileProjectPage> {
    const params = new URLSearchParams()
    if (query.cursor) params.set('cursor', query.cursor)
    if (query.limit !== undefined) params.set('limit', String(query.limit))
    if (query.includeHidden) params.set('include_hidden', 'true')
    const search = params.toString()
    return request<ProfileProjectPage>(
      `/harness_profiles/${encodeURIComponent(profileId)}/projects${search ? `?${search}` : ''}`,
      withSignal(signal),
    )
  },

  listProfileSessions(
    profileId: string,
    query: ProfileSessionsQuery = {},
    signal?: AbortSignal,
  ): Promise<NativeSessionPage> {
    const params = new URLSearchParams()
    if (query.projectId) params.set('project_id', query.projectId)
    if (query.cwd) params.set('cwd', query.cwd)
    if (query.archived) params.set('archived', 'true')
    if (query.sessionKind) params.set('session_kind', query.sessionKind)
    if (query.cursor) params.set('cursor', query.cursor)
    if (query.limit !== undefined) params.set('limit', String(query.limit))
    const search = params.toString()
    return request<NativeSessionPage>(
      `/harness_profiles/${encodeURIComponent(profileId)}/sessions${search ? `?${search}` : ''}`,
      withSignal(signal),
    )
  },

  listSessionMessages(
    profileId: string,
    sessionId: string,
    query: SessionMessagesQuery = {},
    signal?: AbortSignal,
  ): Promise<NativeMessagePage> {
    const params = new URLSearchParams()
    if (query.cursor) params.set('cursor', query.cursor)
    if (query.limit !== undefined) params.set('limit', String(query.limit))
    const search = params.toString()
    return request<NativeMessagePage>(
      `/harness_profiles/${encodeURIComponent(profileId)}/sessions/${encodeURIComponent(sessionId)}/messages${search ? `?${search}` : ''}`,
      withSignal(signal),
    )
  },

  createSession(
    profileId: string,
    body: CreateNativeSessionRequest,
    csrf: string,
  ): Promise<NativeSessionItem> {
    return request<NativeSessionItem>(
      `/harness_profiles/${encodeURIComponent(profileId)}/sessions`,
      { method: 'POST', body: JSON.stringify(body) },
      csrf,
    )
  },

  sendTurn(
    profileId: string,
    sessionId: string,
    body: SendNativeTurnRequest,
    csrf: string,
  ): Promise<NativeTurnRecord> {
    return request<NativeTurnRecord>(
      `/harness_profiles/${encodeURIComponent(profileId)}/sessions/${encodeURIComponent(sessionId)}/turns`,
      { method: 'POST', body: JSON.stringify(body) },
      csrf,
    )
  },

  getTurn(
    profileId: string,
    sessionId: string,
    turnId: string,
    signal?: AbortSignal,
  ): Promise<NativeTurnRecord> {
    return request<NativeTurnRecord>(
      `/harness_profiles/${encodeURIComponent(profileId)}/sessions/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(turnId)}`,
      withSignal(signal),
    )
  },

  inspectWorkspace(
    body: InspectWorkspaceRequest,
    csrf: string,
    signal?: AbortSignal,
  ): Promise<WorkspaceInspectionResponse> {
    return request<WorkspaceInspectionResponse>(
      '/catalog/inspect_workspace',
      { method: 'POST', body: JSON.stringify(body), ...withSignal(signal) },
      csrf,
    )
  },
}
