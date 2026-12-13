import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { describeError, harnessApi } from '../../api/settings'
import { useCsrfToken } from '../../app/session'

const featureNames: Record<string, string> = {
  initialize: 'Инициализация протокола',
  resume_session: 'Продолжение сессии',
  permission_requests: 'Запросы разрешений',
  write_isolation: 'Ограничение области записи',
  image_prompts: 'Изображения в запросе',
  model_catalog: 'Получение каталога моделей',
}
const statusNames = {
  verified: 'Проверено',
  advertised: 'Заявлено',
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
    onSuccess: (value) => client.setQueryData(queryKey, value),
    onError: () => void client.invalidateQueries({ queryKey }),
  })
  const report =
    saved.isFetchedAfterMount && !saved.isError ? saved.data : undefined
  return (
    <section aria-label="Возможности harness">
      <header className="panel-header">
        <strong>Возможности harness</strong>
        <button
          type="button"
          className="quiet"
          disabled={disabled || probe.isPending || saved.isFetching || !csrf}
          onClick={() => probe.mutate()}
        >
          {probe.isPending ? 'Проверяем…' : 'Проверить возможности'}
        </button>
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
                {featureNames[key] ?? key} · {statusNames[status]}
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {probe.error || saved.error ? (
        <p className="error" role="alert">
          {describeError(probe.error ?? saved.error)}
        </p>
      ) : null}
    </section>
  )
}
