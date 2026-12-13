import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import {
  Maximize2,
  Minimize2,
  RotateCcw,
  Send,
  Sparkles,
  Undo2,
  X,
} from 'lucide-react'
import { assistanceApi, type AssistanceTurn } from '../../api/assistance'
import { templateAssistantApi } from '../../api/template_assistant'
import type { GraphDocument } from '../../api/graphs'
import { useCsrfToken } from '../../app/session'
import { documentFrom } from './graph'
import '../assistance/assistance.css'
import './template-assistant.css'

const examples = [
  'Создай процесс: написать текст, проверить его и улучшить по замечаниям',
  'Добавь проверку результата и повторную попытку при ошибке',
  'Объясни, как работает этот шаблон',
]

export function TemplateAssistant({
  templateId,
  revision,
  document,
  disabled,
  readOnly,
  onApply,
}: {
  templateId: string
  revision: number
  document: GraphDocument
  disabled: boolean
  readOnly: boolean
  onApply: (next: GraphDocument) => void
}) {
  const csrf = useCsrfToken()
  const [opened, setOpened] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const [messages, setMessages] = useState<AssistanceTurn[]>([])
  const [draft, setDraft] = useState('')
  const [pending, setPending] = useState('')
  const [error, setError] = useState('')
  const [modelKey, setModelKey] = useState('')
  const [undo, setUndo] = useState<{
    before: GraphDocument
    after: string
  } | null>(null)
  const active = useRef<AbortController | null>(null)
  const launcher = useRef<HTMLButtonElement>(null)
  const composer = useRef<HTMLTextAreaElement>(null)
  const body = useRef<HTMLDivElement>(null)
  const latest = useRef({ document, revision, disabled, readOnly, onApply })
  useLayoutEffect(() => {
    latest.current = { document, revision, disabled, readOnly, onApply }
  }, [document, revision, disabled, readOnly, onApply])
  useEffect(() => () => active.current?.abort(), [])
  useEffect(() => {
    if (opened) composer.current?.focus()
  }, [opened])
  useEffect(() => {
    body.current?.scrollTo({ top: body.current.scrollHeight })
  }, [messages, pending, error, opened])

  const models = useQuery({
    queryKey: ['assistance-models'],
    queryFn: assistanceApi.models,
    enabled: opened,
  })
  const selectedModel =
    models.data?.find(
      (model) => `${model.connection_id}:${model.model_id}` === modelKey,
    ) ?? models.data?.[0]
  const blocked = disabled || readOnly || !!pending
  const canUndo = !!undo && undo.after === JSON.stringify(document) && !blocked

  function close() {
    setOpened(false)
    launcher.current?.focus()
  }

  function cancel() {
    active.current?.abort()
    active.current = null
    setPending('')
  }

  async function send() {
    const question = draft.trim()
    if (!question || !csrf || !selectedModel || blocked || active.current)
      return
    const controller = new AbortController()
    active.current = controller
    const before = structuredClone(document)
    const beforeKey = JSON.stringify(before)
    setPending(question)
    setError('')
    try {
      const answer = await templateAssistantApi.send(
        templateId,
        {
          connection_id: selectedModel.connection_id,
          model_id: selectedModel.model_id,
          expected_version: revision,
          document: before,
          message: question,
          history: messages.slice(-12),
        },
        csrf,
        controller.signal,
      )
      if (active.current !== controller || controller.signal.aborted) return
      const current = latest.current
      if (answer.document) {
        if (
          current.disabled ||
          current.readOnly ||
          current.revision !== revision ||
          JSON.stringify(current.document) !== beforeKey
        ) {
          setError(
            'Схема изменилась, пока ИИ готовил ответ. Ваши правки оставлены на холсте. Отправьте запрос ещё раз, чтобы учесть их.',
          )
          return
        }
        const next = documentFrom(answer.document)
        // Fit the updated process instead of restoring a viewport that can hide new nodes.
        if (next.graph.visual) delete next.graph.visual.viewport
        current.onApply(next)
        setUndo({ before, after: JSON.stringify(next) })
      }
      setMessages((previous) => [
        ...previous,
        { role: 'user', content: question },
        { role: 'assistant', content: answer.content },
      ])
      setDraft('')
    } catch (cause) {
      if (active.current === controller && !controller.signal.aborted)
        setError(
          cause instanceof Error
            ? cause.message
            : 'Не удалось получить ответ. Повторите запрос.',
        )
    } finally {
      if (active.current === controller) {
        active.current = null
        setPending('')
      }
    }
  }

  return (
    <div data-assistance-ui>
      <button
        ref={launcher}
        type="button"
        className="assistance-launcher template-assistant-launcher"
        aria-label="ИИ-генератор шаблонов"
        aria-expanded={opened}
        aria-controls="template-assistant-panel"
        onClick={() => (opened ? close() : setOpened(true))}
      >
        <Sparkles size={19} aria-hidden="true" /> ИИ-генератор
      </button>
      {opened && (
        <section
          id="template-assistant-panel"
          role="dialog"
          aria-modal="false"
          aria-labelledby="template-assistant-title"
          className={`assistance-panel template-assistant-panel${expanded ? ' expanded' : ''}`}
          onKeyDown={(event) => {
            if (event.key === 'Escape') {
              event.preventDefault()
              event.stopPropagation()
              close()
            }
          }}
        >
          <div className="assistance-heading">
            <div>
              <strong id="template-assistant-title">
                ИИ-генератор шаблонов
              </strong>
              <span>Опишите задачу — соберём процесс</span>
            </div>
            <button
              type="button"
              className="quiet"
              aria-label="Очистить чат генератора"
              disabled={!!pending || !messages.length}
              onClick={() => {
                setMessages([])
                setError('')
              }}
            >
              <RotateCcw size={17} aria-hidden="true" />
            </button>
            <button
              type="button"
              className="quiet"
              aria-label={
                expanded
                  ? 'Уменьшить чат генератора'
                  : 'Развернуть чат генератора'
              }
              onClick={() => setExpanded(!expanded)}
            >
              {expanded ? <Minimize2 size={17} /> : <Maximize2 size={17} />}
            </button>
            <button
              type="button"
              className="quiet"
              aria-label="Свернуть генератор"
              onClick={close}
            >
              <X size={18} />
            </button>
          </div>
          <div className="assistance-body" ref={body}>
            {!messages.length && !pending && (
              <>
                <p>
                  Помогу создать шаблон с нуля или изменить текущий: добавлю
                  этапы, соединю их и настрою условия. Расскажите, какой
                  результат нужен.
                </p>
                <div className="assistance-suggestions">
                  {examples.map((example) => (
                    <button
                      type="button"
                      className="quiet"
                      key={example}
                      disabled={blocked}
                      onClick={() => {
                        setDraft(example)
                        composer.current?.focus()
                      }}
                    >
                      {example}
                    </button>
                  ))}
                </div>
              </>
            )}
            <div
              className="assistance-messages"
              role="log"
              aria-label="Переписка с генератором"
              aria-live="polite"
            >
              {messages.map((message, index) => (
                <div
                  key={index}
                  className={`assistance-message ${message.role}`}
                >
                  <strong>
                    {message.role === 'user' ? 'Вы' : 'ИИ-генератор'}
                  </strong>
                  <p>{message.content}</p>
                </div>
              ))}
              {pending && (
                <>
                  <div className="assistance-message user">
                    <strong>Вы</strong>
                    <p>{pending}</p>
                  </div>
                  <p role="status">Продумываю процесс и проверяю изменения…</p>
                </>
              )}
            </div>
            {error && (
              <p className="error" role="alert">
                {error}
              </p>
            )}
          </div>
          <div className="template-assistant-status">
            <span>
              {undo
                ? 'Изменения применены на холсте. Для сохранения нажмите «Сохранить» в редакторе.'
                : 'ИИ меняет черновик. Сохраните шаблон, когда результат вас устроит.'}
            </span>
            {undo && (
              <button
                type="button"
                className="quiet"
                disabled={!canUndo}
                title={
                  canUndo
                    ? 'Вернуть схему до последнего изменения ИИ'
                    : 'Отмена доступна, пока схема не изменена вручную'
                }
                onClick={() => {
                  if (!canUndo || !undo) return
                  onApply(undo.before)
                  setUndo(null)
                  setMessages((previous) => [
                    ...previous,
                    {
                      role: 'assistant',
                      content:
                        'Последнее изменение ИИ отменено. На холсте восстановлен предыдущий вариант.',
                    },
                  ])
                }}
              >
                <Undo2 size={15} aria-hidden="true" /> Отменить изменение ИИ
              </button>
            )}
          </div>
          <form
            className="assistance-composer"
            onSubmit={(event) => {
              event.preventDefault()
              void send()
            }}
          >
            <label htmlFor="template-assistant-model">Модель</label>
            <select
              id="template-assistant-model"
              disabled={!!pending || !models.data?.length}
              value={
                selectedModel
                  ? `${selectedModel.connection_id}:${selectedModel.model_id}`
                  : ''
              }
              onChange={(event) => setModelKey(event.target.value)}
            >
              {!models.data?.length && (
                <option value="">
                  {models.isPending
                    ? 'Загрузка моделей…'
                    : 'Нет доступных моделей'}
                </option>
              )}
              {models.data?.map((model) => (
                <option
                  key={`${model.connection_id}:${model.model_id}`}
                  value={`${model.connection_id}:${model.model_id}`}
                >
                  {model.connection_name} · {model.model_id}
                </option>
              ))}
            </select>
            {models.isError && (
              <p className="error" role="alert">
                Не удалось загрузить модели.{' '}
                <button
                  type="button"
                  className="quiet"
                  onClick={() => void models.refetch()}
                >
                  Повторить
                </button>
              </p>
            )}
            {models.isSuccess && !models.data.length && (
              <p>
                Добавьте подключение и модель в «Настройки → Подключения», затем
                откройте генератор.
              </p>
            )}
            {readOnly && (
              <p>Для изменения этого шаблона создайте редактируемую копию.</p>
            )}
            <label className="sr-only" htmlFor="template-assistant-message">
              Задача для генератора
            </label>
            <textarea
              ref={composer}
              id="template-assistant-message"
              rows={3}
              maxLength={4000}
              placeholder="Какой процесс создать или что изменить?"
              value={draft}
              disabled={blocked}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (
                  event.key === 'Enter' &&
                  !event.shiftKey &&
                  !event.nativeEvent.isComposing
                ) {
                  event.preventDefault()
                  void send()
                }
              }}
            />
            <div className="assistance-send-row">
              <span className="muted">
                Enter — отправить · Shift+Enter — новая строка
              </span>
              {pending ? (
                <button
                  key="cancel"
                  type="button"
                  className="quiet"
                  onClick={(event) => {
                    event.preventDefault()
                    cancel()
                  }}
                >
                  Остановить ожидание
                </button>
              ) : (
                <button
                  key="send"
                  type="submit"
                  disabled={blocked || !csrf || !selectedModel || !draft.trim()}
                >
                  <Send size={16} aria-hidden="true" /> Отправить
                </button>
              )}
            </div>
          </form>
        </section>
      )}
    </div>
  )
}
