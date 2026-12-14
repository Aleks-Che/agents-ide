import { useState } from 'react'
import {
  HarnessExecutionSettings,
  type HarnessExecutionOptions,
} from './HarnessExecutionSettings'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Modal } from '../../app/Modal'
import { useCsrfToken } from '../../app/session'
import { HARNESS_KIND_LABELS } from '../../api/native_chats'
import {
  describeError,
  harnessApi,
  type HarnessProfile,
} from '../../api/settings'
import { EditorError } from './EditorError'
import { HarnessCapabilitiesPanel } from './HarnessCapabilitiesPanel'
import { defaultHarnessModel, useInstalledHarnesses } from './harness_queries'

export type AntigravityClientVariant = 'cli' | 'app'

function getAntigravityVariant(
  settings: Record<string, unknown> | undefined,
): AntigravityClientVariant {
  const raw = settings?.client_variant
  return typeof raw === 'string' && raw.trim().toLowerCase() === 'app'
    ? 'app'
    : 'cli'
}

function formatHarnessDisplayName(
  harness: Pick<HarnessProfile, 'harness_kind' | 'settings'>,
): string {
  const base = HARNESS_KIND_LABELS[harness.harness_kind]
  if (harness.harness_kind !== 'antigravity') return base
  return getAntigravityVariant(harness.settings) === 'app'
    ? `${base} App (экспериментальный)`
    : `${base} CLI`
}

function stringSetting(settings: Record<string, unknown>, key: string): string {
  const value = settings[key]
  return typeof value === 'string' ? value : ''
}

function normalizeOptionalString(value: string): string | null {
  const trimmed = value.trim()
  return trimmed ? trimmed : null
}

export function HarnessProfilesPanel() {
  const [editingId, setEditingId] = useState<string | null>(null)
  const harnesses = useInstalledHarnesses()
  return (
    <section className="panel" aria-labelledby="harness-heading">
      <header className="panel-header">
        <span className="section-label" id="harness-heading">
          Установленные harness
        </span>
        <button
          type="button"
          className="quiet"
          disabled={harnesses.isFetching}
          onClick={() => void harnesses.refetch()}
        >
          Обновить список
        </button>
      </header>
      <p className="hint">
        Codex, OpenCode и Antigravity находятся автоматически. Выберите harness,
        чтобы открыть настройки и модель по умолчанию.
      </p>
      {harnesses.isLoading ? (
        <p className="panel-empty" role="status">
          Ищем установленные harness…
        </p>
      ) : null}
      {harnesses.error ? (
        <p className="error" role="alert">
          {describeError(harnesses.error)}
        </p>
      ) : null}
      {harnesses.isSuccess && !harnesses.data.length ? (
        <p className="panel-empty">
          Harness не найдены. Установите Codex, OpenCode или Antigravity под
          текущим пользователем и обновите список.
        </p>
      ) : null}
      <ul className="panel-list" aria-label="Установленные harness">
        {(harnesses.data ?? []).map((harness) => {
          const isAntigravity = harness.harness_kind === 'antigravity'
          const variant = isAntigravity
            ? getAntigravityVariant(harness.settings)
            : null
          const baseLabel = HARNESS_KIND_LABELS[harness.harness_kind]
          const ariaLabel = formatHarnessDisplayName(harness)
          return (
            <li key={harness.id} className="profile-item harness-item">
              <button
                type="button"
                className="quiet harness-installation"
                aria-label={ariaLabel}
                onClick={() => setEditingId(harness.id)}
              >
                <strong>{baseLabel}</strong>
                {isAntigravity ? (
                  <span
                    className={
                      variant === 'app'
                        ? 'pill antigravity-variant-badge'
                        : 'pill plain antigravity-variant-badge'
                    }
                    data-client-variant={variant}
                  >
                    {variant === 'app'
                      ? 'App · Экспериментальный'
                      : 'CLI · ACP'}
                  </span>
                ) : null}
                <code>{harness.executable_path ?? 'Путь не задан'}</code>
                <span className="muted">
                  {isAntigravity && variant === 'app'
                    ? 'Режим каталога (только чтение · экспериментально)'
                    : `Модель по умолчанию · ${defaultHarnessModel(harness) || 'не выбрана'}`}
                </span>
              </button>
            </li>
          )
        })}
      </ul>
      {editingId ? (
        <HarnessSettingsDialog
          harnessId={editingId}
          onClose={() => setEditingId(null)}
        />
      ) : null}
    </section>
  )
}

function HarnessSettingsDialog({
  harnessId,
  onClose,
}: {
  harnessId: string
  onClose: () => void
}) {
  const csrf = useCsrfToken()
  const [reloadIndex, setReloadIndex] = useState(0)
  const harness = useQuery({
    queryKey: ['harness_settings', harnessId],
    queryFn: async () => {
      let catalogError: string | null = null
      try {
        await harnessApi.refreshCatalog(harnessId, csrf)
      } catch (error) {
        catalogError = describeError(error)
      }
      return { profile: await harnessApi.get(harnessId), catalogError }
    },
    enabled: Boolean(csrf),
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
  if (!harness.data || !harness.isFetchedAfterMount) {
    return (
      <Modal onClose={onClose} busy={false} label="Настройки harness">
        <div className="dialog">
          <p role="status">
            {harness.error
              ? describeError(harness.error)
              : 'Загружаем настройки и модели harness…'}
          </p>
          <button type="button" onClick={onClose}>
            Закрыть
          </button>
        </div>
      </Modal>
    )
  }
  return (
    <HarnessSettingsForm
      key={`${harnessId}:${reloadIndex}`}
      initial={harness.data.profile}
      catalogError={harness.data.catalogError}
      onClose={onClose}
      onReload={async () => {
        const result = await harness.refetch()
        if (result.isSuccess) setReloadIndex((index) => index + 1)
      }}
    />
  )
}

export function HarnessSettingsForm({
  initial,
  catalogError,
  onClose,
  onReload,
}: {
  initial: HarnessProfile
  catalogError: string | null
  onClose: () => void
  onReload: () => void
}) {
  const csrf = useCsrfToken()
  const client = useQueryClient()
  const [profile, setProfile] = useState(initial)
  const isAntigravity = profile.harness_kind === 'antigravity'
  const [executablePath, setExecutablePath] = useState(
    initial.executable_path ?? '',
  )
  const [clientVariant, setClientVariant] = useState<AntigravityClientVariant>(
    () => getAntigravityVariant(initial.settings),
  )
  const [geminiDir, setGeminiDir] = useState(() =>
    stringSetting(initial.settings, 'gemini_dir'),
  )
  const [appDataDir, setAppDataDir] = useState(() =>
    stringSetting(initial.settings, 'app_data_dir'),
  )
  const [lsAddress, setLsAddress] = useState(() =>
    stringSetting(initial.settings, 'ls_address'),
  )
  const [model, setModel] = useState(defaultHarnessModel(initial))
  const [execution, setExecution] = useState<HarnessExecutionOptions>(
    initial.settings,
  )
  const [error, setError] = useState(catalogError)
  const save = useMutation({
    mutationFn: () => {
      const nextSettings: Record<string, unknown> = {
        ...profile.settings,
        ...execution,
        default_model: model || null,
      }
      if (isAntigravity) {
        nextSettings.client_variant = clientVariant
        nextSettings.gemini_dir = normalizeOptionalString(geminiDir)
        nextSettings.app_data_dir = normalizeOptionalString(appDataDir)
        if (clientVariant === 'app') {
          nextSettings.ls_address = normalizeOptionalString(lsAddress)
        } else {
          delete nextSettings.ls_address
        }
      }
      return harnessApi.update(
        profile.id,
        {
          expected_version: profile.version,
          ...(isAntigravity
            ? { executable_path: normalizeOptionalString(executablePath) }
            : {}),
          settings: nextSettings,
        },
        csrf,
      )
    },
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['installed_harnesses'] })
      void client.invalidateQueries({ queryKey: ['harness_profiles'] })
      onClose()
    },
  })
  const refresh = useMutation({
    mutationFn: async () => {
      try {
        await harnessApi.refreshCatalog(profile.id, csrf, true)
        setError(null)
      } catch (cause) {
        setError(describeError(cause))
      }
      return harnessApi.get(profile.id)
    },
    onSuccess: (updated) => {
      setProfile(updated)
      void client.invalidateQueries({
        queryKey: ['harness_catalog', profile.id],
      })
    },
  })
  const busy = save.isPending || refresh.isPending
  const valid =
    !model ||
    model === defaultHarnessModel(profile) ||
    (!error && profile.catalog_models.includes(model))
  const titleLabel = isAntigravity
    ? clientVariant === 'app'
      ? `${HARNESS_KIND_LABELS[profile.harness_kind]} App (экспериментальный)`
      : `${HARNESS_KIND_LABELS[profile.harness_kind]} CLI`
    : HARNESS_KIND_LABELS[profile.harness_kind]
  const showExecutionSettings = !isAntigravity || clientVariant === 'cli'
  return (
    <Modal onClose={onClose} busy={busy} labelledBy="harness-edit-title">
      <form
        className="dialog"
        onSubmit={(event) => {
          event.preventDefault()
          if (!busy && valid) save.mutate()
        }}
      >
        <header>
          <h3 id="harness-edit-title">{titleLabel} · настройки</h3>
          <button
            type="button"
            className="quiet"
            aria-label="Закрыть"
            onClick={onClose}
          >
            ×
          </button>
        </header>
        <label htmlFor="harness-path">Исполняемый файл</label>
        <input
          id="harness-path"
          readOnly={!isAntigravity}
          disabled={busy && isAntigravity}
          value={
            isAntigravity ? executablePath : (profile.executable_path ?? '')
          }
          placeholder={
            isAntigravity
              ? clientVariant === 'app'
                ? 'Путь к language_server.exe (необязательно)'
                : 'Путь к agy.exe'
              : undefined
          }
          spellCheck={false}
          onChange={
            isAntigravity
              ? (event) => setExecutablePath(event.target.value)
              : undefined
          }
        />
        {isAntigravity ? (
          <fieldset className="harness-execution-settings" disabled={busy}>
            <legend>Antigravity · параметры клиента</legend>
            <label htmlFor="antigravity-client-variant">
              Вариант клиента
              <select
                id="antigravity-client-variant"
                value={clientVariant}
                onChange={(event) =>
                  setClientVariant(event.target.value === 'app' ? 'app' : 'cli')
                }
              >
                <option value="cli">CLI (ACP)</option>
                <option value="app">App (экспериментальный)</option>
              </select>
            </label>
            <label htmlFor="antigravity-gemini-dir">
              Каталог Gemini (необязательно)
              <input
                id="antigravity-gemini-dir"
                value={geminiDir}
                placeholder="~/.gemini"
                spellCheck={false}
                onChange={(event) => setGeminiDir(event.target.value)}
              />
            </label>
            <label htmlFor="antigravity-app-data-dir">
              Подкаталог данных (необязательно)
              <input
                id="antigravity-app-data-dir"
                value={appDataDir}
                placeholder={
                  clientVariant === 'app' ? 'antigravity' : 'antigravity-cli'
                }
                spellCheck={false}
                onChange={(event) => setAppDataDir(event.target.value)}
              />
            </label>
            <p className="hint">
              Относительный путь внутри каталога Gemini (по умолчанию{' '}
              <code>
                {clientVariant === 'app' ? 'antigravity' : 'antigravity-cli'}
              </code>
              ).
            </p>
            {clientVariant === 'app' ? (
              <>
                <label htmlFor="antigravity-ls-address">
                  Адрес Language Server (ANTIGRAVITY_LS_ADDRESS, необязательно)
                  <input
                    id="antigravity-ls-address"
                    value={lsAddress}
                    placeholder="http://127.0.0.1:..."
                    spellCheck={false}
                    onChange={(event) => setLsAddress(event.target.value)}
                  />
                </label>
                <p className="hint">
                  Адрес локального agentapi (ANTIGRAVITY_LS_ADDRESS). Без него
                  Antigravity App работает в режиме каталога только для чтения.
                </p>
                <div className="panel-warning" role="note">
                  <p>
                    Прямое изменение базы данных Antigravity App отключено.
                    Выполнение агента через ACP для App не поддерживается —
                    используйте профиль Antigravity CLI (ACP).
                  </p>
                </div>
              </>
            ) : null}
          </fieldset>
        ) : null}
        <HarnessCapabilitiesPanel harnessId={profile.id} disabled={busy} />
        <label htmlFor="harness-default-model">Модель по умолчанию</label>
        <select
          id="harness-default-model"
          value={model}
          disabled={busy}
          onChange={(event) => setModel(event.target.value)}
        >
          <option value="">Выбирать при добавлении в группу</option>
          {model && !profile.catalog_models.includes(model) ? (
            <option value={model} disabled>
              Недоступна · {model}
            </option>
          ) : null}
          {profile.catalog_models.map((id) => (
            <option key={id} value={id}>
              {id}
            </option>
          ))}
        </select>
        <p className="hint">
          Модели загружаются из самой harness с её подключениями и авторизацией.
          Выбранная модель подставляется при добавлении harness в группу; у
          каждого участника её можно изменить.
        </p>
        {showExecutionSettings ? (
          <HarnessExecutionSettings
            kind={profile.harness_kind}
            value={execution}
            onChange={setExecution}
            disabled={busy}
          />
        ) : null}
        {error ? (
          <p className="error" role="alert">
            {error}
          </p>
        ) : null}
        {!error && profile.catalog_models.length === 0 ? (
          <p className="hint">
            Нет доступных моделей. Настройте провайдера и вход в самой harness.
          </p>
        ) : null}
        <EditorError error={save.error ?? refresh.error} onReload={onReload} />
        <footer>
          <button
            type="button"
            className="quiet"
            disabled={busy || !csrf}
            onClick={() => refresh.mutate()}
          >
            {refresh.isPending ? 'Загружаем…' : 'Обновить модели'}
          </button>
          <button type="submit" disabled={busy || !csrf || !valid}>
            {save.isPending ? 'Сохраняем…' : 'Сохранить'}
          </button>
        </footer>
      </form>
    </Modal>
  )
}
