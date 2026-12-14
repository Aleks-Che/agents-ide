import { request } from './client'
import type { ApiSchemas } from './generated'

export type TransferPreviewRequest = ApiSchemas['TransferPreviewRequest']
export type TransferPreviewResponse = ApiSchemas['TransferPreviewResponse']
export type TransferPreviewItem = ApiSchemas['TransferPreviewItem']
export type TransferCreateRequest = ApiSchemas['TransferCreateRequest']
export type TransferJobSummary = ApiSchemas['TransferJobSummary']
export type TransferJobDetail = ApiSchemas['TransferJobDetail']
export type TransferItemDetail = ApiSchemas['TransferItemDetail']
export type TransferActionRequest = ApiSchemas['TransferActionRequest']
export type TransferActivityInfo = ApiSchemas['TransferActivityInfo']
export type TransferConflictInfo = ApiSchemas['TransferConflictInfo']
export type SecretFinding = ApiSchemas['SecretFinding']
export type TranscriptRedaction = ApiSchemas['TranscriptRedaction']
export type TranscriptLoss = ApiSchemas['TranscriptLoss']
export type TranscriptExcluded = ApiSchemas['TranscriptExcluded']
export type WorkspaceDiffInfo = ApiSchemas['WorkspaceDiffInfo']
export type SavedSnapshotResponse = ApiSchemas['SavedSnapshotResponse']
export type SnapshotDeleteResponse = ApiSchemas['SnapshotDeleteResponse']
export type TransferSummaryRequest = ApiSchemas['TransferSummaryRequest']
export type TransferSummaryResponse = ApiSchemas['TransferSummaryResponse']
export type HarnessCapabilityReport = ApiSchemas['HarnessCapabilityReport']

export type TransferOperation = TransferPreviewRequest['operation']
export type TransferMode = TransferCreateRequest['mode']
export type ConflictResolution = NonNullable<
  TransferPreviewRequest['conflict_resolution']
>

export interface TransferListQuery {
  limit?: number
  state?: string | null
}

export interface TransferGetQuery {
  includeDraftText?: boolean
}

export const ACTIVE_TRANSFER_STATES = new Set<string>([
  'queued',
  'running',
  'archiving',
  'restoring',
])

export const SOURCE_KIND_LABELS: Record<
  'ide' | 'codex' | 'opencode' | 'antigravity',
  string
> = {
  ide: 'Agents IDE',
  codex: 'Codex',
  opencode: 'OpenCode',
  antigravity: 'Antigravity',
}

export const TRANSFER_OPERATION_LABELS: Record<TransferOperation, string> = {
  copy_chat: 'Копировать чат',
  copy_chats: 'Копировать чаты',
  copy_project: 'Копировать проект',
  move_chat: 'Перенести чат',
  move_chats: 'Перенести чаты',
  move_project: 'Перенести проект',
  continue_in: 'Продолжить в…',
}

export const TRANSFER_MODE_LABELS: Record<TransferMode, string> = {
  full_import: 'Полный импорт с историей',
  context_handoff: 'Продолжить с контекстом',
  first_message_draft: 'Черновик первого сообщения',
}

export const CONFLICT_RESOLUTION_LABELS: Record<ConflictResolution, string> = {
  suffix: 'Добавить суффикс',
  open_existing: 'Открыть существующую копию',
  skip: 'Пропустить',
  new_copy: 'Создать новую копию',
}

export const TRANSFER_JOB_STATE_LABELS: Record<string, string> = {
  queued: 'В очереди',
  running: 'Выполняется',
  completed: 'Завершено',
  draft_ready: 'Черновик готов',
  awaiting_archive_confirmation: 'Ожидает подтверждения архива',
  archiving: 'Архивирование',
  archived: 'Оригиналы архивированы',
  restoring: 'Восстановление',
  restored: 'Оригиналы восстановлены',
  needs_reconciliation: 'Нужна сверка',
  partial_failure: 'Частичная ошибка',
  failed: 'Ошибка',
  cancelled: 'Остановлено',
}

export const TRANSFER_ITEM_STATE_LABELS: Record<string, string> = {
  pending: 'Ожидает',
  writing: 'Запись',
  verifying: 'Проверка',
  verified: 'Проверено',
  draft_ready: 'Черновик готов',
  needs_reconciliation: 'Нужна сверка',
  failed: 'Ошибка',
  skipped: 'Пропущено',
  cancelled: 'Отменено',
}

export const TRANSFER_ARCHIVE_STATE_LABELS: Record<string, string> = {
  none: 'Не архивировалось',
  blocked: 'Архив заблокирован',
  archived: 'Архивировано',
  archive_failed: 'Ошибка архивирования',
  restored: 'Восстановлено',
  restore_failed: 'Ошибка восстановления',
}

export function formatTransferTimestamp(
  value: number | null | undefined,
): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return '—'
  }
  const ms = value > 1e12 ? value : value * 1000
  const date = new Date(ms)
  if (Number.isNaN(date.getTime())) return '—'
  return date.toLocaleString('ru-RU', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}

function withSignal(signal?: AbortSignal): RequestInit {
  return signal ? { signal } : {}
}

export const transfersApi = {
  preview(
    body: TransferPreviewRequest,
    csrf: string,
    signal?: AbortSignal,
  ): Promise<TransferPreviewResponse> {
    return request<TransferPreviewResponse>(
      '/transfers/preview',
      { method: 'POST', body: JSON.stringify(body), ...withSignal(signal) },
      csrf,
    )
  },

  create(
    body: TransferCreateRequest,
    csrf: string,
  ): Promise<TransferJobDetail> {
    return request<TransferJobDetail>(
      '/transfers',
      { method: 'POST', body: JSON.stringify(body) },
      csrf,
    )
  },

  list(
    query: TransferListQuery = {},
    signal?: AbortSignal,
  ): Promise<TransferJobSummary[]> {
    const params = new URLSearchParams()
    if (query.limit !== undefined) params.set('limit', String(query.limit))
    if (query.state) params.set('state', query.state)
    const search = params.toString()
    return request<TransferJobSummary[]>(
      `/transfers${search ? `?${search}` : ''}`,
      withSignal(signal),
    )
  },

  get(
    transferId: string,
    query: TransferGetQuery = {},
    signal?: AbortSignal,
  ): Promise<TransferJobDetail> {
    const params = new URLSearchParams()
    if (query.includeDraftText !== undefined) {
      params.set(
        'include_draft_text',
        query.includeDraftText ? 'true' : 'false',
      )
    }
    const search = params.toString()
    return request<TransferJobDetail>(
      `/transfers/${encodeURIComponent(transferId)}${search ? `?${search}` : ''}`,
      withSignal(signal),
    )
  },

  action(
    transferId: string,
    body: TransferActionRequest,
    csrf: string,
  ): Promise<TransferJobDetail> {
    return request<TransferJobDetail>(
      `/transfers/${encodeURIComponent(transferId)}/actions`,
      { method: 'POST', body: JSON.stringify(body) },
      csrf,
    )
  },

  getSnapshot(
    snapshotId: string,
    signal?: AbortSignal,
  ): Promise<SavedSnapshotResponse> {
    return request<SavedSnapshotResponse>(
      `/transfers/snapshots/${encodeURIComponent(snapshotId)}`,
      withSignal(signal),
    )
  },

  deleteSnapshot(
    snapshotId: string,
    csrf: string,
  ): Promise<SnapshotDeleteResponse> {
    return request<SnapshotDeleteResponse>(
      `/transfers/snapshots/${encodeURIComponent(snapshotId)}`,
      { method: 'DELETE' },
      csrf,
    )
  },

  summarize(
    body: TransferSummaryRequest,
    csrf: string,
  ): Promise<TransferSummaryResponse> {
    return request<TransferSummaryResponse>(
      '/transfers/summarize',
      { method: 'POST', body: JSON.stringify(body) },
      csrf,
    )
  },

  probeCapabilities(
    profileId: string,
    csrf: string,
  ): Promise<HarnessCapabilityReport> {
    return request<HarnessCapabilityReport>(
      `/harness_profiles/${encodeURIComponent(profileId)}/capabilities/transfer_probe`,
      { method: 'POST' },
      csrf,
    )
  },
}
