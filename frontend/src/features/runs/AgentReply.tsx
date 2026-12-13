import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { ApiError } from '../../api/client'
import {
  describeRunError,
  runsApi,
  type RunCommand,
  type RunObservation,
  type RunRecord,
} from '../../api/runs'
import { useCsrfToken } from '../../app/session'

type Stage = NonNullable<RunObservation['nodes']>[number]

export function AgentReply({
  runId,
  run,
  node,
  question,
}: {
  runId: string
  run: RunRecord
  node: Stage
  question?: { payload: Record<string, unknown> }
}) {
  const client = useQueryClient()
  const csrf = useCsrfToken()
  const [text, setText] = useState('')
  const [answers, setAnswers] = useState<Record<number, string>>({})
  const questions = (
    Array.isArray(question?.payload.questions) ? question.payload.questions : []
  ) as Array<{ question: string; options: string[] }>
  const permission =
    question?.payload.kind === 'permission' ? question.payload : undefined
  const mutation = useMutation({
    mutationFn: (body: RunCommand) => runsApi.submitCommand(runId, body, csrf),
    onSuccess: () => {
      setText('')
      setAnswers({})
      void client.invalidateQueries({ queryKey: ['chat_stage_history', runId] })
      void client.invalidateQueries({ queryKey: ['run_snapshot', runId] })
      void client.invalidateQueries({ queryKey: ['sidebar_activity'] })
    },
    onError: () => {
      void client.invalidateQueries({ queryKey: ['run_snapshot', runId] })
    },
  })
  const uncertain =
    mutation.isError &&
    (!(mutation.error instanceof ApiError) || mutation.error.status >= 500)
  const ready = questions.length
    ? questions.every((_, i) => answers[i]?.trim())
    : text.trim()
  return (
    <form
      className="agent-reply"
      onSubmit={(event) => {
        event.preventDefault()
        if (!ready || !csrf || mutation.isPending || uncertain) return
        mutation.mutate({
          command_id: crypto.randomUUID(),
          command_type: 'message',
          expected_state_version: run.state_version,
          payload: {
            attempt_id: node.attempt_id,
            text: questions.length
              ? questions
                  .map((q, i) => `${q.question}\n${answers[i]}`)
                  .join('\n\n')
              : text.trim(),
            ...(question
              ? {
                  question_id: question.payload.question_id,
                  answers: questions.map((_, i) => [answers[i]]),
                }
              : {}),
          },
        })
      }}
    >
      {permission ? (
        <>
          <strong>Агент запрашивает разрешение</strong>
          <p>{String(permission.permission ?? '')}</p>
          <pre>
            {JSON.stringify(
              { patterns: permission.patterns, details: permission.metadata },
              null,
              2,
            )}
          </pre>
          {(['once', 'reject'] as const).map((reply) => (
            <button
              key={reply}
              type="button"
              disabled={
                !csrf || mutation.isPending || mutation.isSuccess || uncertain
              }
              onClick={() =>
                mutation.mutate({
                  command_id: crypto.randomUUID(),
                  command_type: 'message',
                  expected_state_version: run.state_version,
                  payload: {
                    attempt_id: node.attempt_id,
                    permission_id: permission.permission_id,
                    permission_reply: reply,
                    text:
                      reply === 'once'
                        ? 'Разрешить действие один раз'
                        : 'Отклонить действие',
                  },
                })
              }
            >
              {reply === 'once' ? 'Разрешить один раз' : 'Отклонить'}
            </button>
          ))}
        </>
      ) : questions.length ? (
        <>
          <strong>Агент ожидает ответа</strong>
          {questions.map((q, i) => (
            <label key={i}>
              {q.question}
              <textarea
                value={answers[i] ?? ''}
                onChange={(event) =>
                  setAnswers({ ...answers, [i]: event.target.value })
                }
                required
                rows={2}
              />
              {q.options?.map((option) => (
                <button
                  type="button"
                  className="quiet"
                  key={option}
                  onClick={() => setAnswers({ ...answers, [i]: option })}
                >
                  {option}
                </button>
              ))}
            </label>
          ))}
        </>
      ) : (
        <label>
          Сообщение текущему агенту
          <textarea
            value={text}
            onChange={(event) => setText(event.target.value)}
            rows={2}
            required
            placeholder="Уточните задачу или ответьте агенту…"
          />
        </label>
      )}
      {mutation.error ? (
        <p className="error" role="alert">
          {describeRunError(mutation.error)}
        </p>
      ) : null}
      {mutation.isSuccess ? (
        <p role="status">Сообщение сохранено для передачи текущему агенту.</p>
      ) : null}
      {uncertain ? (
        <button
          type="button"
          onClick={() =>
            mutation.variables && mutation.mutate(mutation.variables)
          }
        >
          Проверить отправку сообщения
        </button>
      ) : null}
      {!permission ? (
        <button
          type="submit"
          disabled={!ready || !csrf || mutation.isPending || uncertain}
        >
          {mutation.isPending ? 'Отправляем…' : 'Отправить агенту'}
        </button>
      ) : null}
    </form>
  )
}
