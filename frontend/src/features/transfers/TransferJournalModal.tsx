import { useId, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { describeError } from '../../api/projects'
import {
  ACTIVE_TRANSFER_STATES,
  SOURCE_KIND_LABELS,
  TRANSFER_JOB_STATE_LABELS,
  TRANSFER_MODE_LABELS,
  TRANSFER_OPERATION_LABELS,
  formatTransferTimestamp,
  transfersApi,
  type TransferActionRequest,
  type TransferJobSummary,
} from '../../api/transfers'
import { Modal } from '../../app/Modal'
import { useCsrfToken } from '../../app/session'
import {
  TransferExecutionStep,
  type TransferTargetLink,
} from './TransferWizardModal'

export interface TransferJournalModalProps {
  open: boolean
  onClose: () => void
  onSelectJob: (jobId: string) => void
  onOpenTarget?: (target: TransferTargetLink) => void
}

const STATE_FILTER_OPTIONS: Array<{ value: string; label: string }> = [
  { value: '', label: 'Все состояния' },
  { value: 'running', label: 'Выполняется' },
  { value: 'draft_ready', label: 'Черновик готов' },
  {
    value: 'awaiting_archive_confirmation',
    label: 'Ожидает подтверждения архива',
  },
  { value: 'needs_reconciliation', label: 'Нужна сверка' },
  { value: 'partial_failure', label: 'Частичная ошибка' },
  { value: 'failed', label: 'Ошибка' },
  { value: 'completed', label: 'Завершено' },
  { value: 'archived', label: 'Оригиналы архивированы' },
  { value: 'restored', label: 'Оригиналы восстановлены' },
  { value: 'cancelled', label: 'Остановлено' },
]

function JournalJobInlinePanel({
  jobId,
  onOpenTarget,
  onCollapse,
}: {
  jobId: string
  onOpenTarget?: (target: TransferTargetLink) => void
  onCollapse: () => void
}) {
  const csrf = useCsrfToken()
  const queryClient = useQueryClient()
  const [draftTexts, setDraftTexts] = useState<Record<string, string>>({})
  const [actionError, setActionError] = useState<string | null>(null)

  const detailQuery = useQuery({
    queryKey: ['transfer', jobId],
    queryFn: ({ signal }) =>
      transfersApi.get(jobId, { includeDraftText: true }, signal),
    refetchInterval: (query) => {
      const state = query.state.data?.state
      if (!state || ACTIVE_TRANSFER_STATES.has(state)) return 2000
      return false
    },
  })

  const actionMutation = useMutation({
    mutationFn: (payload: TransferActionRequest) =>
      transfersApi.action(jobId, payload, csrf),
    onSuccess: (updatedJob) => {
      setActionError(null)
      queryClient.setQueryData(['transfer', updatedJob.id], updatedJob)
      void queryClient.invalidateQueries({ queryKey: ['transfers'] })
    },
    onError: (err) => {
      setActionError(describeError(err))
    },
  })

  if (detailQuery.isLoading) {
    return <p className="muted">Загрузка деталей операции…</p>
  }
  if (detailQuery.isError) {
    return (
      <p className="error" role="alert">
        {describeError(detailQuery.error)}
      </p>
    )
  }
  if (!detailQuery.data) return null

  return (
    <div style={{ marginTop: '8px' }}>
      <TransferExecutionStep
        job={detailQuery.data}
        actionPending={actionMutation.isPending}
        errorMessage={actionError}
        draftTexts={draftTexts}
        onChangeDraftText={(itemId, value) =>
          setDraftTexts((prev) => ({ ...prev, [itemId]: value }))
        }
        onAction={(payload) => actionMutation.mutate(payload)}
        onOpenTarget={onOpenTarget}
        onLoadSnapshot={(snapshotId) => transfersApi.getSnapshot(snapshotId)}
        onDeleteSnapshot={async (snapshotId) => {
          await transfersApi.deleteSnapshot(snapshotId, csrf)
        }}
        onClose={onCollapse}
      />
    </div>
  )
}

function TransferJournalContent({
  onClose,
  onSelectJob,
  onOpenTarget,
}: Omit<TransferJournalModalProps, 'open'>) {
  const titleId = useId()
  const [stateFilter, setStateFilter] = useState<string>('')
  const [expandedJobId, setExpandedJobId] = useState<string | null>(null)

  const listQuery = useQuery({
    queryKey: ['transfers', 'list', stateFilter],
    queryFn: ({ signal }) =>
      transfersApi.list({ limit: 50, state: stateFilter || null }, signal),
    refetchInterval: (query) => {
      const jobs = query.state.data ?? []
      return jobs.some((job) => ACTIVE_TRANSFER_STATES.has(job.state))
        ? 2500
        : false
    },
  })

  const jobs: TransferJobSummary[] = listQuery.data ?? []

  return (
    <Modal onClose={onClose} labelledBy={titleId}>
      <div className="dialog wide">
        <header>
          <h3 id={titleId}>Журнал переносов</h3>
          <button type="button" className="quiet" onClick={onClose}>
            Закрыть
          </button>
        </header>

        <div className="observation-filters">
          <label>
            Фильтр по состоянию
            <select
              value={stateFilter}
              onChange={(event) => {
                setStateFilter(event.target.value)
                setExpandedJobId(null)
              }}
            >
              {STATE_FILTER_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className="quiet"
            disabled={listQuery.isFetching}
            onClick={() => void listQuery.refetch()}
          >
            Обновить
          </button>
        </div>

        {listQuery.isLoading && (
          <p className="muted">Загрузка журнала переносов…</p>
        )}
        {listQuery.isError && (
          <p className="error" role="alert">
            {describeError(listQuery.error)}
          </p>
        )}

        {!listQuery.isLoading && !listQuery.isError && jobs.length === 0 && (
          <p className="panel-empty">
            Операции переноса не найдены. Созданные копии и переносы будут
            отображаться здесь.
          </p>
        )}

        {jobs.length > 0 && (
          <div
            style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}
          >
            {jobs.map((job) => {
              const isExpanded = expandedJobId === job.id
              const total = job.total_items ?? 0
              const verified = job.verified_items ?? 0
              const drafts = job.draft_ready_items ?? 0
              const failed = job.failed_items ?? 0
              const reconciliation = job.reconciliation_items ?? 0
              const archived = job.archived_items ?? 0

              return (
                <div key={job.id} className="profile-item">
                  <header>
                    <div>
                      <strong>
                        {TRANSFER_OPERATION_LABELS[job.operation]} ·{' '}
                        {TRANSFER_MODE_LABELS[job.mode]}
                      </strong>
                    </div>
                    <span className="pill">
                      {TRANSFER_JOB_STATE_LABELS[job.state] ?? job.state}
                    </span>
                  </header>

                  <div className="meta">
                    <span>
                      {SOURCE_KIND_LABELS[job.source_kind]} →{' '}
                      {SOURCE_KIND_LABELS[job.target_kind]}
                    </span>
                    <span>{formatTransferTimestamp(job.created_at)}</span>
                    <span>
                      Проверено: {verified}/{total}
                    </span>
                    {drafts > 0 && <span>Черновиков: {drafts}</span>}
                    {failed > 0 && <span>Ошибок: {failed}</span>}
                    {reconciliation > 0 && (
                      <span>Сверка: {reconciliation}</span>
                    )}
                    {archived > 0 && <span>Архив: {archived}</span>}
                  </div>

                  {job.error_message && (
                    <p className="error" style={{ margin: 0 }}>
                      {job.error_message}
                    </p>
                  )}

                  <div className="council-actions">
                    <button
                      type="button"
                      className="primary"
                      onClick={() => onSelectJob(job.id)}
                    >
                      Открыть в мастере
                    </button>
                    <button
                      type="button"
                      className="quiet"
                      aria-expanded={isExpanded}
                      onClick={() =>
                        setExpandedJobId((prev) =>
                          prev === job.id ? null : job.id,
                        )
                      }
                    >
                      {isExpanded ? 'Свернуть действия' : 'Действия и строки'}
                    </button>
                  </div>

                  {isExpanded && (
                    <JournalJobInlinePanel
                      jobId={job.id}
                      onOpenTarget={onOpenTarget}
                      onCollapse={() => setExpandedJobId(null)}
                    />
                  )}
                </div>
              )
            })}
          </div>
        )}

        <footer>
          <button type="button" className="quiet" onClick={onClose}>
            Закрыть
          </button>
        </footer>
      </div>
    </Modal>
  )
}

export function TransferJournalModal({
  open,
  ...props
}: TransferJournalModalProps) {
  if (!open) return null
  return <TransferJournalContent {...props} />
}
