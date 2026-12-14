import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { describeError, harnessApi } from '../../api/settings'
import { formatTransferTimestamp, transfersApi } from '../../api/transfers'
import { useCsrfToken } from '../../app/session'

const featureNames: Record<string, string> = {
  initialize: 'Инициализация протокола',
  resume_session: 'Продолжение сессии',
  permission_requests: 'Запросы разрешений',
  write_isolation: 'Ограничение области записи',
  image_prompts: 'Изображения в запросе',
  model_catalog: 'Получение каталога моделей',
}

const transferFeatureOrder = [
  'import_with_roles',
  'context_handoff',
  'first_message_draft',
  'archive_session',
  'restore_session',
  'list_projects',
  'list_sessions',
  'read_history',
  'create_session',
] as const

const transferFeatureNames: Record<string, string> = {
  list_projects: 'Список проектов',
  list_sessions: 'Список сессий',
  read_history: 'Чтение истории',
  create_session: 'Создание сессии',
  import_with_roles: 'Полный импорт с ролями',
  context_handoff: 'Передача контекста',
  first_message_draft: 'Черновик первого сообщения',
  archive_session: 'Архивирование сессии',
  restore_session: 'Восстановление сессии',
}

const statusNames: Record<string, string> = {
  verified: 'Проверено',
  advertised: 'Заявлено',
  unsupported: 'Не поддерживается',
  unverified: 'Не проверено',
}

export function HarnessCapabilitiesPanel({
  harnessId,
  disabled,
}: {
  harnessId: string
  disabled: boolean
}) {
  const csrf = useCsrfToken()
  const client = useQueryClient()
  const queryKey = ['harness_capabilities', harnessId]
  const saved = useQuery({
    queryKey,
    queryFn: () => harnessApi.capabilities(harnessId),
    refetchOnMount: 'always',
  })
  const probe = useMutation({
    mutationFn: () => harnessApi.probeCapabilities(harnessId, csrf),
    onSuccess: (value) => {
      client.setQueryData(queryKey, value)
      void client.invalidateQueries({
        queryKey: ['harness-capabilities', harnessId],
      })
      void client.invalidateQueries({ queryKey: ['harnesses'] })
    },
    onError: () => void client.invalidateQueries({ queryKey }),
  })
  const transferProbe = useMutation({
    mutationFn: () => transfersApi.probeCapabilities(harnessId, csrf),
    onSuccess: (value) => {
      client.setQueryData(queryKey, value)
      void client.invalidateQueries({ queryKey })
      void client.invalidateQueries({
        queryKey: ['harness-capabilities', harnessId],
      })
      void client.invalidateQueries({ queryKey: ['harnesses'] })
      void client.invalidateQueries({ queryKey: ['installed_harnesses'] })
    },
    onError: () => {
      void client.invalidateQueries({ queryKey })
      void client.invalidateQueries({
        queryKey: ['harness-capabilities', harnessId],
      })
    },
  })
  const report =
    saved.isFetchedAfterMount && !saved.isError ? saved.data : undefined
  const transferCapabilities = report?.transfer_capabilities ?? {}
  const transferKeys = [
    ...transferFeatureOrder.filter((key) => key in transferCapabilities),
    ...Object.keys(transferCapabilities).filter(
      (key) => !(transferFeatureOrder as readonly string[]).includes(key),
    ),
  ]
  const hasTransferSummary =
    report !== undefined && report.status !== 'stale' && transferKeys.length > 0
  const busy =
    disabled ||
    probe.isPending ||
    transferProbe.isPending ||
    saved.isFetching ||
    !csrf
  return (
    <section aria-label="Возможности harness">
      <header className="panel-header">
        <strong>Возможности harness</strong>
        <div className="actions">
          <button
            type="button"
            className="quiet"
            disabled={busy}
            onClick={() => probe.mutate()}
          >
            {probe.isPending ? 'Проверяем…' : 'Проверить возможности'}
          </button>
          <button
            type="button"
            className="quiet"
            disabled={busy}
            onClick={() => transferProbe.mutate()}
          >
            {transferProbe.isPending
              ? 'Проверяем перенос…'
              : 'Проверить перенос'}
          </button>
        </div>
      </header>
      {report?.status === 'untested' ? (
        <p className="hint">
          Проверка установленной версии ещё не выполнялась.
        </p>
      ) : null}
      {report?.detail ? <p role="status">{report.detail}</p> : null}
      {report?.status === 'ok' ? (
        <>
          <p>
            {report.transport === 'acp'
              ? `ACP v${report.protocol_version}`
              : 'Codex App Server'}
            {' · '}
            {report.version ?? 'Версия не сообщена'}
            {report.tested_at
              ? ` · ${new Date(report.tested_at).toLocaleString('ru-RU')}`
              : ''}
          </p>
          {report.auth_methods?.length ? (
            <p>Способы входа · {report.auth_methods.join(', ')}</p>
          ) : null}
          <ul>
            {Object.entries(report.capabilities).map(([key, status]) => (
              <li key={key}>
                {featureNames[key] ?? key} · {statusNames[status] ?? status}
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {report ? (
        <div className="probe-summary" aria-label="Возможности переноса">
          <strong>Возможности переноса</strong>
          {hasTransferSummary ? (
            <>
              <p className="muted" style={{ margin: '4px 0' }}>
                Проверено:{' '}
                {report.transfer_verified_at
                  ? formatTransferTimestamp(report.transfer_verified_at)
                  : 'Не проверено'}
              </p>
              <ul>
                {transferKeys.map((key) => {
                  const status = transferCapabilities[key]
                  return (
                    <li key={key}>
                      {transferFeatureNames[key] ?? key} ·{' '}
                      {statusNames[status] ?? status}
                    </li>
                  )
                })}
              </ul>
              {report.transfer_notes && report.transfer_notes.length > 0 ? (
                <ul className="muted">
                  {report.transfer_notes.map((note, idx) => (
                    <li key={idx}>{note}</li>
                  ))}
                </ul>
              ) : null}
            </>
          ) : (
            <p className="hint" style={{ margin: '4px 0 0' }}>
              Не проверено. Нажмите «Проверить перенос», чтобы определить
              поддерживаемые режимы переноса.
            </p>
          )}
        </div>
      ) : null}
      {probe.error || transferProbe.error || saved.error ? (
        <p className="error" role="alert">
          {describeError(probe.error ?? transferProbe.error ?? saved.error)}
        </p>
      ) : null}
    </section>
  )
}
