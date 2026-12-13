import { useRef, useState } from 'react'
import {
  assistanceApi,
  type ConfigurationRepairReview,
} from '../../api/assistance'
import { ModelSelectionEditor } from '../pipelines/ModelSelectionEditor'
import { useEditorResources } from '../pipelines/resources'
import { object } from '../pipelines/graph'
import {
  MemberParamsEditor,
  type ParamDraft,
} from '../settings/MemberParamsEditor'
import {
  NodeHarnessSettings,
  type HarnessExecutionOptions,
} from '../settings/HarnessExecutionSettings'
import type { AssistanceToolProps } from './AssistanceGitTool'
import { harnessApi } from '../../api/settings'

function parseConfig(text: string): Record<string, unknown> {
  const value: unknown = JSON.parse(text)
  if (!value || typeof value !== 'object' || Array.isArray(value))
    throw new Error('Настройки должны быть JSON-объектом.')
  return value as Record<string, unknown>
}

export function AssistanceConfigurationTool({
  tool,
  target,
  csrf,
  disabled,
  onBusy,
  onResult,
}: AssistanceToolProps) {
  const resources = useEditorResources()
  const [opened, setOpened] = useState(false)
  const [review, setReview] = useState<ConfigurationRepairReview>()
  const [draft, setDraft] = useState('')
  const [paramDrafts, setParamDrafts] = useState<Record<string, ParamDraft>>({})
  const [checked, setChecked] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string>()
  const pending = useRef(false)
  let config: Record<string, unknown> | undefined
  try {
    config = parseConfig(draft)
  } catch {
    /* Keep invalid JSON editable. */
  }
  const invalidParams = Object.values(paramDrafts).some((item) => item.error)
  const legacySelection =
    config?.model && (config.harness_profile_id || config.connection_id)
      ? {
          kind: 'direct',
          model_id: config.model,
          ...(config.harness_profile_id
            ? { harness_profile_id: config.harness_profile_id }
            : { provider_connection_id: config.connection_id }),
        }
      : undefined

  function edit(next: string) {
    setDraft(next)
    setChecked(false)
    setError(undefined)
  }

  async function check(initial = false) {
    if (!csrf || disabled || pending.current || (!initial && invalidParams))
      return
    pending.current = true
    setBusy(true)
    setOpened(true)
    setChecked(false)
    setError(undefined)
    onBusy(true)
    try {
      const result = await assistanceApi.reviewConfiguration(
        tool.run_id,
        initial ? undefined : parseConfig(draft),
        csrf,
      )
      setReview(result)
      if (initial) {
        setDraft(JSON.stringify(result.config, null, 2))
        setParamDrafts({})
      }
      setChecked(
        result.can_apply &&
          (!initial ||
            result.harnesses.some(
              (item) => item.changed && !item.current_problem,
            )),
      )
    } catch (cause) {
      setError(
        cause instanceof Error
          ? cause.message
          : 'Не удалось проверить настройки.',
      )
    } finally {
      pending.current = false
      setBusy(false)
      onBusy(false)
    }
  }

  async function refreshHarness(profileId: string) {
    if (!csrf || disabled || pending.current) return
    pending.current = true
    setBusy(true)
    setChecked(false)
    setError(undefined)
    onBusy(true)
    try {
      await harnessApi.refreshCatalog(profileId, csrf, true)
      await resources.refetch()
      const result = await assistanceApi.reviewConfiguration(
        tool.run_id,
        parseConfig(draft),
        csrf,
      )
      setReview(result)
      setChecked(result.can_apply)
    } catch (cause) {
      setError(
        cause instanceof Error
          ? cause.message
          : 'Не удалось обновить установленный агент.',
      )
    } finally {
      pending.current = false
      setBusy(false)
      onBusy(false)
    }
  }

  async function execute() {
    if (
      !csrf ||
      !checked ||
      !review?.can_apply ||
      !review.execution_id ||
      disabled ||
      pending.current
    )
      return
    pending.current = true
    setBusy(true)
    setError(undefined)
    onBusy(true)
    try {
      const result = await assistanceApi.executeTool(
        {
          tool: 'repair_stage_configuration',
          target,
          run_id: tool.run_id,
          comparison_id: review.comparison_id,
          expected_state_version: review.state_version,
          configuration_repair: {
            node_id: review.node_id,
            execution_id: review.execution_id,
            config: review.config,
          },
          acknowledge_risk: true,
          confirm_resume: true,
        },
        csrf,
      )
      setOpened(false)
      onResult(result)
    } catch (cause) {
      // Preserve the reviewed payload so a lost HTTP response can be retried idempotently.
      setError(
        cause instanceof Error
          ? cause.message
          : 'Не удалось сохранить настройки.',
      )
    } finally {
      pending.current = false
      setBusy(false)
      onBusy(false)
    }
  }

  return (
    <section
      className="assistance-tool"
      aria-label={`Исправление конфигурации: ${tool.title}`}
    >
      <strong>Настройки этапа в «{tool.title}»</strong>
      <p>{tool.description}</p>
      {!opened ? (
        <button disabled={disabled || !csrf} onClick={() => void check(true)}>
          Исправить конфигурацию
        </button>
      ) : (
        <>
          {review && (
            <fieldset disabled={busy || disabled}>
              <legend>
                Этап {review.node_id} · {review.node_type}
              </legend>
              {review.harnesses.map((item) => (
                <section
                  key={item.profile_id}
                  aria-label={`Установка ${item.name}`}
                >
                  <strong>{item.name}</strong>
                  {item.changed && (
                    <p>
                      Путь агента изменился. При повторе этапа будет использован
                      актуальный файл.
                    </p>
                  )}
                  <p>
                    В запуске: <code>{item.pinned_path ?? 'не задан'}</code>
                  </p>
                  {item.pinned_problem && <p>{item.pinned_problem}</p>}
                  <p>
                    Сейчас: <code>{item.current_path ?? 'не задан'}</code>
                  </p>
                  {item.current_problem && (
                    <p className="error">{item.current_problem}</p>
                  )}
                  <button
                    disabled={!csrf || !item.can_refresh}
                    onClick={() => void refreshHarness(item.profile_id)}
                  >
                    Найти агент и обновить модели
                  </button>
                  <p className="muted">
                    Обновляет путь и каталог в общем профиле агента. Задание
                    запускается после применения конфигурации этапа.
                  </p>
                </section>
              ))}
              {resources.error && (
                <p role="alert">
                  Не удалось загрузить список моделей: {resources.error.message}
                </p>
              )}
              {config && resources.data && (
                <ModelSelectionEditor
                  kind={review.node_type === 'AgentTask' ? 'agent' : 'llm'}
                  value={config.model_selection ?? legacySelection}
                  resources={resources.data}
                  onChange={(selection) => {
                    const next = { ...config }
                    for (const key of [
                      'model_selection',
                      'model',
                      'connection_id',
                      'harness_profile_id',
                    ])
                      delete next[key]
                    if (selection) next.model_selection = selection
                    edit(JSON.stringify(next, null, 2))
                  }}
                />
              )}
              {config && (
                <>
                  <fieldset>
                    <legend>Параметры модели</legend>
                    <MemberParamsEditor
                      memberKey={`repair-${tool.run_id}`}
                      params={object(config.params)}
                      drafts={paramDrafts}
                      harnessHint={review.node_type === 'AgentTask'}
                      onParams={(params) =>
                        edit(JSON.stringify({ ...config, params }, null, 2))
                      }
                      onDraft={(key, value) => {
                        setChecked(false)
                        setParamDrafts((previous) => {
                          const next = { ...previous }
                          if (value) next[key] = value
                          else delete next[key]
                          return next
                        })
                      }}
                    />
                  </fieldset>
                  <details>
                    <summary>Задание и режим работы агента</summary>
                    <label className="schema-field">
                      Задание этапа
                      <textarea
                        rows={5}
                        value={String(config.prompt ?? '')}
                        onChange={(event) =>
                          edit(
                            JSON.stringify(
                              { ...config, prompt: event.target.value },
                              null,
                              2,
                            ),
                          )
                        }
                      />
                    </label>
                    {review.node_type === 'AgentTask' && (
                      <NodeHarnessSettings
                        value={
                          object(config.harness_settings) as Record<
                            string,
                            HarnessExecutionOptions
                          >
                        }
                        onChange={(harness_settings) =>
                          edit(
                            JSON.stringify(
                              { ...config, harness_settings },
                              null,
                              2,
                            ),
                          )
                        }
                      />
                    )}
                  </details>
                </>
              )}
              <details>
                <summary>Все настройки этапа (JSON)</summary>
                <label className="schema-field">
                  Настройки этапа (JSON)
                  <textarea
                    rows={12}
                    value={draft}
                    onChange={(event) => {
                      setParamDrafts({})
                      edit(event.target.value)
                    }}
                  />
                </label>
              </details>
              <p className="muted">
                В params задаются параметры модели, в prompt — задание.
                Параметры узла дополняют настройки профиля, группы и роли.
                Проверка покажет итоговые значения.
              </p>
              <button disabled={invalidParams} onClick={() => void check()}>
                Проверить настройки
              </button>
              {!checked && (
                <p>После изменений проверьте настройки перед сохранением.</p>
              )}
              {review.errors.map((issue, index) => (
                <p className="error" key={index}>
                  {String(issue.code)}: {String(issue.message)}
                </p>
              ))}
              {review.blockers.map((blocker) => (
                <p className="error" key={blocker}>
                  {blocker}
                </p>
              ))}
              {checked && (
                <>
                  <p role="status">
                    Настройки проверены. Можно повторить этап.
                  </p>
                  <details>
                    <summary>Текущие настройки этапа</summary>
                    <pre>{JSON.stringify(review.current_config, null, 2)}</pre>
                  </details>
                  <details open>
                    <summary>
                      Модели и итоговые параметры после исправления
                    </summary>
                    {review.candidates.map((candidate, index) => (
                      <div key={index}>
                        <strong>{String(candidate.model_id)}</strong>
                        <pre>{JSON.stringify(candidate.params, null, 2)}</pre>
                        {candidate.reason ? (
                          <p>{String(candidate.reason)}</p>
                        ) : null}
                      </div>
                    ))}
                  </details>
                </>
              )}
              <p>{review.effect}</p>
              <button
                disabled={!csrf || !checked || !review.can_apply}
                onClick={() => void execute()}
              >
                {tool.confirmation_label}
              </button>
            </fieldset>
          )}
          {!review && !busy && (
            <button disabled={disabled} onClick={() => void check(true)}>
              Повторить загрузку
            </button>
          )}
          <button disabled={busy} onClick={() => setOpened(false)}>
            Закрыть
          </button>
        </>
      )}
      {busy && <p role="status">Проверяем и применяем настройки…</p>}
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
    </section>
  )
}
