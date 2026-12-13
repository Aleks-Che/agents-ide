import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { getAttentionItems, type AttentionItem } from '../../api/activity'
import { planningApi } from '../../api/planning'
import { shortHash } from '../../app/format'
import { CouncilReviewer } from '../planning/CouncilPanel'
import { RunScreen } from './RunsPanel'
import { stateDescriptions, waitingDescriptions } from './observation'
import './attention-inbox.css'

const reasons: Record<string, string> = {
  agent_question: 'Агент ожидает ответа',
  agent_permission: 'Агент запрашивает разрешение',
  needs_answers: 'Совет моделей ожидает ответов',
  ready_for_confirmation: 'План ожидает подтверждения',
}

function reasonText(item: AttentionItem) {
  if (item.kind === 'planning' && item.state === 'failed') {
    return item.reason === 'failed'
      ? 'Ошибка подготовки плана'
      : `Ошибка подготовки плана · ${item.reason}`
  }
  return (
    reasons[item.reason] ??
    waitingDescriptions[item.reason] ??
    stateDescriptions[item.reason] ??
    item.reason
  )
}

export function AttentionInbox() {
  const [selected, setSelected] = useState<AttentionItem | null>(null)
  const inbox = useQuery({
    queryKey: ['sidebar_activity', 'attention'],
    queryFn: getAttentionItems,
    refetchInterval: 3000,
  })
  const council = useQuery({
    queryKey: ['planning-job', selected?.id],
    queryFn: () => planningApi.get(selected!.id),
    enabled: selected?.kind === 'planning',
    refetchInterval: 3000,
  })

  return (
    <section className="main-pane" aria-labelledby="attention-title">
      <header className="main-header">
        <h2 id="attention-title">Нужен ответ</h2>
      </header>
      {inbox.isLoading ? <p role="status">Загружаем запросы…</p> : null}
      {inbox.error ? (
        <p role="alert" className="error">
          {inbox.error.message}{' '}
          <button type="button" onClick={() => void inbox.refetch()}>
            Повторить загрузку
          </button>
        </p>
      ) : null}
      {inbox.data?.length === 0 && !inbox.error ? (
        <p>Запросов, требующих внимания, пока нет.</p>
      ) : null}
      {inbox.data?.length ? (
        <ul className="attention-list">
          {inbox.data.map((item) => (
            <li key={item.kind + item.id}>
              <div>
                <span className="muted">
                  {item.project_name} · {item.chat_title ?? 'Без диалога'} ·{' '}
                  {item.kind === 'run' ? 'Запуск' : 'Совет моделей'}{' '}
                  {shortHash(item.id)}
                </span>
                <strong>{reasonText(item)}</strong>
                {item.preview ? <span>{item.preview}</span> : null}
              </div>
              <button type="button" onClick={() => setSelected(item)}>
                Открыть
              </button>
            </li>
          ))}
        </ul>
      ) : null}
      {selected?.kind === 'run' ? (
        <RunScreen
          key={selected.id}
          runId={selected.id}
          initialInput={
            selected.question_id && selected.attempt_id
              ? {
                  attemptId: selected.attempt_id,
                  questionId: selected.question_id,
                }
              : undefined
          }
          onClose={() => setSelected(null)}
        />
      ) : null}
      {selected?.kind === 'planning' && council.data ? (
        <CouncilReviewer job={council.data} onClose={() => setSelected(null)} />
      ) : null}
      {selected?.kind === 'planning' && council.isLoading ? (
        <p role="status">Открываем план…</p>
      ) : null}
      {selected?.kind === 'planning' && council.error ? (
        <p role="alert" className="error">
          {council.error.message}{' '}
          <button onClick={() => void council.refetch()}>
            Повторить загрузку плана
          </button>
        </p>
      ) : null}
    </section>
  )
}
