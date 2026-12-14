import { queryOptions } from '@tanstack/react-query'
import { request } from './client'
import type { ApiSchemas } from './generated'

export type HarnessKind = 'codex' | 'opencode' | 'antigravity'
export type SourceKind = 'ide' | HarnessKind
export type SourceFilter = 'all' | SourceKind
export type SessionKind = 'main' | 'branch' | 'service'

export const HARNESS_KIND_LABELS: Record<HarnessKind, string> = {
  codex: 'Codex',
  opencode: 'OpenCode',
  antigravity: 'Antigravity',
}

export function isHarnessSourceKind(value: string): value is HarnessKind {
  return value === 'codex' || value === 'opencode' || value === 'antigravity'
}

export function isSourceKind(value: string): value is SourceKind {
  return value === 'ide' || isHarnessSourceKind(value)
}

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
export type ResolveNativePermissionRequest =
  ApiSchemas['ResolveNativePermissionRequest']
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

  listNativeTurns(
    profileId: string,
    sessionId: string,
    signal?: AbortSignal,
  ): Promise<NativeTurnRecord[]> {
    return request<NativeTurnRecord[]>(
      `/harness_profiles/${encodeURIComponent(profileId)}/sessions/${encodeURIComponent(sessionId)}/turns`,
      withSignal(signal),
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

  resolveNativeTurnPermission(
    profileId: string,
    sessionId: string,
    turnId: string,
    requestId: string,
    body: ResolveNativePermissionRequest,
    csrf: string,
    signal?: AbortSignal,
  ): Promise<NativeTurnRecord> {
    return request<NativeTurnRecord>(
      `/harness_profiles/${encodeURIComponent(profileId)}/sessions/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(turnId)}/permissions/${encodeURIComponent(requestId)}`,
      { method: 'POST', body: JSON.stringify(body), ...withSignal(signal) },
      csrf,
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

export function listNativeTurns(
  profileId: string,
  sessionId: string,
  signal?: AbortSignal,
): Promise<NativeTurnRecord[]> {
  return nativeChatsApi.listNativeTurns(profileId, sessionId, signal)
}

export function resolveNativeTurnPermission(
  profileId: string,
  sessionId: string,
  turnId: string,
  requestId: string,
  body: ResolveNativePermissionRequest,
  csrf: string,
  signal?: AbortSignal,
): Promise<NativeTurnRecord> {
  return nativeChatsApi.resolveNativeTurnPermission(
    profileId,
    sessionId,
    turnId,
    requestId,
    body,
    csrf,
    signal,
  )
}

export function isNativeTurnActive(status: string | undefined): boolean {
  if (!status) return false
  return [
    'accepted',
    'queued',
    'pending',
    'running',
    'in_progress',
    'started',
    'waiting_permission',
  ].includes(status.toLowerCase())
}

export function hasPendingNativePermissions(
  turn: NativeTurnRecord | null | undefined,
): boolean {
  return Boolean(
    turn?.pending_permissions && turn.pending_permissions.length > 0,
  )
}

export function isNativeTurnRecoverableOrActive(
  turn: NativeTurnRecord | null | undefined,
): boolean {
  if (!turn) return false
  return isNativeTurnActive(turn.status) || hasPendingNativePermissions(turn)
}

export function selectRecoveredNativeTurn(
  turns: NativeTurnRecord[] | undefined,
  profileId: string,
  sessionId: string,
): NativeTurnRecord | null {
  if (!turns || turns.length === 0) return null
  for (const turn of turns) {
    if (turn.profile_id !== profileId || turn.session_id !== sessionId) {
      continue
    }
    if (isNativeTurnRecoverableOrActive(turn)) {
      return turn
    }
  }
  return null
}

export function selectEffectiveNativeTurn(
  scopedActiveTurn: NativeTurnRecord | null,
  recoveredActiveTurn: NativeTurnRecord | null,
): NativeTurnRecord | null {
  if (
    scopedActiveTurn &&
    (isNativeTurnRecoverableOrActive(scopedActiveTurn) ||
      !recoveredActiveTurn ||
      recoveredActiveTurn.turn_id === scopedActiveTurn.turn_id)
  ) {
    return scopedActiveTurn
  }
  return recoveredActiveTurn
}

export function upsertNativeTurn(
  turns: NativeTurnRecord[] | undefined,
  turn: NativeTurnRecord,
): NativeTurnRecord[] {
  if (!turns || turns.length === 0) return [turn]
  const index = turns.findIndex((item) => item.turn_id === turn.turn_id)
  if (index === -1) return [turn, ...turns]
  const next = turns.slice()
  next[index] = turn
  return next
}

export function nativeTurnsQueryOptions(profileId: string, sessionId: string) {
  return queryOptions({
    queryKey: ['native_turns', profileId, sessionId] as const,
    queryFn: ({ signal }) =>
      nativeChatsApi.listNativeTurns(profileId, sessionId, signal),
    enabled: Boolean(profileId && sessionId),
    staleTime: 0,
    refetchOnMount: 'always' as const,
  })
}

export function nativeTurnPollQueryOptions(
  profileId: string,
  sessionId: string,
  effectiveActiveTurn: NativeTurnRecord | null,
) {
  return queryOptions({
    queryKey: [
      'native-turn',
      profileId,
      sessionId,
      effectiveActiveTurn?.turn_id ?? '',
    ] as const,
    queryFn: ({ signal }) =>
      nativeChatsApi.getTurn(
        profileId,
        sessionId,
        effectiveActiveTurn!.turn_id,
        signal,
      ),
    enabled: Boolean(
      effectiveActiveTurn &&
      isNativeTurnRecoverableOrActive(effectiveActiveTurn),
    ),
    refetchInterval: (query) => {
      const latestTurn = query.state.data ?? effectiveActiveTurn
      return isNativeTurnRecoverableOrActive(latestTurn) ? 1500 : false
    },
  })
}
