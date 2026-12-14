import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import type { ApiSchemas } from '../../api/generated'
import {
  isSourceKind,
  nativeChatsApi,
  type NativeSessionPage,
  type SourceKind,
  type WorkspaceInspectionResponse,
} from '../../api/native_chats'
import { chatsApi, describeError } from '../../api/projects'
import {
  connectionsApi,
  harnessApi,
  type ProviderConnection,
} from '../../api/settings'
import {
  ACTIVE_TRANSFER_STATES,
  CONFLICT_RESOLUTION_LABELS,
  SOURCE_KIND_LABELS,
  TRANSFER_ARCHIVE_STATE_LABELS,
  TRANSFER_ITEM_STATE_LABELS,
  TRANSFER_JOB_STATE_LABELS,
  TRANSFER_MODE_LABELS,
  TRANSFER_OPERATION_LABELS,
  formatTransferTimestamp,
  transfersApi,
  type ConflictResolution,
  type HarnessCapabilityReport,
  type SavedSnapshotResponse,
  type SecretFinding,
  type TranscriptRedaction,
  type TransferActionRequest,
  type TransferItemDetail,
  type TransferJobDetail,
  type TransferMode,
  type TransferOperation,
  type TransferPreviewItem,
  type TransferPreviewRequest,
  type TransferPreviewResponse,
  type TransferSummaryResponse,
} from '../../api/transfers'
import { Modal } from '../../app/Modal'
import { shortHash } from '../../app/format'
import { useCsrfToken } from '../../app/session'

export type TransferOperationType = TransferOperation

export interface TransferSourceOption {
  sourceKind: SourceKind
  profileId: string | null
  label: string
  projectId?: string | null
  bindingId?: string | null
  cwd?: string | null
}

export interface TransferTargetLink {
  kind: SourceKind
  profileId: string | null
  sessionId: string | null
  cwd: string | null
}

export interface TransferWizardRequest {
  initialOperation: TransferOperationType
  sourceKind: SourceKind | 'all'
  sourceProfileId?: string | null
  sourceProjectId?: string | null
  sourceCwd?: string | null
  availableSources?: TransferSourceOption[]
  selectedSessionIds?: string[]
  existingJobId?: string | null
}

export interface TransferWizardModalProps extends TransferWizardRequest {
  open: boolean
  onClose: () => void
  harnesses: ApiSchemas['HarnessProfile'][]
  onOpenTarget?: (target: TransferTargetLink) => void
  onCompleted?: (job: TransferJobDetail) => void
}

interface TargetOption {
  key: string
  kind: SourceKind
  profileId: string | null
  label: string
}

export interface CustomRedactionDraft {
  enabled: boolean
  replacementText: string
}

export interface ProjectSessionOption {
  id: string
  title: string
}

const DEFAULT_REDACTION_PLACEHOLDER = '[СКРЫТО]'

export const REDACTION_NOT_APPLIED_ERROR =
  'Не удалось применить выбранную маскировку секретов. Пересчитайте предпросмотр или проверьте настройки скрытия.'

function customRedactionKey(item: TranscriptRedaction): string {
  if (item.finding_id) return `fid:${item.finding_id}`
  return `span:${item.message_ordinal}:${item.part_index ?? 0}:${item.start ?? ''}:${item.end ?? ''}`
}

// eslint-disable-next-line react-refresh/only-export-components
export function mergeRedactionFindingIds(
  base: Record<string, string[]>,
  extra: Record<string, string[]>,
): Record<string, string[]> {
  const result: Record<string, string[]> = {}
  const keys = new Set([...Object.keys(base), ...Object.keys(extra)])
  for (const sid of keys) {
    const merged = [...new Set([...(base[sid] ?? []), ...(extra[sid] ?? [])])]
    if (merged.length > 0) {
      result[sid] = merged.sort()
    }
  }
  return result
}

// eslint-disable-next-line react-refresh/only-export-components
export function mergeCustomRedactions(
  base: Record<string, TranscriptRedaction[]>,
  extra: Record<string, TranscriptRedaction[]>,
): Record<string, TranscriptRedaction[]> {
  const result: Record<string, TranscriptRedaction[]> = {}
  const keys = new Set([...Object.keys(base), ...Object.keys(extra)])
  for (const sid of keys) {
    const byKey = new Map<string, TranscriptRedaction>()
    for (const item of base[sid] ?? []) {
      byKey.set(customRedactionKey(item), item)
    }
    for (const item of extra[sid] ?? []) {
      byKey.set(customRedactionKey(item), item)
    }
    if (byKey.size > 0) {
      result[sid] = [...byKey.entries()]
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([, value]) => value)
    }
  }
  return result
}

// eslint-disable-next-line react-refresh/only-export-components
export function computePendingRedactions(
  appliedFindingIds: Record<string, string[]>,
  appliedCustomRedactions: Record<string, TranscriptRedaction[]>,
  drafts: Record<string, Record<string, CustomRedactionDraft>>,
  preview: TransferPreviewResponse | null,
): {
  findingIds: Record<string, string[]>
  customRedactions: Record<string, TranscriptRedaction[]>
} {
  const extraFindingIds: Record<string, string[]> = {}
  const extraCustom: Record<string, TranscriptRedaction[]> = {}

  if (preview) {
    for (const item of preview.items ?? []) {
      const sid = item.source_session_id
      const itemDrafts = drafts[sid]
      if (!itemDrafts) continue
      const ids: string[] = []
      const custom: TranscriptRedaction[] = []
      for (const finding of item.secret_findings ?? []) {
        const draft = itemDrafts[finding.finding_id]
        if (!draft?.enabled) continue
        const trimmedReplacement = draft.replacementText.trim()
        if (
          trimmedReplacement &&
          trimmedReplacement !== DEFAULT_REDACTION_PLACEHOLDER
        ) {
          custom.push({
            finding_id: finding.finding_id,
            message_ordinal: finding.message_ordinal,
            part_index: finding.part_index,
            start: finding.start,
            end: finding.end,
            replacement_text: trimmedReplacement,
          })
        } else {
          ids.push(finding.finding_id)
        }
      }
      if (ids.length > 0) extraFindingIds[sid] = ids
      if (custom.length > 0) extraCustom[sid] = custom
    }
  }

  return {
    findingIds: mergeRedactionFindingIds(appliedFindingIds, extraFindingIds),
    customRedactions: mergeCustomRedactions(
      appliedCustomRedactions,
      extraCustom,
    ),
  }
}

function canonicalizeFindingIds(map: Record<string, string[]>): string {
  const entries = Object.keys(map)
    .sort()
    .map((sid) => [sid, [...new Set(map[sid])].sort()] as const)
    .filter(([, ids]) => ids.length > 0)
  return JSON.stringify(entries)
}

function canonicalizeCustomRedactions(
  map: Record<string, TranscriptRedaction[]>,
): string {
  const entries = Object.keys(map)
    .sort()
    .map((sid) => {
      const items = [...(map[sid] ?? [])]
        .sort((a, b) =>
          customRedactionKey(a).localeCompare(customRedactionKey(b)),
        )
        .map((r) => ({
          finding_id: r.finding_id ?? null,
          message_ordinal: r.message_ordinal,
          part_index: r.part_index ?? 0,
          start: r.start ?? null,
          end: r.end ?? null,
          replacement_text: r.replacement_text ?? '',
        }))
      return [sid, items] as const
    })
    .filter(([, items]) => items.length > 0)
  return JSON.stringify(entries)
}

// eslint-disable-next-line react-refresh/only-export-components
export function hasPendingRedactionChanges(
  appliedFindingIds: Record<string, string[]>,
  appliedCustomRedactions: Record<string, TranscriptRedaction[]>,
  pendingFindingIds: Record<string, string[]>,
  pendingCustomRedactions: Record<string, TranscriptRedaction[]>,
): boolean {
  return (
    canonicalizeFindingIds(appliedFindingIds) !==
      canonicalizeFindingIds(pendingFindingIds) ||
    canonicalizeCustomRedactions(appliedCustomRedactions) !==
      canonicalizeCustomRedactions(pendingCustomRedactions)
  )
}

// eslint-disable-next-line react-refresh/only-export-components
export function previewHasRedactionNotApplied(
  preview: TransferPreviewResponse,
): boolean {
  return (preview.block_reasons ?? []).some(
    (reason) =>
      reason === 'redaction_not_applied' ||
      reason.startsWith('redaction_not_applied:') ||
      reason.includes('redaction_not_applied:'),
  )
}

// eslint-disable-next-line react-refresh/only-export-components
export function findUnappliedRequestedRedactions(
  response: TransferPreviewResponse,
  sentFindingIds: Record<string, string[]>,
  sentCustomRedactions: Record<string, TranscriptRedaction[]>,
): {
  unredactedBySession: Record<string, string[]>
  hasBlockedRedactionReason: boolean
  failed: boolean
} {
  const unredactedBySession: Record<string, string[]> = {}
  const itemsBySid = new Map<string, TransferPreviewItem>()
  for (const item of response.items ?? []) {
    itemsBySid.set(item.source_session_id, item)
  }

  const allSessionIds = new Set([
    ...Object.keys(sentFindingIds),
    ...Object.keys(sentCustomRedactions),
  ])
  for (const sid of allSessionIds) {
    const requested = new Set<string>(sentFindingIds[sid] ?? [])
    for (const custom of sentCustomRedactions[sid] ?? []) {
      if (custom.finding_id) {
        requested.add(custom.finding_id)
      }
    }
    if (requested.size === 0) continue
    const returnedFindings = itemsBySid.get(sid)?.secret_findings ?? []
    const stillPresent = returnedFindings
      .map((finding) => finding.finding_id)
      .filter((findingId) => requested.has(findingId))
    if (stillPresent.length > 0) {
      unredactedBySession[sid] = [...new Set(stillPresent)].sort()
    }
  }

  const hasBlockedRedactionReason = previewHasRedactionNotApplied(response)
  const failed =
    Object.keys(unredactedBySession).length > 0 || hasBlockedRedactionReason

  return {
    unredactedBySession,
    hasBlockedRedactionReason,
    failed,
  }
}

// eslint-disable-next-line react-refresh/only-export-components
export function computeRedactAllPayload(
  preview: TransferPreviewResponse,
  appliedFindingIds: Record<string, string[]>,
  appliedCustomRedactions: Record<string, TranscriptRedaction[]>,
  pendingFindingIds: Record<string, string[]>,
  pendingCustomRedactions: Record<string, TranscriptRedaction[]>,
): {
  findingIds: Record<string, string[]>
  customRedactions: Record<string, TranscriptRedaction[]>
} {
  const mergedCustom = mergeCustomRedactions(
    appliedCustomRedactions,
    pendingCustomRedactions,
  )
  const extraIds: Record<string, string[]> = {}
  for (const item of preview.items ?? []) {
    const sid = item.source_session_id
    const customFindingIds = new Set(
      (mergedCustom[sid] ?? [])
        .map((r) => r.finding_id)
        .filter((id): id is string => Boolean(id)),
    )
    const ids = (item.secret_findings ?? [])
      .map((f) => f.finding_id)
      .filter((fid) => !customFindingIds.has(fid))
    if (ids.length > 0) extraIds[sid] = ids
  }
  const mergedIds = mergeRedactionFindingIds(
    mergeRedactionFindingIds(appliedFindingIds, pendingFindingIds),
    extraIds,
  )
  return {
    findingIds: mergedIds,
    customRedactions: mergedCustom,
  }
}

// eslint-disable-next-line react-refresh/only-export-components
export function resolveEffectiveSource({
  sourceKind,
  sourceProfileId,
  sourceProjectId,
  sourceCwd,
  availableSources,
  selectedSourceKey,
}: {
  sourceKind: SourceKind | 'all'
  sourceProfileId: string | null
  sourceProjectId: string | null
  sourceCwd: string | null
  availableSources: TransferSourceOption[]
  selectedSourceKey: string
}): {
  kind: SourceKind | null
  profileId: string | null
  option: TransferSourceOption | null
  projectId: string | null
  bindingId: string | null
  cwd: string | null
} {
  let kind: SourceKind | null
  let profileId: string | null
  let option: TransferSourceOption | null

  if (sourceKind !== 'all') {
    kind = sourceKind
    profileId = sourceProfileId
    option =
      availableSources.find(
        (opt) =>
          opt.sourceKind === sourceKind &&
          (opt.profileId ?? null) === (sourceProfileId ?? null),
      ) ?? null
  } else {
    option =
      availableSources.find(
        (opt) =>
          sourceOptionKey(opt.sourceKind, opt.profileId) === selectedSourceKey,
      ) ?? null
    kind = option ? option.sourceKind : null
    profileId = option ? option.profileId : null
  }

  const projectId = option
    ? (option.projectId ?? null)
    : kind !== null && (kind === sourceKind || kind === 'ide')
      ? (sourceProjectId ?? null)
      : null

  return {
    kind,
    profileId,
    option,
    projectId,
    bindingId: option?.bindingId ?? null,
    cwd: option?.cwd ?? sourceCwd ?? null,
  }
}

// eslint-disable-next-line react-refresh/only-export-components
export function hasPendingRootMappingChanges(
  appliedRoots: Record<string, string>,
  currentRoots: Record<string, string>,
): boolean {
  const keys = new Set([
    ...Object.keys(appliedRoots),
    ...Object.keys(currentRoots),
  ])
  for (const sid of keys) {
    if ((appliedRoots[sid] ?? '').trim() !== (currentRoots[sid] ?? '').trim()) {
      return true
    }
  }
  return false
}

// eslint-disable-next-line react-refresh/only-export-components
export function isTransferCapabilitiesVerified(
  report: HarnessCapabilityReport | undefined,
): boolean {
  if (!report) return false
  if (
    report.status === 'untested' ||
    report.status === 'stale' ||
    report.status === 'failed'
  ) {
    return false
  }
  const caps = report.transfer_capabilities ?? {}
  if (report.transfer_verified_at) return true
  return Object.values(caps).some((status) => status === 'verified')
}

// eslint-disable-next-line react-refresh/only-export-components
export function previewHasUnverifiedCapabilityIssue(
  preview: TransferPreviewResponse,
): boolean {
  const hasNonIdeProfile = Boolean(
    (preview.source_kind !== 'ide' && preview.source_profile_id) ||
    (preview.target_kind !== 'ide' && preview.target_profile_id),
  )
  if (!hasNonIdeProfile) return false
  if (preview.available_modes.length === 0) return true
  const reasons = [
    ...(preview.block_reasons ?? []),
    ...Object.values(preview.unavailable_modes ?? {}),
  ]
  return Boolean(
    preview.blocked &&
    reasons.some((reason) =>
      /not_verified|unverified|capability|не проверен/i.test(reason),
    ),
  )
}

// eslint-disable-next-line react-refresh/only-export-components
export async function fetchProjectSessions(
  sourceKind: SourceKind,
  sourceProfileId: string | null,
  sourceProjectId: string | null,
  sourceCwd: string | null,
  signal?: AbortSignal,
): Promise<ProjectSessionOption[]> {
  if (sourceKind === 'ide' && sourceProjectId) {
    const chats = await chatsApi.list({
      projectId: sourceProjectId,
      includeArchived: false,
    })
    return chats
      .filter((chat) => !chat.archived)
      .map((chat) => ({ id: chat.id, title: chat.title || chat.id }))
  }

  const collected: ProjectSessionOption[] = []
  const seenIds = new Set<string>()
  const seenCursors = new Set<string>()
  let cursor: string | null = null

  for (let pageIndex = 0; pageIndex < 50; pageIndex += 1) {
    const page: NativeSessionPage =
      sourceKind !== 'ide' && sourceProfileId
        ? await nativeChatsApi.listProfileSessions(
            sourceProfileId,
            {
              projectId: sourceProjectId,
              cwd: sourceCwd,
              archived: false,
              sessionKind: 'main',
              cursor,
              limit: 100,
            },
            signal,
          )
        : await nativeChatsApi.listUnifiedSessions(
            {
              sourceFilter: sourceKind,
              profileId: sourceProfileId,
              localProjectId: sourceKind === 'ide' ? sourceProjectId : null,
              cwd: sourceCwd,
              archived: false,
              sessionKind: 'main',
              cursor,
              limit: 100,
            },
            signal,
          )

    for (const item of page.items ?? []) {
      if (item.archived) continue
      if (item.session_kind && item.session_kind !== 'main') continue
      if (seenIds.has(item.external_session_id)) continue
      seenIds.add(item.external_session_id)
      collected.push({
        id: item.external_session_id,
        title: item.title || item.external_session_id,
      })
    }

    if (
      !page.has_more ||
      !page.next_cursor ||
      seenCursors.has(page.next_cursor)
    ) {
      break
    }
    seenCursors.add(page.next_cursor)
    cursor = page.next_cursor
  }

  return collected
}

const ALL_MODES: TransferMode[] = [
  'full_import',
  'context_handoff',
  'first_message_draft',
]

const CONFLICT_RESOLUTIONS: ConflictResolution[] = [
  'suffix',
  'open_existing',
  'skip',
  'new_copy',
]

const TERMINAL_COMPLETION_STATES = new Set<string>([
  'completed',
  'archived',
  'restored',
  'partial_failure',
  'failed',
  'cancelled',
  'awaiting_archive_confirmation',
  'draft_ready',
])

function makeIdempotencyKey(): string {
  if (
    typeof crypto !== 'undefined' &&
    typeof crypto.randomUUID === 'function'
  ) {
    return crypto.randomUUID()
  }
  return `transfer-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

function sourceOptionKey(kind: SourceKind, profileId: string | null): string {
  return `${kind}:${profileId ?? ''}`
}

function buildTargetOptions(
  harnesses: ApiSchemas['HarnessProfile'][],
): TargetOption[] {
  const options: TargetOption[] = [
    {
      key: sourceOptionKey('ide', null),
      kind: 'ide',
      profileId: null,
      label: SOURCE_KIND_LABELS.ide,
    },
  ]
  for (const profile of harnesses) {
    if (profile.archived) continue
    const isAntigravityApp =
      profile.harness_kind === 'antigravity' &&
      String(profile.settings?.client_variant ?? 'cli').toLowerCase() === 'app'
    const kindLabel = isAntigravityApp
      ? 'Antigravity App · эксп.'
      : SOURCE_KIND_LABELS[profile.harness_kind]
    options.push({
      key: sourceOptionKey(profile.harness_kind, profile.id),
      kind: profile.harness_kind,
      profileId: profile.id,
      label: `${profile.name} (${kindLabel})`,
    })
  }
  return options
}

function defaultTargetKey(
  options: TargetOption[],
  sourceKind: SourceKind | null,
  sourceProfileId: string | null,
): string {
  if (sourceKind) {
    const srcKey = sourceOptionKey(sourceKind, sourceProfileId)
    const different = options.find((opt) => opt.key !== srcKey)
    if (different) return different.key
  }
  return options[0]?.key ?? sourceOptionKey('ide', null)
}

function resolveInitialSelectedMode(
  preview: TransferPreviewResponse,
  operation: TransferOperation,
): TransferMode | null {
  const available = new Set<TransferMode>(preview.available_modes)
  // Never silently downgrade a copy/move operation when full_import is unavailable:
  // require explicit user confirmation to switch to context_handoff / first_message_draft.
  if (operation !== 'continue_in' && !available.has('full_import')) {
    return null
  }
  if (preview.selected_mode && available.has(preview.selected_mode)) {
    return preview.selected_mode
  }
  if (preview.recommended_mode && available.has(preview.recommended_mode)) {
    return preview.recommended_mode
  }
  if (operation === 'continue_in') {
    if (available.has('context_handoff')) return 'context_handoff'
    if (available.has('first_message_draft')) return 'first_message_draft'
  }
  return null
}

function extractOpenTarget(
  item: TransferItemDetail,
): TransferTargetLink | null {
  const raw = item.open_target
  const rawKind =
    raw && typeof raw.target_kind === 'string'
      ? raw.target_kind
      : item.target_kind
  if (typeof rawKind !== 'string' || !isSourceKind(rawKind)) {
    return null
  }
  const sessionId =
    (raw && typeof raw.target_session_id === 'string'
      ? raw.target_session_id
      : item.target_session_id) ?? null
  if (!sessionId) return null
  const profileId =
    raw && typeof raw.target_profile_id === 'string'
      ? raw.target_profile_id
      : (item.target_profile_id ?? null)
  const cwd =
    raw && typeof raw.target_cwd === 'string'
      ? raw.target_cwd
      : (item.target_cwd ?? null)
  return {
    kind: rawKind,
    profileId,
    sessionId,
    cwd,
  }
}

function readVerificationNumber(
  verification: Record<string, unknown> | undefined,
  keys: string[],
): number | null {
  if (!verification) return null
  for (const key of keys) {
    const val = verification[key]
    if (typeof val === 'number' && Number.isFinite(val)) return val
  }
  return null
}

function connectionModels(conn: ProviderConnection): string[] {
  const merged = [...conn.catalog_models, ...conn.manual_models]
  return [...new Set(merged.filter(Boolean))]
}

function SessionSummarySection({
  sessionId,
  connections,
  onRequestSummary,
}: {
  sessionId: string
  connections: ProviderConnection[]
  onRequestSummary: (payload: {
    sessionId: string
    providerProfileId: string
    model: string
    customInstruction?: string
  }) => Promise<TransferSummaryResponse>
}) {
  const [open, setOpen] = useState(false)
  const [providerId, setProviderId] = useState('')
  const [model, setModel] = useState('')
  const [instruction, setInstruction] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [generated, setGenerated] = useState<TransferSummaryResponse | null>(
    null,
  )

  const activeConnections = connections.filter((conn) => !conn.archived)
  const effectiveProviderId = providerId || activeConnections[0]?.id || ''
  const selectedConnection = activeConnections.find(
    (conn) => conn.id === effectiveProviderId,
  )
  const availableModels = selectedConnection
    ? connectionModels(selectedConnection)
    : []
  const effectiveModel = model || availableModels[0] || ''

  async function handleGenerate() {
    if (!effectiveProviderId || !effectiveModel.trim()) return
    setPending(true)
    setError(null)
    try {
      const result = await onRequestSummary({
        sessionId,
        providerProfileId: effectiveProviderId,
        model: effectiveModel.trim(),
        customInstruction: instruction.trim() || undefined,
      })
      setGenerated(result)
    } catch (err) {
      setError(describeError(err))
    } finally {
      setPending(false)
    }
  }

  return (
    <>
      <button
        type="button"
        className="quiet"
        onClick={() => setOpen((prev) => !prev)}
      >
        Сформировать резюме через модель…
      </button>
      {open && (
        <div className="council-member" style={{ width: '100%' }}>
          <label>
            Провайдер LLM
            <select
              value={effectiveProviderId}
              onChange={(event) => {
                setProviderId(event.target.value)
                setModel('')
              }}
            >
              {activeConnections.length === 0 && (
                <option value="">Нет активных подключений провайдеров</option>
              )}
              {activeConnections.map((conn) => (
                <option key={conn.id} value={conn.id}>
                  {conn.name} ({conn.provider_kind})
                </option>
              ))}
            </select>
          </label>
          <label>
            Модель
            {availableModels.length > 0 ? (
              <select
                value={effectiveModel}
                onChange={(event) => setModel(event.target.value)}
              >
                {availableModels.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
            ) : (
              <input
                type="text"
                value={model}
                placeholder="Введите идентификатор модели"
                onChange={(event) => setModel(event.target.value)}
              />
            )}
          </label>
          <label>
            Дополнительная инструкция (необязательно)
            <input
              type="text"
              value={instruction}
              placeholder="Например: выделить нерешённые баги и команды запуска"
              onChange={(event) => setInstruction(event.target.value)}
            />
          </label>
          {error && <p className="error">{error}</p>}
          <div className="council-actions">
            <button
              type="button"
              disabled={
                pending || !effectiveProviderId || !effectiveModel.trim()
              }
              onClick={() => void handleGenerate()}
            >
              {pending ? 'Формирование…' : 'Сформировать резюме'}
            </button>
          </div>
        </div>
      )}
      {generated && (
        <div style={{ marginTop: '6px', width: '100%' }}>
          <div className="muted">
            Резюме модели <code>{generated.model}</code> ({generated.char_count}{' '}
            симв. · <code>{shortHash(generated.content_sha256, 10)}</code>):
          </div>
          <pre className="artifact-body">{generated.summary_text}</pre>
        </div>
      )}
    </>
  )
}

function SnapshotViewerSection({
  snapshotId,
  onLoadSnapshot,
  onDeleteSnapshot,
}: {
  snapshotId: string
  onLoadSnapshot?: (snapshotId: string) => Promise<SavedSnapshotResponse>
  onDeleteSnapshot?: (snapshotId: string) => Promise<void>
}) {
  const [snapshot, setSnapshot] = useState<
    SavedSnapshotResponse | 'deleted' | null
  >(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function handleInspect() {
    if (!onLoadSnapshot) return
    setLoading(true)
    setError(null)
    try {
      const snap = await onLoadSnapshot(snapshotId)
      setSnapshot(snap)
    } catch (err) {
      setError(describeError(err))
    } finally {
      setLoading(false)
    }
  }

  async function handleDelete() {
    if (!onDeleteSnapshot) return
    setLoading(true)
    setError(null)
    try {
      await onDeleteSnapshot(snapshotId)
      setSnapshot('deleted')
    } catch (err) {
      setError(describeError(err))
    } finally {
      setLoading(false)
    }
  }

  return (
    <>
      <div className="council-actions">
        {onLoadSnapshot && (
          <button
            type="button"
            className="quiet"
            disabled={loading}
            onClick={() => void handleInspect()}
          >
            Открыть сохранённую историю
          </button>
        )}
        {onDeleteSnapshot && snapshot !== 'deleted' && (
          <button
            type="button"
            className="quiet danger"
            disabled={loading}
            onClick={() => void handleDelete()}
          >
            Удалить сохранённую копию
          </button>
        )}
      </div>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {snapshot === 'deleted' && (
        <p className="muted" style={{ margin: 0 }}>
          Сохранённая копия истории удалена.
        </p>
      )}
      {snapshot && snapshot !== 'deleted' && (
        <div className="probe-summary">
          <div className="muted">
            Снимок <code>{snapshot.id}</code> · {snapshot.byte_size} Б ·
            SHA-256: <code>{shortHash(snapshot.content_sha256, 12)}</code>
          </div>
          {snapshot.transcript?.messages && (
            <pre className="artifact-body">
              {snapshot.transcript.messages
                .map((msg) => {
                  const text = (msg.parts ?? [])
                    .map((part) => part.text ?? '')
                    .filter(Boolean)
                    .join('\n')
                  return `[${msg.role}] ${text}`
                })
                .join('\n\n')}
            </pre>
          )}
        </div>
      )}
    </>
  )
}

export interface TransferPreviewStepProps {
  operation: TransferOperation
  preview: TransferPreviewResponse
  selectedMode: TransferMode | null
  onSelectMode: (mode: TransferMode) => void
  conflictResolutions: Record<string, ConflictResolution>
  onChangeConflictResolution: (
    sessionId: string,
    resolution: ConflictResolution,
  ) => void
  rootMappings: Record<string, string>
  onChangeRootMapping: (sessionId: string, path: string) => void
  selectedRedactions: Record<string, Record<string, CustomRedactionDraft>>
  onToggleFindingRedaction: (
    sessionId: string,
    findingId: string,
    enabled: boolean,
  ) => void
  onChangeFindingReplacement: (
    sessionId: string,
    findingId: string,
    replacementText: string,
  ) => void
  onRedactAllSecrets: () => void
  confirmEmptyBindingOnly: boolean
  onChangeConfirmEmptyBindingOnly: (confirmed: boolean) => void
  onRecalculate: () => void
  onBack: () => void
  onConfirm: () => void
  recalculating: boolean
  submitting: boolean
  hasUnappliedRedactions?: boolean
  redactionApplyFailed?: boolean
  hasUnappliedRootMappings?: boolean
  showProbeCapabilitiesAction?: boolean
  probingCapabilities?: boolean
  onProbeCapabilities?: () => void
  isPreviewExpired?: boolean
  errorMessage?: string | null
  connections?: ProviderConnection[]
  onRequestSummary?: (payload: {
    sessionId: string
    providerProfileId: string
    model: string
    customInstruction?: string
  }) => Promise<TransferSummaryResponse>
}

export function TransferPreviewStep({
  operation,
  preview,
  selectedMode,
  onSelectMode,
  conflictResolutions,
  onChangeConflictResolution,
  rootMappings,
  onChangeRootMapping,
  selectedRedactions,
  onToggleFindingRedaction,
  onChangeFindingReplacement,
  onRedactAllSecrets,
  confirmEmptyBindingOnly,
  onChangeConfirmEmptyBindingOnly,
  onRecalculate,
  onBack,
  onConfirm,
  recalculating,
  submitting,
  hasUnappliedRedactions,
  redactionApplyFailed = false,
  hasUnappliedRootMappings = false,
  showProbeCapabilitiesAction,
  probingCapabilities = false,
  onProbeCapabilities,
  isPreviewExpired = false,
  errorMessage,
  connections = [],
  onRequestSummary,
}: TransferPreviewStepProps) {
  const items = preview.items ?? []
  const availableModes = new Set<TransferMode>(preview.available_modes)
  const fullImportUnavailable = !availableModes.has('full_import')
  const modeWarnings = preview.mode_warnings ?? []
  const previewWarnings = preview.warnings ?? []
  const isLimitedExport =
    Boolean(preview.limited_export) ||
    previewWarnings.some((warning) => /limited_export/i.test(warning))
  const hasSchemaMismatch = previewWarnings.some((warning) =>
    /schema_version_mismatch/i.test(warning),
  )
  const blockReasons = preview.block_reasons ?? []
  const archiveBlockReasons = preview.archive_block_reasons ?? []
  const workspaceWarnings = preview.workspace_diff?.warnings ?? []
  const distinctRoots = preview.distinct_source_roots ?? []
  const ambiguousIds = preview.ambiguous_session_ids ?? []
  const allFindingsCount = items.reduce(
    (sum, item) => sum + (item.secret_findings?.length ?? 0),
    0,
  )

  const inferredUnappliedRedactions = Object.values(selectedRedactions).some(
    (sessionDrafts) =>
      Object.values(sessionDrafts).some((draft) => draft.enabled),
  )
  const effectiveUnappliedRedactions =
    hasUnappliedRedactions ?? inferredUnappliedRedactions

  const ambiguousItems = !preview.requires_root_mapping
    ? []
    : ambiguousIds.length > 0
      ? items.filter((item) => ambiguousIds.includes(item.source_session_id))
      : items.filter((item) => !item.target_cwd)

  const unmappedAmbiguousCount = !preview.requires_root_mapping
    ? 0
    : ambiguousIds.length > 0
      ? ambiguousIds.filter((sid) => !(rootMappings[sid] ?? '').trim()).length
      : ambiguousItems.filter(
          (item) => !(rootMappings[item.source_session_id] ?? '').trim(),
        ).length

  const modeSelectedAndValid =
    selectedMode !== null && availableModes.has(selectedMode)
  const needsEmptyConfirmation =
    Boolean(preview.empty_binding_only) && !confirmEmptyBindingOnly
  const rootMappingBlocking = Boolean(preview.requires_root_mapping)
  const moveOperationNeedsContinueRecalc =
    preview.operation.startsWith('move_') &&
    selectedMode !== null &&
    selectedMode !== 'full_import'
  const moveBlockedByArchiveOrLimited =
    preview.operation.startsWith('move_') &&
    (preview.archive_eligible === false || isLimitedExport)
  const isContinueInMode =
    operation === 'continue_in' ||
    selectedMode === 'context_handoff' ||
    selectedMode === 'first_message_draft'
  const shouldShowProbeAction =
    Boolean(onProbeCapabilities) &&
    (showProbeCapabilitiesAction ??
      previewHasUnverifiedCapabilityIssue(preview))
  const hasRedactionFailure =
    redactionApplyFailed || previewHasRedactionNotApplied(preview)

  const canConfirm =
    !preview.blocked &&
    !recalculating &&
    !probingCapabilities &&
    !submitting &&
    !isPreviewExpired &&
    modeSelectedAndValid &&
    !rootMappingBlocking &&
    !hasUnappliedRootMappings &&
    !effectiveUnappliedRedactions &&
    !hasRedactionFailure &&
    !moveOperationNeedsContinueRecalc &&
    !moveBlockedByArchiveOrLimited &&
    !needsEmptyConfirmation

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
      <div className="preflight-summary">
        <header>
          <strong>
            Предпросмотр: {TRANSFER_OPERATION_LABELS[operation]} (
            {SOURCE_KIND_LABELS[preview.source_kind]} →{' '}
            {SOURCE_KIND_LABELS[preview.target_kind]})
          </strong>
          <span className="pill">Чатов: {items.length}</span>
        </header>
        <div className="muted">
          ID предпросмотра: <code>{preview.preview_id}</code> · Контрольная
          сумма: <code>{shortHash(preview.checksum, 12)}</code> · Действителен
          до: {formatTransferTimestamp(preview.expires_at)}
        </div>
        {isPreviewExpired && (
          <p className="error">
            Срок действия предпросмотра истёк. Нажмите «Пересчитать
            предпросмотр».
          </p>
        )}
      </div>

      {preview.blocked && (
        <div className="preflight-summary" role="alert">
          <strong className="error">Перенос заблокирован</strong>
          {blockReasons.length > 0 ? (
            <ul className="errors">
              {blockReasons.map((reason, index) => (
                <li key={index}>{reason}</li>
              ))}
            </ul>
          ) : (
            <p className="error">
              Указанная комбинация источника и назначения не поддерживается.
            </p>
          )}
          {shouldShowProbeAction && onProbeCapabilities && (
            <div className="council-actions" style={{ marginTop: '8px' }}>
              <button
                type="button"
                className="primary"
                disabled={probingCapabilities || recalculating}
                onClick={onProbeCapabilities}
              >
                {probingCapabilities
                  ? 'Проверка возможностей переноса…'
                  : 'Проверить возможности переноса'}
              </button>
            </div>
          )}
        </div>
      )}

      {!preview.blocked && shouldShowProbeAction && onProbeCapabilities && (
        <div className="council-degraded-banner" role="status">
          <strong>Возможности переноса профиля не проверены</strong>
          <p style={{ margin: '4px 0 8px' }}>
            Выполните проверку возможностей переноса, чтобы подтвердить
            доступные режимы для выбранного профиля.
          </p>
          <div className="council-actions">
            <button
              type="button"
              className="primary"
              disabled={probingCapabilities || recalculating}
              onClick={onProbeCapabilities}
            >
              {probingCapabilities
                ? 'Проверка возможностей переноса…'
                : 'Проверить возможности переноса'}
            </button>
          </div>
        </div>
      )}

      {preview.same_store && (
        <div className="council-degraded-banner" role="status">
          <strong>Обнаружено общее хранилище</strong>
          <p style={{ margin: '4px 0 0' }}>
            {preview.same_store_copy
              ? 'Источник и назначение указывают на одно хранилище. Копирование выполнится как создание отдельной ветки/копии.'
              : 'Источник и назначение указывают на одно хранилище. Перенос в самого себя заблокирован.'}
          </p>
        </div>
      )}

      {(preview.workspace_diff?.different_root ||
        preview.workspace_diff?.different_revision ||
        workspaceWarnings.length > 0) && (
        <div className="council-degraded-banner" role="status">
          <strong>Отличие рабочей папки или ревизии Git</strong>
          <div className="muted" style={{ marginTop: '4px' }}>
            Источник:{' '}
            <code>
              {preview.workspace_diff.source.canonical_path ??
                preview.workspace_diff.source.path ??
                '—'}
            </code>
            {preview.workspace_diff.source.git_branch
              ? ` (${preview.workspace_diff.source.git_branch} · ${shortHash(preview.workspace_diff.source.git_head_sha)})`
              : ''}
            <br />
            Назначение:{' '}
            <code>
              {preview.workspace_diff.target.canonical_path ??
                preview.workspace_diff.target.path ??
                '—'}
            </code>
            {preview.workspace_diff.target.git_branch
              ? ` (${preview.workspace_diff.target.git_branch} · ${shortHash(preview.workspace_diff.target.git_head_sha)})`
              : ''}
          </div>
          {workspaceWarnings.length > 0 && (
            <ul style={{ margin: '6px 0 0', paddingLeft: '18px' }}>
              {workspaceWarnings.map((warning, idx) => (
                <li key={idx}>{warning}</li>
              ))}
            </ul>
          )}
        </div>
      )}

      <fieldset className="mode-toggle">
        <legend>Режим переноса</legend>
        {ALL_MODES.map((mode) => {
          const isAvailable = availableModes.has(mode)
          const unavailableReason = preview.unavailable_modes?.[mode]
          return (
            <div
              key={mode}
              style={{ display: 'flex', flexDirection: 'column', gap: '2px' }}
            >
              <label>
                <input
                  type="radio"
                  name="transfer-mode"
                  value={mode}
                  checked={selectedMode === mode}
                  disabled={!isAvailable}
                  onChange={() => onSelectMode(mode)}
                />
                <span>{TRANSFER_MODE_LABELS[mode]}</span>
                {preview.recommended_mode === mode && isAvailable && (
                  <span className="pill">Рекомендуется</span>
                )}
              </label>
              {!isAvailable && (
                <span className="hint" style={{ marginLeft: '22px' }}>
                  Недоступно
                  {unavailableReason ? `: ${unavailableReason}` : ''}
                </span>
              )}
            </div>
          )
        })}
      </fieldset>

      {fullImportUnavailable && operation !== 'continue_in' && (
        <div className="council-degraded-banner" role="alert">
          <strong>Полный импорт с историей недоступен</strong>
          <p style={{ margin: '4px 0 8px' }}>
            {preview.unavailable_modes?.full_import ??
              'Целевой профиль не поддерживает воспроизведение полной истории с исходными ролями. Операция не изменяется автоматически — выберите режим «Продолжить в…» явно.'}
          </p>
          <div className="council-actions">
            {availableModes.has('context_handoff') && (
              <button
                type="button"
                className={
                  selectedMode === 'context_handoff' ? 'primary' : 'quiet'
                }
                onClick={() => onSelectMode('context_handoff')}
              >
                Переключиться на «Продолжить с контекстом»
              </button>
            )}
            {availableModes.has('first_message_draft') && (
              <button
                type="button"
                className={
                  selectedMode === 'first_message_draft' ? 'primary' : 'quiet'
                }
                onClick={() => onSelectMode('first_message_draft')}
              >
                Переключиться на «Черновик первого сообщения»
              </button>
            )}
          </div>
        </div>
      )}

      {(isLimitedExport || hasSchemaMismatch) && (
        <div className="council-degraded-banner" role="alert">
          <strong>
            {hasSchemaMismatch
              ? 'Несовместимая версия схемы источника (schema_version_mismatch)'
              : 'Ограниченный экспорт истории (limited_export)'}
          </strong>
          <p style={{ margin: '4px 0 0' }}>
            {isLimitedExport
              ? 'Источник не предоставляет полную переписку (например, Antigravity App хранит шаги в бинарном формате Protobuf). Перенос с архивированием оригиналов (move_chat) заблокирован; локальные метаданные и сохранённая история в Agents IDE остаются доступны.'
              : 'Версия схемы базы источника отличается от поддерживаемой. Полный перенос истории недоступен.'}
          </p>
          {previewWarnings.length > 0 && (
            <ul style={{ margin: '6px 0 0', paddingLeft: '18px' }}>
              {previewWarnings.map((warning, idx) => (
                <li key={idx}>{warning}</li>
              ))}
            </ul>
          )}
        </div>
      )}

      {isContinueInMode && (
        <div className="probe-summary" role="status">
          <strong>Режим «Продолжить в…»</strong>
          <p className="hint" style={{ margin: '4px 0 0' }}>
            Режим «Продолжить в…»: исходный чат останется активным,
            архивирование недоступно. Полная история остаётся в Agents IDE, а в{' '}
            {SOURCE_KIND_LABELS[preview.target_kind]} передаётся только
            {selectedMode === 'first_message_draft'
              ? ' черновик первого сообщения с контекстом (отправляется вручную).'
              : ' контекст для продолжения диалога.'}
          </p>
        </div>
      )}

      {modeWarnings.length > 0 && (
        <div className="probe-summary">
          <strong>Предупреждения режима</strong>
          <ul style={{ margin: '4px 0 0', paddingLeft: '18px' }}>
            {modeWarnings.map((warning, idx) => (
              <li key={idx} className="muted">
                {warning}
              </li>
            ))}
          </ul>
        </div>
      )}

      {archiveBlockReasons.length > 0 && (
        <div className="council-degraded-banner">
          <strong>Архивирование оригиналов заблокировано</strong>
          <ul style={{ margin: '4px 0 0', paddingLeft: '18px' }}>
            {archiveBlockReasons.map((reason, idx) => (
              <li key={idx}>{reason}</li>
            ))}
          </ul>
        </div>
      )}

      {preview.empty_binding_only && (
        <div className="probe-summary">
          <strong>Перенос только привязки к папке</strong>
          <p className="hint" style={{ margin: 0 }}>
            Чаты не выбраны. Будет создана только привязка целевого профиля к
            рабочей папке без создания служебных диалогов.
          </p>
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={confirmEmptyBindingOnly}
              onChange={(event) =>
                onChangeConfirmEmptyBindingOnly(event.target.checked)
              }
            />
            <span>Подтвердить перенос только привязки к папке (без чатов)</span>
          </label>
        </div>
      )}

      {preview.requires_root_mapping && (
        <fieldset className="council-promote-single">
          <legend>Сопоставление рабочих папок (несколько корней)</legend>
          <p className="hint" style={{ margin: 0 }}>
            Для части чатов не удалось однозначно определить целевую рабочую
            папку. Укажите папку для каждого чата и пересчитайте предпросмотр.
          </p>
          {distinctRoots.length > 0 && (
            <div className="muted">
              Обнаруженные корни: {distinctRoots.join(', ')}
            </div>
          )}
          {ambiguousItems.map((item) => {
            const currentPath =
              rootMappings[item.source_session_id] ?? item.source_cwd ?? ''
            return (
              <label key={item.source_session_id}>
                <span>
                  {item.title} (<code>{item.source_session_id}</code>)
                </span>
                <div className="input-row">
                  <input
                    type="text"
                    aria-label={`Рабочая папка для чата ${item.title}`}
                    value={currentPath}
                    placeholder="Укажите абсолютный путь к рабочей папке"
                    onChange={(event) =>
                      onChangeRootMapping(
                        item.source_session_id,
                        event.target.value,
                      )
                    }
                  />
                </div>
                {distinctRoots.length > 0 && (
                  <div className="council-actions">
                    {distinctRoots.map((root) => (
                      <button
                        key={root}
                        type="button"
                        className="quiet"
                        onClick={() =>
                          onChangeRootMapping(item.source_session_id, root)
                        }
                      >
                        Использовать {root}
                      </button>
                    ))}
                  </div>
                )}
              </label>
            )
          })}
          {unmappedAmbiguousCount > 0 && (
            <p className="error">
              Не указана рабочая папка для {unmappedAmbiguousCount} чат(ов).
            </p>
          )}
          <div className="council-actions">
            <button
              type="button"
              disabled={recalculating || unmappedAmbiguousCount > 0}
              onClick={onRecalculate}
            >
              Применить папки и пересчитать предпросмотр
            </button>
          </div>
        </fieldset>
      )}

      {hasUnappliedRootMappings && !preview.requires_root_mapping && (
        <div className="council-degraded-banner" role="alert">
          <strong>Сопоставление рабочих папок изменено</strong>
          <p style={{ margin: '4px 0 0' }}>
            Нажмите «Пересчитать предпросмотр» перед запуском, чтобы применить
            изменённые рабочие папки.
          </p>
        </div>
      )}

      {hasRedactionFailure && (
        <div className="preflight-summary" role="alert">
          <strong className="error">Ошибка маскировки секретов</strong>
          <p className="error" style={{ margin: '4px 0 0' }}>
            {REDACTION_NOT_APPLIED_ERROR}
          </p>
        </div>
      )}

      {effectiveUnappliedRedactions && (
        <div className="council-degraded-banner" role="alert">
          <strong>Требуется пересчёт предпросмотра</strong>
          <p style={{ margin: '4px 0 0' }}>
            Настройки маскировки секретов изменены. Нажмите «Пересчитать
            предпросмотр» перед запуском, чтобы не отправить исходный текст.
          </p>
        </div>
      )}

      {allFindingsCount > 0 && (
        <div className="council-degraded-banner" role="alert">
          <div
            style={{
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center',
              gap: '8px',
              flexWrap: 'wrap',
            }}
          >
            <strong>
              Обнаружены потенциальные секреты ({allFindingsCount})
            </strong>
            <div className="council-actions" style={{ marginTop: 0 }}>
              <button
                type="button"
                disabled={recalculating}
                onClick={onRedactAllSecrets}
              >
                Скрыть все секреты
              </button>
              <button
                type="button"
                className="quiet"
                disabled={recalculating}
                onClick={onRecalculate}
              >
                Пересчитать предпросмотр
              </button>
            </div>
          </div>
          <p className="hint" style={{ margin: '6px 0 0', color: '#f3d089' }}>
            Проверьте найденные фрагменты ниже. Вы можете скрыть все секреты
            одной кнопкой или отметить конкретные находки и задать замену.
          </p>
        </div>
      )}

      {items.length > 0 && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
          {items.map((item: TransferPreviewItem) => {
            const findings: SecretFinding[] = item.secret_findings ?? []
            const conflicts = item.conflicts ?? []
            const losses = item.losses ?? []
            const excluded = item.excluded ?? []
            const childCount = item.child_session_ids?.length ?? 0
            const currentConflict =
              conflictResolutions[item.source_session_id] ??
              item.conflict_resolution ??
              'suffix'
            const itemRedactions =
              selectedRedactions[item.source_session_id] ?? {}
            const showContextBox =
              Boolean(item.context_preview_text) ||
              selectedMode === 'context_handoff' ||
              selectedMode === 'first_message_draft'

            return (
              <div key={item.source_session_id} className="profile-item">
                <header>
                  <div>
                    <strong>{item.title}</strong>
                    {item.target_title && item.target_title !== item.title && (
                      <span className="muted"> → {item.target_title}</span>
                    )}
                  </div>
                  <div className="council-actions" style={{ marginTop: 0 }}>
                    <span className="pill">
                      Сообщений: {item.message_count}
                    </span>
                    <span className="pill plain">
                      Объём: {item.total_chars} симв.
                    </span>
                    {item.estimated_context_chars !== null &&
                      item.estimated_context_chars !== undefined && (
                        <span className="pill plain">
                          Контекст: {item.estimated_context_chars} симв.
                        </span>
                      )}
                    {item.truncated && <span className="pill">Сокращено</span>}
                    {childCount > 0 && (
                      <span className="pill">
                        Дочерних сессий: {childCount}
                      </span>
                    )}
                  </div>
                </header>

                <div className="meta">
                  <span>
                    ID: <code>{item.source_session_id}</code>
                  </span>
                  {item.source_cwd && (
                    <span>
                      Исходная папка: <code>{item.source_cwd}</code>
                    </span>
                  )}
                  {item.target_cwd && (
                    <span>
                      Целевая папка: <code>{item.target_cwd}</code>
                    </span>
                  )}
                </div>

                {(item.activity.active ||
                  item.activity.has_open_approval ||
                  item.activity.known === false) && (
                  <div className="council-degraded-banner">
                    {item.activity.active && (
                      <div>В исходном чате обнаружена активная работа.</div>
                    )}
                    {item.activity.has_open_approval && (
                      <div>
                        В исходном чате есть открытый запрос разрешения.
                      </div>
                    )}
                    {item.activity.known === false && (
                      <div>
                        Статус активности исходной сессии не удалось проверить.
                      </div>
                    )}
                    {item.activity.reason && <div>{item.activity.reason}</div>}
                  </div>
                )}

                {excluded.length > 0 && (
                  <div className="muted">
                    <strong>Исключено из пакета:</strong>{' '}
                    {excluded
                      .map((ex) => `${ex.description} (${ex.count})`)
                      .join('; ')}
                  </div>
                )}

                {losses.length > 0 && (
                  <div>
                    <strong className="muted">Потери и ограничения:</strong>
                    <ul style={{ margin: '4px 0 0', paddingLeft: '18px' }}>
                      {losses.map((loss, idx) => (
                        <li
                          key={idx}
                          className={
                            loss.severity === 'blocking' ? 'error' : 'muted'
                          }
                        >
                          [{loss.severity}] {loss.message}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                {conflicts.length > 0 && (
                  <div className="probe-summary">
                    <strong>Конфликты названий ({conflicts.length})</strong>
                    {conflicts.map((conflict, idx) => (
                      <div key={idx} className="muted">
                        {conflict.message} (существующий чат:{' '}
                        <code>{conflict.existing_title}</code> /{' '}
                        <code>{conflict.existing_session_id}</code>)
                      </div>
                    ))}
                    <label style={{ marginTop: '6px' }}>
                      Разрешение конфликта для чата «{item.title}»
                      <select
                        value={currentConflict}
                        onChange={(event) =>
                          onChangeConflictResolution(
                            item.source_session_id,
                            event.target.value as ConflictResolution,
                          )
                        }
                      >
                        {CONFLICT_RESOLUTIONS.map((res) => (
                          <option key={res} value={res}>
                            {CONFLICT_RESOLUTION_LABELS[res]}
                          </option>
                        ))}
                      </select>
                    </label>
                  </div>
                )}

                {findings.length > 0 && (
                  <div className="probe-summary">
                    <strong>Найденные секреты ({findings.length})</strong>
                    {findings.map((finding) => {
                      const draft = itemRedactions[finding.finding_id] ?? {
                        enabled: false,
                        replacementText: '[СКРЫТО]',
                      }
                      return (
                        <div
                          key={finding.finding_id}
                          style={{
                            display: 'flex',
                            flexDirection: 'column',
                            gap: '4px',
                            paddingTop: '4px',
                            borderTop: '1px solid #263136',
                          }}
                        >
                          <label className="checkbox-row">
                            <input
                              type="checkbox"
                              checked={draft.enabled}
                              onChange={(event) =>
                                onToggleFindingRedaction(
                                  item.source_session_id,
                                  finding.finding_id,
                                  event.target.checked,
                                )
                              }
                            />
                            <span>
                              Скрыть <strong>{finding.kind}</strong> (сообщение{' '}
                              #{finding.message_ordinal + 1}):{' '}
                              <code>{finding.masked_preview}</code>
                            </span>
                          </label>
                          {draft.enabled && (
                            <input
                              type="text"
                              aria-label={`Замена для секрета ${finding.finding_id}`}
                              value={draft.replacementText}
                              placeholder="[СКРЫТО]"
                              onChange={(event) =>
                                onChangeFindingReplacement(
                                  item.source_session_id,
                                  finding.finding_id,
                                  event.target.value,
                                )
                              }
                            />
                          )}
                        </div>
                      )
                    })}
                  </div>
                )}

                {showContextBox && (
                  <div className="probe-summary">
                    <div
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'center',
                        gap: '8px',
                        flexWrap: 'wrap',
                      }}
                    >
                      <strong>Текст контекста для передачи</strong>
                      {onRequestSummary && (
                        <SessionSummarySection
                          sessionId={item.source_session_id}
                          connections={connections}
                          onRequestSummary={onRequestSummary}
                        />
                      )}
                    </div>
                    <pre className="artifact-body">
                      {item.context_preview_text ||
                        'Базовый пакет контекста будет сформирован из выбранных сообщений.'}
                    </pre>
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}

      {errorMessage && (
        <p className="error" role="alert">
          {errorMessage}
        </p>
      )}

      <footer>
        <button type="button" className="quiet" onClick={onBack}>
          Назад
        </button>
        <button
          type="button"
          className="quiet"
          disabled={recalculating || submitting}
          onClick={onRecalculate}
        >
          {recalculating ? 'Пересчёт…' : 'Пересчитать предпросмотр'}
        </button>
        <button
          type="button"
          className="primary"
          disabled={!canConfirm}
          onClick={onConfirm}
        >
          {submitting ? 'Запуск…' : 'Подтвердить и запустить'}
        </button>
      </footer>
    </div>
  )
}

export interface TransferExecutionStepProps {
  job: TransferJobDetail
  actionPending: boolean
  errorMessage?: string | null
  draftTexts: Record<string, string>
  onChangeDraftText: (itemId: string, value: string) => void
  onAction: (payload: TransferActionRequest) => void
  onOpenTarget?: (target: TransferTargetLink) => void
  onLoadSnapshot?: (snapshotId: string) => Promise<SavedSnapshotResponse>
  onDeleteSnapshot?: (snapshotId: string) => Promise<void>
  onClose: () => void
}

export function TransferExecutionStep({
  job,
  actionPending,
  errorMessage,
  draftTexts,
  onChangeDraftText,
  onAction,
  onOpenTarget,
  onLoadSnapshot,
  onDeleteSnapshot,
  onClose,
}: TransferExecutionStepProps) {
  const items = job.items ?? []
  const isActive = ACTIVE_TRANSFER_STATES.has(job.state)
  const totalItems = job.total_items ?? items.length
  const verifiedItems = job.verified_items ?? 0
  const draftReadyItems = job.draft_ready_items ?? 0
  const failedItems = job.failed_items ?? 0
  const reconciliationItems = job.reconciliation_items ?? 0
  const archivedItemsCount = job.archived_items ?? 0

  const archivedRecords = items.filter(
    (item) => item.archive_state === 'archived',
  )
  const failedArchiveRecords = items.filter(
    (item) => item.archive_state === 'archive_failed',
  )
  const hasPartialArchiveFailure =
    archivedRecords.length > 0 && failedArchiveRecords.length > 0
  const canConfirmArchive =
    job.operation.startsWith('move_') &&
    job.mode === 'full_import' &&
    job.state === 'awaiting_archive_confirmation'
  const isContextOrDraftMode =
    job.mode === 'context_handoff' || job.mode === 'first_message_draft'
  const canRestoreOriginals =
    archivedItemsCount > 0 ||
    archivedRecords.length > 0 ||
    Boolean(job.source_binding_hidden)
  const canRetryFailed =
    (job.state === 'partial_failure' || job.state === 'failed') &&
    (failedItems > 0 || items.some((item) => item.state === 'failed'))
  const canReconcile =
    job.state === 'needs_reconciliation' ||
    reconciliationItems > 0 ||
    items.some((item) => item.state === 'needs_reconciliation')

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
      <div className="preflight-summary">
        <header>
          <strong>
            {TRANSFER_OPERATION_LABELS[job.operation]} ·{' '}
            {TRANSFER_MODE_LABELS[job.mode]}
          </strong>
          <span className="pill">
            {TRANSFER_JOB_STATE_LABELS[job.state] ?? job.state}
          </span>
        </header>
        <div className="muted">
          {SOURCE_KIND_LABELS[job.source_kind]} →{' '}
          {SOURCE_KIND_LABELS[job.target_kind]} · ID задания:{' '}
          <code>{job.id}</code> · Версия: {job.state_version}
        </div>
        <div className="muted">
          Проверено: {verifiedItems} из {totalItems}
          {draftReadyItems > 0 ? ` · Черновиков: ${draftReadyItems}` : ''}
          {failedItems > 0 ? ` · Ошибок: ${failedItems}` : ''}
          {reconciliationItems > 0
            ? ` · Требуют сверки: ${reconciliationItems}`
            : ''}
          {archivedItemsCount > 0 ? ` · В архиве: ${archivedItemsCount}` : ''}
        </div>
        {isActive && (
          <p className="hint" style={{ margin: 0 }}>
            Перенос выполняется в фоне. Вы можете закрыть это окно и вернуться к
            операции в любой момент через «Журнал переносов».
          </p>
        )}
      </div>

      {job.error_message && (
        <div className="preflight-summary" role="alert">
          <strong className="error">Ошибка операции</strong>
          <p className="error">{job.error_message}</p>
        </div>
      )}

      {isContextOrDraftMode && (
        <div className="probe-summary" role="status">
          <strong>Режим «Продолжить в…»</strong>
          <p className="hint" style={{ margin: '4px 0 0' }}>
            Исходный чат остался активным, архивирование в этом режиме
            недоступно.
          </p>
        </div>
      )}

      {canConfirmArchive && (
        <fieldset className="council-promote-single">
          <legend>Подтверждение архивирования оригиналов</legend>
          <p className="hint" style={{ margin: 0 }}>
            Все копии проверены. Перед архивированием оригиналов проверьте
            точный список исходных чатов и затрагиваемых дочерних сессий. Перед
            изменением каждого источника будет повторно проверена активность и
            отсутствие новых сообщений.
          </p>
          <ul style={{ margin: 0, paddingLeft: '18px' }}>
            {items.map((item) => {
              const children = item.child_session_ids ?? []
              return (
                <li key={item.id}>
                  <strong>{item.source_title}</strong> (
                  <code>{item.source_session_id}</code>)
                  {children.length > 0 && (
                    <div className="muted">
                      Затрагиваемые дочерние сессии ({children.length}):{' '}
                      {children.map((cid) => (
                        <code key={cid} style={{ marginRight: '6px' }}>
                          {cid}
                        </code>
                      ))}
                    </div>
                  )}
                </li>
              )
            })}
          </ul>
          <div className="council-actions">
            <button
              type="button"
              className="primary"
              disabled={actionPending}
              onClick={() =>
                onAction({
                  action: 'confirm_archive',
                  expected_version: job.state_version,
                })
              }
            >
              Подтвердить архивирование оригиналов
            </button>
          </div>
        </fieldset>
      )}

      {hasPartialArchiveFailure && (
        <div className="council-degraded-banner" role="alert">
          <strong>Частичная ошибка архивирования оригиналов</strong>
          <div style={{ marginTop: '6px' }}>
            <strong>Архивированные записи ({archivedRecords.length}):</strong>
            <ul style={{ margin: '4px 0', paddingLeft: '18px' }}>
              {archivedRecords.map((item) => (
                <li key={item.id}>
                  {item.source_title} (<code>{item.source_session_id}</code>)
                </li>
              ))}
            </ul>
            <strong>
              Записи с ошибкой архивирования ({failedArchiveRecords.length}):
            </strong>
            <ul style={{ margin: '4px 0', paddingLeft: '18px' }}>
              {failedArchiveRecords.map((item) => (
                <li key={item.id}>
                  {item.source_title} (<code>{item.source_session_id}</code>)
                  {item.error_message ? ` — ${item.error_message}` : ''}
                </li>
              ))}
            </ul>
          </div>
        </div>
      )}

      <div className="council-actions">
        {isActive && !job.cancel_requested && (
          <button
            type="button"
            className="quiet danger"
            disabled={actionPending}
            onClick={() =>
              onAction({
                action: 'cancel',
                expected_version: job.state_version,
              })
            }
          >
            Остановить оставшиеся
          </button>
        )}
        {canReconcile && (
          <button
            type="button"
            disabled={actionPending}
            onClick={() =>
              onAction({
                action: 'reconcile',
                expected_version: job.state_version,
              })
            }
          >
            Сверить статус
          </button>
        )}
        {canRetryFailed && (
          <button
            type="button"
            disabled={actionPending}
            onClick={() =>
              onAction({
                action: 'retry_failed',
                expected_version: job.state_version,
              })
            }
          >
            Повторить только неудачные
          </button>
        )}
        {canRestoreOriginals && (
          <button
            type="button"
            disabled={actionPending}
            onClick={() =>
              onAction({
                action: 'restore_originals',
                expected_version: job.state_version,
              })
            }
          >
            Восстановить оригиналы
          </button>
        )}
      </div>

      {errorMessage && (
        <p className="error" role="alert">
          {errorMessage}
        </p>
      )}

      <div style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
        {items.map((item) => {
          const openTarget = extractOpenTarget(item)
          const verification = item.verification ?? {}
          const checkedSeparate = Boolean(
            verification.checked_via_separate_connection,
          )
          const expectedCount = readVerificationNumber(verification, [
            'expected_messages',
            'source_messages',
            'expected_count',
          ])
          const verifiedCount = readVerificationNumber(verification, [
            'verified_messages',
            'actual_messages',
            'target_messages',
            'message_count',
          ])
          const draftValue =
            draftTexts[item.id] !== undefined
              ? draftTexts[item.id]
              : (item.draft_text ?? '')

          return (
            <div key={item.id} className="profile-item">
              <header>
                <div>
                  <strong>{item.source_title}</strong>
                  {item.target_title &&
                    item.target_title !== item.source_title && (
                      <span className="muted"> → {item.target_title}</span>
                    )}
                </div>
                <div className="council-actions" style={{ marginTop: 0 }}>
                  <span className="pill">
                    {TRANSFER_ITEM_STATE_LABELS[item.state] ?? item.state}
                  </span>
                  {item.archive_state !== 'none' && (
                    <span className="pill plain">
                      {TRANSFER_ARCHIVE_STATE_LABELS[item.archive_state] ??
                        item.archive_state}
                    </span>
                  )}
                </div>
              </header>

              <div className="meta">
                <span>
                  Источник: <code>{item.source_session_id}</code>
                </span>
                {item.target_session_id && (
                  <span>
                    Назначение: <code>{item.target_session_id}</code>
                  </span>
                )}
                <span>Проверка: {item.verification_state}</span>
                {checkedSeparate && (
                  <span>Проверено через отдельное соединение</span>
                )}
                {(verifiedCount !== null || expectedCount !== null) && (
                  <span>
                    Сообщений: {verifiedCount ?? '—'}
                    {expectedCount !== null ? ` / ${expectedCount}` : ''}
                  </span>
                )}
              </div>

              {item.error_message && (
                <p className="error" style={{ margin: 0 }}>
                  {item.error_message}
                </p>
              )}

              {item.archive_block_reason && (
                <p className="muted" style={{ margin: 0 }}>
                  Архивирование заблокировано: {item.archive_block_reason}
                </p>
              )}

              {(item.mode === 'context_handoff' ||
                item.mode === 'first_message_draft') && (
                <div className="probe-summary">
                  <div>
                    <strong>Сохранено в Agents IDE:</strong>{' '}
                    {item.snapshot_id ? (
                      <>
                        полная копия истории (снимок{' '}
                        <code>{item.snapshot_id}</code>)
                      </>
                    ) : (
                      'снимок истории не прикреплён'
                    )}
                  </div>
                  <div style={{ marginTop: '4px' }}>
                    <strong>Доступно модели:</strong>{' '}
                    {item.mode === 'first_message_draft'
                      ? item.state === 'draft_ready'
                        ? 'черновик ожидает нажатия «Отправить» (модель ещё не вызывалась)'
                        : 'первое сообщение с контекстом отправлено модели'
                      : 'переданный пакет контекста в целевой сессии'}
                  </div>
                </div>
              )}

              {item.state === 'draft_ready' && (
                <div className="probe-summary">
                  <strong>Черновик первого сообщения</strong>
                  <p className="hint" style={{ margin: 0 }}>
                    Сессия ожидает отправки. Нажатие «Отправить» запустит
                    модель.
                  </p>
                  <textarea
                    rows={5}
                    aria-label={`Черновик первого сообщения для чата ${item.source_title}`}
                    value={draftValue}
                    onChange={(event) =>
                      onChangeDraftText(item.id, event.target.value)
                    }
                  />
                  <div className="council-actions">
                    <button
                      type="button"
                      className="primary"
                      disabled={actionPending || !draftValue.trim()}
                      onClick={() =>
                        onAction({
                          action: 'send_draft',
                          expected_version: job.state_version,
                          item_id: item.id,
                          draft_text: draftValue,
                        })
                      }
                    >
                      Отправить
                    </button>
                  </div>
                </div>
              )}

              {item.state === 'verified' && openTarget && onOpenTarget && (
                <div className="council-actions">
                  <button
                    type="button"
                    onClick={() => onOpenTarget(openTarget)}
                  >
                    Открыть в {SOURCE_KIND_LABELS[openTarget.kind]}
                  </button>
                </div>
              )}

              {item.snapshot_id && (onLoadSnapshot || onDeleteSnapshot) && (
                <SnapshotViewerSection
                  snapshotId={item.snapshot_id}
                  onLoadSnapshot={onLoadSnapshot}
                  onDeleteSnapshot={onDeleteSnapshot}
                />
              )}
            </div>
          )
        })}
      </div>

      <footer>
        <button type="button" className="quiet" onClick={onClose}>
          Закрыть
        </button>
      </footer>
    </div>
  )
}

function TransferWizardContent({
  onClose,
  initialOperation,
  sourceKind,
  sourceProfileId = null,
  sourceProjectId = null,
  sourceCwd = null,
  availableSources = [],
  selectedSessionIds,
  harnesses,
  existingJobId = null,
  onOpenTarget,
  onCompleted,
}: Omit<TransferWizardModalProps, 'open'>) {
  const titleId = useId()
  const csrf = useCsrfToken()
  const queryClient = useQueryClient()

  const targetOptions = useMemo(
    () => buildTargetOptions(harnesses),
    [harnesses],
  )

  const [step, setStep] = useState<1 | 2 | 3>(existingJobId ? 3 : 1)
  const [selectedSourceKey, setSelectedSourceKey] = useState<string>(() => {
    if (sourceKind !== 'all') {
      return sourceOptionKey(sourceKind, sourceProfileId)
    }
    if (availableSources.length === 1) {
      return sourceOptionKey(
        availableSources[0].sourceKind,
        availableSources[0].profileId,
      )
    }
    return ''
  })

  const resolvedSource = useMemo(
    () =>
      resolveEffectiveSource({
        sourceKind,
        sourceProfileId,
        sourceProjectId,
        sourceCwd,
        availableSources,
        selectedSourceKey,
      }),
    [
      availableSources,
      selectedSourceKey,
      sourceCwd,
      sourceKind,
      sourceProfileId,
      sourceProjectId,
    ],
  )
  const effectiveSourceProjectId = resolvedSource.projectId
  const effectiveSourceCwd = resolvedSource.cwd

  const [targetKey, setTargetKey] = useState<string>(() =>
    defaultTargetKey(
      targetOptions,
      sourceKind === 'all' ? null : sourceKind,
      sourceProfileId,
    ),
  )
  const selectedTarget =
    targetOptions.find((opt) => opt.key === targetKey) ?? targetOptions[0]

  const [targetWorkspacePath, setTargetWorkspacePath] = useState<string>(
    effectiveSourceCwd ?? '',
  )
  const [inspection, setInspection] =
    useState<WorkspaceInspectionResponse | null>(null)
  const [inspectionPending, setInspectionPending] = useState<boolean>(false)
  const [inspectionError, setInspectionError] = useState<string | null>(null)
  const inspectAbortRef = useRef<AbortController | null>(null)

  const [includeToolExcerpts, setIncludeToolExcerpts] = useState<boolean>(false)
  const [includeAttachments, setIncludeAttachments] = useState<boolean>(false)
  const [defaultConflictResolution, setDefaultConflictResolution] =
    useState<ConflictResolution>('suffix')
  const isProjectOperation =
    initialOperation === 'copy_project' || initialOperation === 'move_project'
  const [bindingOnly, setBindingOnly] = useState<boolean>(false)
  const [checkedSessionIdsBySource, setCheckedSessionIdsBySource] = useState<
    Record<string, string[]>
  >({})

  const [effectiveOperation, setEffectiveOperation] =
    useState<TransferOperation>(initialOperation)
  const [preview, setPreview] = useState<TransferPreviewResponse | null>(null)
  const [selectedMode, setSelectedMode] = useState<TransferMode | null>(null)
  const [conflictResolutions, setConflictResolutions] = useState<
    Record<string, ConflictResolution>
  >({})
  const [rootMappings, setRootMappings] = useState<Record<string, string>>({})
  const [appliedRootMappings, setAppliedRootMappings] = useState<
    Record<string, string>
  >({})
  const [selectedRedactions, setSelectedRedactions] = useState<
    Record<string, Record<string, CustomRedactionDraft>>
  >({})
  const [appliedRedactionFindingIds, setAppliedRedactionFindingIds] = useState<
    Record<string, string[]>
  >({})
  const [appliedCustomRedactions, setAppliedCustomRedactions] = useState<
    Record<string, TranscriptRedaction[]>
  >({})
  const [pendingRedactionFindingIds, setPendingRedactionFindingIds] = useState<
    Record<string, string[]>
  >({})
  const [pendingCustomRedactions, setPendingCustomRedactions] = useState<
    Record<string, TranscriptRedaction[]>
  >({})
  const [redactionApplyFailed, setRedactionApplyFailed] =
    useState<boolean>(false)
  const [confirmEmptyBindingOnly, setConfirmEmptyBindingOnly] =
    useState<boolean>(false)
  const [previewError, setPreviewError] = useState<string | null>(null)
  const previewAbortRef = useRef<AbortController | null>(null)

  const [activeJobId, setActiveJobId] = useState<string | null>(existingJobId)
  const [draftTexts, setDraftTexts] = useState<Record<string, string>>({})
  const [actionError, setActionError] = useState<string | null>(null)
  const [nowMs, setNowMs] = useState<number>(() => Date.now())
  const completedNotifiedRef = useRef<string | null>(null)

  const sourceScopeKey = `${resolvedSource.kind ?? ''}:${resolvedSource.profileId ?? ''}:${effectiveSourceProjectId ?? ''}:${effectiveSourceCwd ?? ''}`
  const shouldFetchProjectSessions =
    isProjectOperation &&
    step === 1 &&
    Boolean(resolvedSource.kind) &&
    selectedSessionIds === undefined

  const projectSessionsQuery = useQuery({
    queryKey: [
      'transfer-project-sessions',
      resolvedSource.kind ?? '',
      resolvedSource.profileId ?? '',
      effectiveSourceProjectId ?? '',
      effectiveSourceCwd ?? '',
    ],
    queryFn: ({ signal }) =>
      fetchProjectSessions(
        resolvedSource.kind!,
        resolvedSource.profileId,
        effectiveSourceProjectId,
        effectiveSourceCwd,
        signal,
      ),
    enabled: shouldFetchProjectSessions,
  })

  const projectSessionOptions = useMemo<ProjectSessionOption[]>(() => {
    if (selectedSessionIds !== undefined) {
      return selectedSessionIds.map((id) => ({ id, title: id }))
    }
    return projectSessionsQuery.data ?? []
  }, [projectSessionsQuery.data, selectedSessionIds])

  const checkedSessionIds = useMemo<string[]>(() => {
    const stored = checkedSessionIdsBySource[sourceScopeKey]
    if (stored !== undefined) return stored
    return projectSessionOptions.map((item) => item.id)
  }, [checkedSessionIdsBySource, projectSessionOptions, sourceScopeKey])

  function setCheckedSessionIdsForCurrentSource(
    updater: (prev: string[]) => string[],
  ) {
    setCheckedSessionIdsBySource((prev) => {
      const current =
        prev[sourceScopeKey] ?? projectSessionOptions.map((item) => item.id)
      return {
        ...prev,
        [sourceScopeKey]: updater(current),
      }
    })
  }

  const sourceNonIdeProfileId =
    resolvedSource.kind && resolvedSource.kind !== 'ide'
      ? resolvedSource.profileId
      : null
  const targetNonIdeProfileId =
    selectedTarget && selectedTarget.kind !== 'ide'
      ? selectedTarget.profileId
      : null

  const sourceCapQuery = useQuery({
    queryKey: ['harness_capabilities', sourceNonIdeProfileId ?? ''],
    queryFn: () => harnessApi.capabilities(sourceNonIdeProfileId!),
    enabled: Boolean(sourceNonIdeProfileId) && step !== 3,
    retry: false,
  })

  const targetCapQuery = useQuery({
    queryKey: ['harness_capabilities', targetNonIdeProfileId ?? ''],
    queryFn: () => harnessApi.capabilities(targetNonIdeProfileId!),
    enabled:
      Boolean(targetNonIdeProfileId) &&
      targetNonIdeProfileId !== sourceNonIdeProfileId &&
      step !== 3,
    retry: false,
  })

  const unverifiedProfileIdsFromReports = useMemo<string[]>(() => {
    const ids: string[] = []
    if (
      sourceNonIdeProfileId &&
      sourceCapQuery.isSuccess &&
      !isTransferCapabilitiesVerified(sourceCapQuery.data)
    ) {
      ids.push(sourceNonIdeProfileId)
    }
    if (targetNonIdeProfileId) {
      const targetQuery =
        targetNonIdeProfileId === sourceNonIdeProfileId
          ? sourceCapQuery
          : targetCapQuery
      if (
        targetQuery.isSuccess &&
        !isTransferCapabilitiesVerified(targetQuery.data) &&
        !ids.includes(targetNonIdeProfileId)
      ) {
        ids.push(targetNonIdeProfileId)
      }
    }
    return ids
  }, [
    sourceCapQuery,
    sourceNonIdeProfileId,
    targetCapQuery,
    targetNonIdeProfileId,
  ])

  const allNonIdeProfileIds = useMemo<string[]>(() => {
    const ids: string[] = []
    if (sourceNonIdeProfileId) ids.push(sourceNonIdeProfileId)
    if (targetNonIdeProfileId && !ids.includes(targetNonIdeProfileId)) {
      ids.push(targetNonIdeProfileId)
    }
    return ids
  }, [sourceNonIdeProfileId, targetNonIdeProfileId])

  const hasUnappliedRedactions = useMemo(
    () =>
      hasPendingRedactionChanges(
        appliedRedactionFindingIds,
        appliedCustomRedactions,
        pendingRedactionFindingIds,
        pendingCustomRedactions,
      ),
    [
      appliedCustomRedactions,
      appliedRedactionFindingIds,
      pendingCustomRedactions,
      pendingRedactionFindingIds,
    ],
  )

  const hasUnappliedRootMappings = useMemo(
    () =>
      preview !== null &&
      hasPendingRootMappingChanges(appliedRootMappings, rootMappings),
    [appliedRootMappings, preview, rootMappings],
  )

  useEffect(() => {
    if (step !== 2 || !preview) return
    const timer = window.setInterval(() => setNowMs(Date.now()), 5000)
    return () => window.clearInterval(timer)
  }, [preview, step])

  const connectionsQuery = useQuery({
    queryKey: ['connections', 'active'],
    queryFn: () => connectionsApi.list({ includeArchived: false }),
    enabled: step === 2,
  })

  const jobQuery = useQuery({
    queryKey: ['transfer', activeJobId],
    queryFn: ({ signal }) =>
      transfersApi.get(activeJobId!, { includeDraftText: true }, signal),
    enabled: step === 3 && Boolean(activeJobId),
    refetchInterval: (query) => {
      const state = query.state.data?.state
      if (!state || ACTIVE_TRANSFER_STATES.has(state)) return 1500
      return false
    },
  })

  useEffect(() => {
    const job = jobQuery.data
    if (!job || !onCompleted) return
    if (
      TERMINAL_COMPLETION_STATES.has(job.state) &&
      completedNotifiedRef.current !== `${job.id}:${job.state_version}`
    ) {
      completedNotifiedRef.current = `${job.id}:${job.state_version}`
      onCompleted(job)
    }
  }, [jobQuery.data, onCompleted])

  useEffect(() => {
    if (step !== 1 || !effectiveSourceCwd?.trim()) return
    const controller = new AbortController()
    inspectAbortRef.current?.abort()
    inspectAbortRef.current = controller
    nativeChatsApi
      .inspectWorkspace(
        {
          path: effectiveSourceCwd.trim(),
          source_path: effectiveSourceCwd.trim(),
        },
        csrf,
        controller.signal,
      )
      .then((result) => {
        if (!controller.signal.aborted) {
          setInspection(result)
          setInspectionError(null)
        }
      })
      .catch((err) => {
        if (!controller.signal.aborted) {
          setInspectionError(describeError(err))
        }
      })
    return () => controller.abort()
  }, [csrf, effectiveSourceCwd, step])

  useEffect(() => {
    return () => {
      inspectAbortRef.current?.abort()
      previewAbortRef.current?.abort()
    }
  }, [])

  async function handleInspectWorkspace(pathToCheck: string) {
    const trimmed = pathToCheck.trim()
    if (!trimmed) {
      setInspection(null)
      setInspectionError('Укажите путь к целевой рабочей папке.')
      return
    }
    inspectAbortRef.current?.abort()
    const controller = new AbortController()
    inspectAbortRef.current = controller
    setInspectionPending(true)
    setInspectionError(null)
    try {
      const result = await nativeChatsApi.inspectWorkspace(
        { path: trimmed, source_path: effectiveSourceCwd || null },
        csrf,
        controller.signal,
      )
      if (!controller.signal.aborted) {
        setInspection(result)
      }
    } catch (err) {
      if (!controller.signal.aborted) {
        setInspectionError(describeError(err))
      }
    } finally {
      if (!controller.signal.aborted) {
        setInspectionPending(false)
      }
    }
  }

  interface PreviewSubmission {
    payload: TransferPreviewRequest
    sentFindingIds: Record<string, string[]>
    sentCustomRedactions: Record<string, TranscriptRedaction[]>
    sentRoots: Record<string, string>
    sentOperation: TransferOperation
    preserveDraftRedactions?: boolean
    resetRootsFromResponse?: boolean
  }

  function buildPreviewSubmission(overrides?: {
    operation?: TransferOperation
    redactFindingIds?: Record<string, string[]>
    redactions?: Record<string, TranscriptRedaction[]>
    mode?: TransferMode | null
    roots?: Record<string, string>
    preserveDraftRedactions?: boolean
    resetRootsFromResponse?: boolean
  }): PreviewSubmission | null {
    if (!resolvedSource.kind || !selectedTarget) return null
    const op = overrides?.operation ?? effectiveOperation
    const sessionIdsToSend =
      isProjectOperation && bindingOnly
        ? []
        : selectedSessionIds !== undefined
          ? checkedSessionIds
          : isProjectOperation
            ? projectSessionsQuery.isSuccess
              ? checkedSessionIds
              : null
            : null

    const sentFindingIds =
      overrides?.redactFindingIds ?? pendingRedactionFindingIds
    const sentCustomRedactions =
      overrides?.redactions ?? pendingCustomRedactions

    const rootsToSend = overrides?.roots ?? rootMappings
    const cleanedRoots: Record<string, string> = {}
    for (const [sid, path] of Object.entries(rootsToSend)) {
      if (path.trim()) cleanedRoots[sid] = path.trim()
    }

    const payload: TransferPreviewRequest = {
      operation: op,
      source_kind: resolvedSource.kind,
      source_profile_id: resolvedSource.profileId,
      source_project_id: effectiveSourceProjectId,
      source_cwd: effectiveSourceCwd,
      session_ids: sessionIdsToSend,
      target_kind: selectedTarget.kind,
      target_profile_id: selectedTarget.profileId,
      target_workspace_path: targetWorkspacePath.trim() || null,
      requested_mode:
        overrides?.mode !== undefined
          ? overrides.mode
          : op === 'continue_in'
            ? (selectedMode ?? 'context_handoff')
            : selectedMode,
      include_tool_excerpts: includeToolExcerpts,
      include_attachments: includeAttachments,
      conflict_resolution: defaultConflictResolution,
      redact_finding_ids:
        Object.keys(sentFindingIds).length > 0 ? sentFindingIds : undefined,
      redactions:
        Object.keys(sentCustomRedactions).length > 0
          ? sentCustomRedactions
          : undefined,
      root_mappings:
        Object.keys(cleanedRoots).length > 0 ? cleanedRoots : undefined,
    }

    return {
      payload,
      sentFindingIds,
      sentCustomRedactions,
      sentRoots: cleanedRoots,
      sentOperation: op,
      preserveDraftRedactions: overrides?.preserveDraftRedactions,
      resetRootsFromResponse: overrides?.resetRootsFromResponse,
    }
  }

  const previewMutation = useMutation({
    mutationFn: async (submission: PreviewSubmission) => {
      previewAbortRef.current?.abort()
      const controller = new AbortController()
      previewAbortRef.current = controller
      return transfersApi.preview(submission.payload, csrf, controller.signal)
    },
    onSuccess: (response, submission) => {
      const redactionCheck = findUnappliedRequestedRedactions(
        response,
        submission.sentFindingIds,
        submission.sentCustomRedactions,
      )
      setPreview(response)
      setRedactionApplyFailed(redactionCheck.failed)
      setPreviewError(null)
      setEffectiveOperation(response.operation)
      setSelectedMode((prev) => {
        if (
          submission.payload.requested_mode &&
          response.available_modes.includes(submission.payload.requested_mode)
        ) {
          return submission.payload.requested_mode
        }
        if (prev && response.available_modes.includes(prev)) return prev
        return resolveInitialSelectedMode(response, response.operation)
      })
      const nextConflicts: Record<string, ConflictResolution> = {}
      const nextRoots: Record<string, string> =
        submission.resetRootsFromResponse ? {} : { ...submission.sentRoots }
      for (const item of response.items ?? []) {
        nextConflicts[item.source_session_id] =
          conflictResolutions[item.source_session_id] ??
          item.conflict_resolution ??
          defaultConflictResolution
        if (item.target_cwd && !nextRoots[item.source_session_id]) {
          nextRoots[item.source_session_id] = item.target_cwd
        }
      }
      setConflictResolutions(nextConflicts)
      setRootMappings(nextRoots)
      setAppliedRootMappings(nextRoots)
      if (redactionCheck.failed) {
        if (!submission.preserveDraftRedactions) {
          setPendingRedactionFindingIds(submission.sentFindingIds)
          setPendingCustomRedactions(submission.sentCustomRedactions)
        }
      } else {
        setAppliedRedactionFindingIds(submission.sentFindingIds)
        setAppliedCustomRedactions(submission.sentCustomRedactions)
        if (!submission.preserveDraftRedactions) {
          setPendingRedactionFindingIds(submission.sentFindingIds)
          setPendingCustomRedactions(submission.sentCustomRedactions)
          setSelectedRedactions({})
        }
      }
      setStep(2)
    },
    onError: (err) => {
      setPreviewError(describeError(err))
    },
  })

  const probeCapabilitiesMutation = useMutation({
    mutationFn: async (profileIds: string[]) => {
      const results: Array<{
        profileId: string
        report: HarnessCapabilityReport
      }> = []
      for (const profileId of profileIds) {
        const report = await transfersApi.probeCapabilities(profileId, csrf)
        results.push({ profileId, report })
      }
      return results
    },
    onSuccess: (results) => {
      for (const { profileId, report } of results) {
        queryClient.setQueryData(['harness_capabilities', profileId], report)
        void queryClient.invalidateQueries({
          queryKey: ['harness_capabilities', profileId],
        })
        void queryClient.invalidateQueries({
          queryKey: ['harness-capabilities', profileId],
        })
      }
      void queryClient.invalidateQueries({ queryKey: ['harnesses'] })
      void queryClient.invalidateQueries({ queryKey: ['installed_harnesses'] })
      setPreviewError(null)
      const submission =
        step === 2
          ? buildPreviewSubmission({
              redactFindingIds: appliedRedactionFindingIds,
              redactions: appliedCustomRedactions,
              preserveDraftRedactions: true,
            })
          : buildPreviewSubmission({
              operation: initialOperation,
              redactFindingIds: {},
              redactions: {},
              roots: {},
              mode: null,
              resetRootsFromResponse: true,
            })
      if (submission) {
        previewMutation.mutate(submission)
      }
    },
    onError: (err) => {
      setPreviewError(describeError(err))
    },
  })

  const createMutation = useMutation({
    mutationFn: (payload: ApiSchemas['TransferCreateRequest']) =>
      transfersApi.create(payload, csrf),
    onSuccess: (job) => {
      setActionError(null)
      setActiveJobId(job.id)
      queryClient.setQueryData(['transfer', job.id], job)
      void queryClient.invalidateQueries({ queryKey: ['transfers'] })
      setStep(3)
    },
    onError: (err) => {
      setPreviewError(describeError(err))
    },
  })

  const actionMutation = useMutation({
    mutationFn: (payload: TransferActionRequest) =>
      transfersApi.action(activeJobId!, payload, csrf),
    onSuccess: (updatedJob) => {
      setActionError(null)
      queryClient.setQueryData(['transfer', updatedJob.id], updatedJob)
      void queryClient.invalidateQueries({ queryKey: ['transfers'] })
    },
    onError: (err) => {
      setActionError(describeError(err))
    },
  })

  function handleRequestFreshPreview() {
    const submission = buildPreviewSubmission({
      operation: initialOperation,
      redactFindingIds: {},
      redactions: {},
      roots: {},
      mode: null,
      resetRootsFromResponse: true,
    })
    if (!submission) {
      setPreviewError('Выберите источник и профиль назначения.')
      return
    }
    setEffectiveOperation(initialOperation)
    setSelectedMode(null)
    setAppliedRedactionFindingIds({})
    setAppliedCustomRedactions({})
    setPendingRedactionFindingIds({})
    setPendingCustomRedactions({})
    setSelectedRedactions({})
    setRedactionApplyFailed(false)
    setRootMappings({})
    setAppliedRootMappings({})
    setPreviewError(null)
    previewMutation.mutate(submission)
  }

  function handleRecalculatePreview() {
    const submission = buildPreviewSubmission({
      redactFindingIds: pendingRedactionFindingIds,
      redactions: pendingCustomRedactions,
    })
    if (!submission) {
      setPreviewError('Выберите источник и профиль назначения.')
      return
    }
    setPreviewError(null)
    previewMutation.mutate(submission)
  }

  function handleRedactAllSecrets() {
    if (!preview) return
    const nextPayload = computeRedactAllPayload(
      preview,
      appliedRedactionFindingIds,
      appliedCustomRedactions,
      pendingRedactionFindingIds,
      pendingCustomRedactions,
    )
    const submission = buildPreviewSubmission({
      redactFindingIds: nextPayload.findingIds,
      redactions: nextPayload.customRedactions,
    })
    if (submission) {
      previewMutation.mutate(submission)
    }
  }

  function handleSelectMode(mode: TransferMode) {
    setSelectedMode(mode)
    if (initialOperation.startsWith('move_')) {
      const nextOp: TransferOperation =
        mode === 'full_import' ? initialOperation : 'continue_in'
      setEffectiveOperation(nextOp)
      if (preview && preview.operation !== nextOp) {
        const submission = buildPreviewSubmission({
          operation: nextOp,
          mode,
          redactFindingIds: appliedRedactionFindingIds,
          redactions: appliedCustomRedactions,
          preserveDraftRedactions: true,
        })
        if (submission) {
          previewMutation.mutate(submission)
        }
      }
    }
  }

  function handleToggleFindingRedaction(
    sid: string,
    findingId: string,
    enabled: boolean,
  ) {
    const currentItem = selectedRedactions[sid] ?? {}
    const current = currentItem[findingId] ?? {
      enabled: false,
      replacementText: DEFAULT_REDACTION_PLACEHOLDER,
    }
    const next: Record<string, Record<string, CustomRedactionDraft>> = {
      ...selectedRedactions,
      [sid]: {
        ...currentItem,
        [findingId]: { ...current, enabled },
      },
    }
    const computed = computePendingRedactions(
      appliedRedactionFindingIds,
      appliedCustomRedactions,
      next,
      preview,
    )
    setSelectedRedactions(next)
    setPendingRedactionFindingIds(computed.findingIds)
    setPendingCustomRedactions(computed.customRedactions)
  }

  function handleChangeFindingReplacement(
    sid: string,
    findingId: string,
    replacementText: string,
  ) {
    const currentItem = selectedRedactions[sid] ?? {}
    const current = currentItem[findingId] ?? {
      enabled: true,
      replacementText: DEFAULT_REDACTION_PLACEHOLDER,
    }
    const next: Record<string, Record<string, CustomRedactionDraft>> = {
      ...selectedRedactions,
      [sid]: {
        ...currentItem,
        [findingId]: { ...current, replacementText },
      },
    }
    const computed = computePendingRedactions(
      appliedRedactionFindingIds,
      appliedCustomRedactions,
      next,
      preview,
    )
    setSelectedRedactions(next)
    setPendingRedactionFindingIds(computed.findingIds)
    setPendingCustomRedactions(computed.customRedactions)
  }

  function handleProbeCapabilities() {
    const targets =
      unverifiedProfileIdsFromReports.length > 0
        ? unverifiedProfileIdsFromReports
        : allNonIdeProfileIds
    if (targets.length === 0) return
    probeCapabilitiesMutation.mutate(targets)
  }

  function handleConfirmCreate() {
    if (
      !preview ||
      !selectedMode ||
      hasUnappliedRedactions ||
      redactionApplyFailed ||
      previewHasRedactionNotApplied(preview) ||
      hasUnappliedRootMappings ||
      (preview.operation.startsWith('move_') &&
        (selectedMode !== 'full_import' ||
          preview.archive_eligible === false ||
          Boolean(preview.limited_export)))
    ) {
      return
    }
    const cleanedRoots: Record<string, string> = {}
    for (const [sid, path] of Object.entries(rootMappings)) {
      if (path.trim()) cleanedRoots[sid] = path.trim()
    }
    createMutation.mutate({
      preview_id: preview.preview_id,
      preview_checksum: preview.checksum,
      mode: selectedMode,
      idempotency_key: makeIdempotencyKey(),
      conflict_resolutions:
        Object.keys(conflictResolutions).length > 0
          ? conflictResolutions
          : null,
      root_mappings: Object.keys(cleanedRoots).length > 0 ? cleanedRoots : null,
      confirm_empty_binding_only: confirmEmptyBindingOnly,
    })
  }

  const busy = createMutation.isPending
  const showStep1ProbeBanner = unverifiedProfileIdsFromReports.length > 0
  const showStep2ProbeAction =
    allNonIdeProfileIds.length > 0 &&
    (unverifiedProfileIdsFromReports.length > 0 ||
      (preview !== null && previewHasUnverifiedCapabilityIssue(preview)))

  return (
    <Modal onClose={onClose} busy={busy} labelledBy={titleId}>
      <div className="dialog wide">
        <header>
          <h3 id={titleId}>
            {TRANSFER_OPERATION_LABELS[effectiveOperation]} · Шаг {step} из 3
          </h3>
          <button type="button" className="quiet" onClick={onClose}>
            Закрыть
          </button>
        </header>

        {step === 1 && (
          <div
            style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}
          >
            {sourceKind === 'all' && (
              <label>
                Источник операции (режим «Все»)
                <select
                  value={selectedSourceKey}
                  onChange={(event) => {
                    const nextKey = event.target.value
                    setSelectedSourceKey(nextKey)
                    setCheckedSessionIdsBySource({})
                    setBindingOnly(false)
                    setPreview(null)
                    setPreviewError(null)
                    setRedactionApplyFailed(false)
                    const nextOpt = availableSources.find(
                      (opt) =>
                        sourceOptionKey(opt.sourceKind, opt.profileId) ===
                        nextKey,
                    )
                    if (nextOpt?.cwd && !targetWorkspacePath.trim()) {
                      setTargetWorkspacePath(nextOpt.cwd)
                    }
                  }}
                >
                  <option value="">Выберите источник…</option>
                  {availableSources.map((src) => {
                    const key = sourceOptionKey(src.sourceKind, src.profileId)
                    return (
                      <option key={key} value={key}>
                        {src.label}
                      </option>
                    )
                  })}
                </select>
              </label>
            )}

            <label>
              Профиль назначения
              <select
                value={targetKey}
                onChange={(event) => setTargetKey(event.target.value)}
              >
                {targetOptions.map((opt) => (
                  <option key={opt.key} value={opt.key}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </label>

            {showStep1ProbeBanner && (
              <div className="council-degraded-banner" role="status">
                <strong>Возможности переноса профиля ещё не проверены</strong>
                <p style={{ margin: '4px 0 8px' }}>
                  Для выбранного профиля не выполнена проверка возможностей
                  переноса. Запустите проверку прямо сейчас, чтобы
                  разблокировать доступные режимы.
                </p>
                <div className="council-actions">
                  <button
                    type="button"
                    className="primary"
                    disabled={
                      probeCapabilitiesMutation.isPending ||
                      previewMutation.isPending ||
                      !csrf
                    }
                    onClick={handleProbeCapabilities}
                  >
                    {probeCapabilitiesMutation.isPending
                      ? 'Проверка возможностей переноса…'
                      : 'Проверить возможности переноса'}
                  </button>
                </div>
              </div>
            )}

            <label>
              Целевая рабочая папка
              <div className="input-row">
                <input
                  type="text"
                  value={targetWorkspacePath}
                  placeholder="Путь к рабочей папке проекта"
                  onChange={(event) =>
                    setTargetWorkspacePath(event.target.value)
                  }
                />
                <button
                  type="button"
                  className="quiet"
                  disabled={inspectionPending || !targetWorkspacePath.trim()}
                  onClick={() =>
                    void handleInspectWorkspace(targetWorkspacePath)
                  }
                >
                  {inspectionPending ? 'Проверка…' : 'Проверить папку'}
                </button>
              </div>
            </label>

            {inspectionError && <p className="error">{inspectionError}</p>}

            {inspection && (
              <div className="probe-summary">
                <strong>Состояние рабочей папки</strong>
                <div className="muted">
                  Канонический путь:{' '}
                  <code>{inspection.inspection.canonical_path}</code>{' '}
                  {inspection.inspection.exists
                    ? '(существует)'
                    : '(не найдена)'}
                </div>
                <div className="muted">
                  Git-ветка: {inspection.inspection.git_branch ?? '—'} · HEAD:{' '}
                  <code>{shortHash(inspection.inspection.git_head_sha)}</code> ·{' '}
                  {inspection.inspection.git_dirty
                    ? 'Есть незакоммиченные правки'
                    : 'Чистое рабочее дерево'}
                </div>
                {inspection.inspection.matched_local_project_name && (
                  <div className="muted">
                    Локальный проект:{' '}
                    <strong>
                      {inspection.inspection.matched_local_project_name}
                    </strong>
                  </div>
                )}
                {(inspection.inspection.occupied_worktrees?.length ?? 0) >
                  0 && (
                  <div className="muted">
                    Занятые worktree:{' '}
                    {inspection.inspection.occupied_worktrees!.join(', ')}
                  </div>
                )}
                {inspection.comparison &&
                  (inspection.comparison.root_differs ||
                    inspection.comparison.branch_differs ||
                    inspection.comparison.head_differs ||
                    !inspection.comparison.same_directory) && (
                    <div
                      className="council-degraded-banner"
                      style={{ marginTop: '6px' }}
                    >
                      Выбрана другая рабочая папка или ревизия Git
                      {inspection.comparison.root_differs
                        ? ' (другой корень репозитория)'
                        : ''}
                      {inspection.comparison.branch_differs
                        ? ' (другая ветка)'
                        : ''}
                      {inspection.comparison.head_differs
                        ? ' (другой коммит HEAD)'
                        : ''}
                      . Пути в старых сообщениях сохраняются как исторические
                      данные.
                    </div>
                  )}
              </div>
            )}

            {isProjectOperation && (
              <div className="probe-summary">
                <label className="checkbox-row">
                  <input
                    type="checkbox"
                    checked={bindingOnly}
                    onChange={(event) => setBindingOnly(event.target.checked)}
                  />
                  <span>Перенести только привязку к папке (без чатов)</span>
                </label>
                {!bindingOnly &&
                  shouldFetchProjectSessions &&
                  projectSessionsQuery.isLoading && (
                    <p className="muted" style={{ margin: '6px 0 0' }}>
                      Загрузка списка чатов проекта…
                    </p>
                  )}
                {!bindingOnly &&
                  shouldFetchProjectSessions &&
                  projectSessionsQuery.isError && (
                    <p className="error" style={{ margin: '6px 0 0' }}>
                      Не удалось загрузить чаты проекта:{' '}
                      {describeError(projectSessionsQuery.error)}
                    </p>
                  )}
                {!bindingOnly &&
                  shouldFetchProjectSessions &&
                  projectSessionsQuery.isSuccess &&
                  projectSessionOptions.length === 0 && (
                    <p className="muted" style={{ margin: '6px 0 0' }}>
                      В проекте нет активных основных чатов. Будет перенесена
                      только привязка к папке.
                    </p>
                  )}
                {!bindingOnly && projectSessionOptions.length > 0 && (
                  <div style={{ marginTop: '8px' }}>
                    <div
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'center',
                        gap: '8px',
                        flexWrap: 'wrap',
                      }}
                    >
                      <span className="muted">
                        Выбрано чатов: {checkedSessionIds.length} из{' '}
                        {projectSessionOptions.length}
                      </span>
                      <div className="council-actions" style={{ marginTop: 0 }}>
                        <button
                          type="button"
                          className="quiet"
                          onClick={() =>
                            setCheckedSessionIdsForCurrentSource(() =>
                              projectSessionOptions.map((opt) => opt.id),
                            )
                          }
                        >
                          Выбрать все
                        </button>
                        <button
                          type="button"
                          className="quiet"
                          onClick={() =>
                            setCheckedSessionIdsForCurrentSource(() => [])
                          }
                        >
                          Снять все
                        </button>
                      </div>
                    </div>
                    <div
                      style={{
                        maxHeight: '220px',
                        overflowY: 'auto',
                        display: 'flex',
                        flexDirection: 'column',
                        gap: '4px',
                        marginTop: '6px',
                      }}
                    >
                      {projectSessionOptions.map((opt) => (
                        <label key={opt.id} className="checkbox-row">
                          <input
                            type="checkbox"
                            checked={checkedSessionIds.includes(opt.id)}
                            onChange={(event) =>
                              setCheckedSessionIdsForCurrentSource((prev) =>
                                event.target.checked
                                  ? [...new Set([...prev, opt.id])]
                                  : prev.filter((id) => id !== opt.id),
                              )
                            }
                          />
                          <span>
                            {opt.title}
                            {opt.title !== opt.id ? (
                              <>
                                {' '}
                                (<code className="muted">{opt.id}</code>)
                              </>
                            ) : null}
                          </span>
                        </label>
                      ))}
                    </div>
                    {initialOperation === 'move_project' &&
                      checkedSessionIds.length <
                        projectSessionOptions.length && (
                        <div
                          className="council-degraded-banner"
                          role="status"
                          style={{ marginTop: '8px' }}
                        >
                          При частичном переносе привязка исходного проекта
                          останется видимой для оставшихся активных чатов.
                        </div>
                      )}
                  </div>
                )}
              </div>
            )}

            <div className="probe-summary">
              <strong>Параметры переноса</strong>
              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={includeToolExcerpts}
                  onChange={(event) =>
                    setIncludeToolExcerpts(event.target.checked)
                  }
                />
                <span>
                  Включить очищенные выдержки инструментов (справочный текст)
                </span>
              </label>
              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={includeAttachments}
                  onChange={(event) =>
                    setIncludeAttachments(event.target.checked)
                  }
                />
                <span>Включить вложения и изображения (при поддержке)</span>
              </label>
              <label style={{ marginTop: '6px' }}>
                Поведение при совпадении названий по умолчанию
                <select
                  value={defaultConflictResolution}
                  onChange={(event) =>
                    setDefaultConflictResolution(
                      event.target.value as ConflictResolution,
                    )
                  }
                >
                  {CONFLICT_RESOLUTIONS.map((res) => (
                    <option key={res} value={res}>
                      {CONFLICT_RESOLUTION_LABELS[res]}
                    </option>
                  ))}
                </select>
              </label>
            </div>

            {previewError && (
              <p className="error" role="alert">
                {previewError}
              </p>
            )}

            <footer>
              <button type="button" className="quiet" onClick={onClose}>
                Отмена
              </button>
              <button
                type="button"
                className="primary"
                disabled={
                  previewMutation.isPending ||
                  probeCapabilitiesMutation.isPending ||
                  (shouldFetchProjectSessions &&
                    projectSessionsQuery.isLoading) ||
                  !resolvedSource.kind ||
                  !selectedTarget
                }
                onClick={handleRequestFreshPreview}
              >
                {previewMutation.isPending
                  ? 'Подготовка…'
                  : 'Показать предпросмотр'}
              </button>
            </footer>
          </div>
        )}

        {step === 2 && preview && (
          <TransferPreviewStep
            operation={effectiveOperation}
            preview={preview}
            selectedMode={selectedMode}
            onSelectMode={handleSelectMode}
            conflictResolutions={conflictResolutions}
            onChangeConflictResolution={(sid, resolution) =>
              setConflictResolutions((prev) => ({ ...prev, [sid]: resolution }))
            }
            rootMappings={rootMappings}
            onChangeRootMapping={(sid, path) =>
              setRootMappings((prev) => ({ ...prev, [sid]: path }))
            }
            selectedRedactions={selectedRedactions}
            onToggleFindingRedaction={handleToggleFindingRedaction}
            onChangeFindingReplacement={handleChangeFindingReplacement}
            onRedactAllSecrets={handleRedactAllSecrets}
            confirmEmptyBindingOnly={confirmEmptyBindingOnly}
            onChangeConfirmEmptyBindingOnly={setConfirmEmptyBindingOnly}
            onRecalculate={handleRecalculatePreview}
            onBack={() => setStep(1)}
            onConfirm={handleConfirmCreate}
            recalculating={previewMutation.isPending}
            submitting={createMutation.isPending}
            hasUnappliedRedactions={hasUnappliedRedactions}
            redactionApplyFailed={redactionApplyFailed}
            hasUnappliedRootMappings={hasUnappliedRootMappings}
            showProbeCapabilitiesAction={showStep2ProbeAction}
            probingCapabilities={probeCapabilitiesMutation.isPending}
            onProbeCapabilities={
              allNonIdeProfileIds.length > 0
                ? handleProbeCapabilities
                : undefined
            }
            isPreviewExpired={
              Number.isFinite(preview.expires_at) &&
              preview.expires_at * (preview.expires_at > 1e12 ? 1 : 1000) <
                nowMs
            }
            errorMessage={previewError}
            connections={connectionsQuery.data ?? []}
            onRequestSummary={({
              sessionId,
              providerProfileId,
              model,
              customInstruction,
            }) =>
              transfersApi.summarize(
                {
                  preview_id: preview.preview_id,
                  session_id: sessionId,
                  provider_profile_id: providerProfileId,
                  model,
                  custom_instruction: customInstruction ?? null,
                },
                csrf,
              )
            }
          />
        )}

        {step === 3 && (
          <>
            {jobQuery.isLoading && (
              <p className="muted">Загрузка статуса переноса…</p>
            )}
            {jobQuery.isError && (
              <p className="error" role="alert">
                {describeError(jobQuery.error)}
              </p>
            )}
            {jobQuery.data && (
              <TransferExecutionStep
                job={jobQuery.data}
                actionPending={actionMutation.isPending}
                errorMessage={actionError}
                draftTexts={draftTexts}
                onChangeDraftText={(itemId, value) =>
                  setDraftTexts((prev) => ({ ...prev, [itemId]: value }))
                }
                onAction={(payload) => actionMutation.mutate(payload)}
                onOpenTarget={onOpenTarget}
                onLoadSnapshot={(snapshotId) =>
                  transfersApi.getSnapshot(snapshotId)
                }
                onDeleteSnapshot={async (snapshotId) => {
                  await transfersApi.deleteSnapshot(snapshotId, csrf)
                }}
                onClose={onClose}
              />
            )}
          </>
        )}
      </div>
    </Modal>
  )
}

export function TransferWizardModal({
  open,
  ...props
}: TransferWizardModalProps) {
  if (!open) return null
  const identityKey = [
    props.existingJobId ?? 'new',
    props.initialOperation,
    props.sourceKind,
    props.sourceProfileId ?? '',
    props.sourceProjectId ?? '',
    props.sourceCwd ?? '',
    (props.availableSources ?? [])
      .map(
        (src) =>
          `${src.sourceKind}:${src.profileId ?? ''}:${src.projectId ?? ''}`,
      )
      .join(','),
    (props.selectedSessionIds ?? []).join(','),
  ].join('|')
  return <TransferWizardContent key={identityKey} {...props} />
}
