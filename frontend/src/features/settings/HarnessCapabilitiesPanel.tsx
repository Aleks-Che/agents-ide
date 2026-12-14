import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  describeError,
  harnessApi,
  type HarnessCapabilityReport,
} from '../../api/settings'
import { formatTransferTimestamp, transfersApi } from '../../api/transfers'
import { useCsrfToken } from '../../app/session'

const featureNames: Record<string, string> = {
  initialize: 'Инициализация протокола',
  prompt: 'Отправка сообщений (prompt)',
  load_session: 'Загрузка сессии',
  list_sessions: 'Список сессий',
  resume_session: 'Продолжение сессии',
  cancel: 'Отмена выполнения',
  permission_request: 'Запросы разрешений',
  permission_requests: 'Запросы разрешений',
  write_isolation: 'Ограничение области записи',
  image_prompts: 'Изображения в запросе',
  structured_output: 'Структурированный вывод (JSON)',
  model_catalog: 'Получение каталога моделей',
  read_full_history: 'Чтение полной истории',
  create_session: 'Создание сессии',
  send_turn: 'Отправка хода',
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
  'concurrent_write_guard',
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
  concurrent_write_guard: 'Защита от одновременной записи',
}

const statusNames: Record<string, string> = {
  verified: 'Проверено',
  advertised: 'Заявлено',
  unsupported: 'Не поддерживается',
  unverified: 'Не проверено',
}

const transportLabels: Record<
  HarnessCapabilityReport['transport'],
  (protocolVersion?: number | null) => string
> = {
  acp: (protocolVersion) =>
    protocolVersion ? `ACP v${protocolVersion}` : 'ACP',
  codex_app_server: () => 'Codex App Server',
  antigravity_acp: (protocolVersion) =>
    `Antigravity CLI (ACP v${protocolVersion ?? 1})`,
  antigravity_app: () => 'Antigravity App (экспериментальный)',
}

function formatCapabilityTransport(
  report: Pick<HarnessCapabilityReport, 'transport' | 'protocol_version'>,
): string {
  const formatter = transportLabels[report.transport]
  return formatter ? formatter(report.protocol_version) : report.transport
}

function capabilityStatusClass(status: string): string {
  if (status === 'verified') return 'pill capability-status-verified'
  if (status === 'advertised') return 'pill capability-status-advertised'
  if (status === 'unsupported')
    return 'pill plain capability-status-unsupported'
  return 'pill plain capability-status-unverified'
}

export function HarnessCapabilitiesView({
  report,
}: {
  report: HarnessCapabilityReport | undefined
}) {
  const transferCapabilities = report?.transfer_capabilities ?? {}
  const transferKeys = [
    ...transferFeatureOrder.filter((key) => key in transferCapabilities),
    ...Object.keys(transferCapabilities).filter(
      (key) => !(transferFeatureOrder as readonly string[]).includes(key),
    ),
  ]
  const hasTransferSummary =
    report !== undefined && report.status !== 'stale' && transferKeys.length > 0
  const notes = report?.notes ?? []
  return (
    <>
      {report?.status === 'untested' ? (
        <p className="hint">
          Проверка установленной версии ещё не выполнялась.
        </p>
      ) : null}
      {report?.detail ? <p role="status">{report.detail}</p> : null}
      {report?.status === 'ok' ? (
        <>
          <p>
            {formatCapabilityTransport(report)}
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
                {featureNames[key] ?? key} ·{' '}
                <span
                  className={capabilityStatusClass(status)}
                  data-capability-status={status}
                >
                  {statusNames[status] ?? status}
                </span>
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {notes.length > 0 ? (
        <div className="panel-warning" aria-label="Примечания проверки">
          <strong>Примечания</strong>
          <ul>
            {notes.map((note, idx) => (
              <li key={idx}>{note}</li>
            ))}
          </ul>
        </div>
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
                      <span
                        className={capabilityStatusClass(status)}
                        data-capability-status={status}
                      >
                        {statusNames[status] ?? status}
                      </span>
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
    </>
  )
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
      <HarnessCapabilitiesView report={report} />
      {probe.error || transferProbe.error || saved.error ? (
        <p className="error" role="alert">
          {describeError(probe.error ?? transferProbe.error ?? saved.error)}
        </p>
      ) : null}
    </section>
  )
}
