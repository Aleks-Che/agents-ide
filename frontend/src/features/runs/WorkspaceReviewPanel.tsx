import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { request } from '../../api/client'
import type { ApiSchemas } from '../../api/generated'
import type { RunRecord } from '../../api/runs'
import { useCsrfToken } from '../../app/session'
import './workspace-review.css'

type Note = ApiSchemas['ReviewNote']
type File = ApiSchemas['ReviewFile']

function NoteEditor({
  file,
  busy,
  onSave,
}: {
  file: File
  busy: boolean
  onSave: (note: Note) => Promise<void>
}) {
  const [anchor, setAnchor] = useState('')
  const [text, setText] = useState('')
  return (
    <section className="review-editor">
      <div className="review-lines" aria-label="Изменения файла">
        {file.lines.map((line) => (
          <button
            key={line.anchor}
            type="button"
            className={'review-line ' + line.change}
            aria-pressed={anchor === line.anchor}
            onClick={() => setAnchor(anchor === line.anchor ? '' : line.anchor)}
          >
            <span>{line.anchor.split(':')[1]}</span>
            <code>
              {line.change === 'added'
                ? '+'
                : line.change === 'removed'
                  ? '−'
                  : ' '}{' '}
              {line.text}
            </code>
          </button>
        ))}
      </div>
      {file.truncated && <p>Показаны первые 300 строк сравнения.</p>}
      <label>
        Место замечания
        <select
          value={anchor}
          onChange={(event) => setAnchor(event.target.value)}
        >
          <option value="">Весь файл</option>
          {file.lines.map((line) => (
            <option key={line.anchor} value={line.anchor}>
              {line.anchor.startsWith('old:') ? 'До' : 'После'} · строка{' '}
              {line.anchor.split(':')[1]}
            </option>
          ))}
        </select>
      </label>
      <label>
        Замечание
        <textarea
          value={text}
          maxLength={1500}
          onChange={(event) => setText(event.target.value)}
        />
      </label>
      <button
        type="button"
        disabled={busy || !text.trim()}
        onClick={async () => {
          try {
            await onSave({
              path: file.path,
              fingerprint: file.fingerprint,
              anchor: anchor || null,
              text: text.trim(),
            })
            setText('')
          } catch {
            // The parent displays the mutation error and keeps the editor contents.
          }
        }}
      >
        Сохранить замечание
      </button>
    </section>
  )
}

export function WorkspaceReviewPanel({
  run,
  busy,
  onSubmit,
}: {
  run: RunRecord
  busy: boolean
  onSubmit: (payload: Record<string, unknown>) => void
}) {
  const [open, setOpen] = useState(false)
  const [path, setPath] = useState('')
  const [executionId, setExecutionId] = useState('')
  const csrf = useCsrfToken()
  const client = useQueryClient()
  const url = '/runs/' + run.id + '/review'
  const key = ['workspace_review', run.id]
  const review = useQuery({
    queryKey: [...key, run.state_version],
    queryFn: () => request<ApiSchemas['WorkspaceReview']>(url),
    enabled: open,
    retry: false,
  })
  const file = useQuery({
    queryKey: [...key, run.state_version, path],
    queryFn: async () =>
      (
        await request<ApiSchemas['WorkspaceReview']>(
          url + '?' + new URLSearchParams({ path }),
        )
      ).file,
    enabled: open && !!path,
    retry: false,
  })
  const draft = review.data?.draft
  const save = useMutation({
    mutationFn: (notes: Note[]) =>
      request<ApiSchemas['ReviewDraft']>(
        url,
        {
          method: 'PUT',
          body: JSON.stringify({ notes, revision: draft?.revision ?? 0 }),
        },
        csrf,
      ),
    onSuccess: (saved) => {
      client.setQueryData<ApiSchemas['WorkspaceReview']>(
        [...key, run.state_version],
        (old) => (old ? { ...old, draft: saved } : old),
      )
    },
  })
  const targets = review.data?.targets ?? []
  const target = targets.find((stage) => stage.execution_id === executionId)
  const locked =
    !csrf || busy || save.isPending || review.isFetching || file.isFetching
  return (
    <section className="workspace-review" aria-label="Ревью изменений">
      <button
        type="button"
        className="quiet"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
      >
        Ревью изменений
      </button>
      {open && (
        <>
          <p>
            Сравнение рабочего каталога с коммитом на момент старта
            {review.data && (
              <>
                {' '}
                <code>{review.data.base.slice(0, 12)}</code>
              </>
            )}
            .
          </p>
          <button
            type="button"
            className="quiet"
            disabled={locked}
            onClick={() => void client.invalidateQueries({ queryKey: key })}
          >
            Обновить ревью
          </button>
          {review.isPending && <p role="status">Загружаем сравнение…</p>}
          {[review.error, file.error, save.error].map(
            (error, i) =>
              error && (
                <p key={i} role="alert" className="error">
                  {error.message}
                </p>
              ),
          )}
          {review.data && (
            <>
              <label>
                Изменённый файл
                <select
                  value={path}
                  onChange={(event) => setPath(event.target.value)}
                >
                  <option value="">
                    {review.data.files.length
                      ? 'Выберите файл'
                      : 'Изменений нет'}
                  </option>
                  {review.data.files.map((name) => (
                    <option key={name}>{name}</option>
                  ))}
                </select>
              </label>
              {file.data && path === file.data.path && draft && (
                <NoteEditor
                  key={path + file.data.fingerprint}
                  file={file.data}
                  busy={
                    locked ||
                    (!draft.submitted_command && draft.notes.length >= 16)
                  }
                  onSave={async (note) => {
                    await save.mutateAsync(
                      draft.submitted_command ? [note] : [...draft.notes, note],
                    )
                  }}
                />
              )}
              {!!draft?.notes.length && (
                <>
                  <h4>
                    {draft.submitted_command
                      ? 'Переданные замечания'
                      : 'Сохранённые замечания'}
                  </h4>
                  <ul>
                    {draft.notes.map((note, i) => (
                      <li key={i}>
                        <code>
                          {note.path}
                          {note.anchor &&
                            ' · строка ' +
                              note.anchor.split(':')[1] +
                              (note.anchor.startsWith('old:')
                                ? ' до изменения'
                                : ' после изменения')}
                        </code>{' '}
                        — {note.text}
                        {file.data?.path === note.path &&
                          file.data.fingerprint !== note.fingerprint && (
                            <span role="status">
                              {' '}
                              · Файл изменился после ревью.
                            </span>
                          )}
                        {!draft.submitted_command && (
                          <button
                            type="button"
                            className="quiet"
                            disabled={locked}
                            onClick={() =>
                              save.mutate(draft.notes.filter((_, n) => n !== i))
                            }
                          >
                            Удалить замечание
                          </button>
                        )}
                      </li>
                    ))}
                  </ul>
                  {draft.submitted_command ? (
                    <p role="status">
                      Эта версия замечаний уже передана на исправление.
                    </p>
                  ) : (
                    <>
                      <label>
                        Этап для исправления
                        <select
                          value={target?.execution_id ?? ''}
                          onChange={(event) =>
                            setExecutionId(event.target.value)
                          }
                        >
                          <option value="">Выберите этап</option>
                          {targets.map((stage) => (
                            <option
                              key={stage.execution_id}
                              value={stage.execution_id}
                            >
                              {stage.label}
                            </option>
                          ))}
                        </select>
                      </label>
                      {!targets.length && (
                        <p>
                          Передача доступна для остановленного запуска с
                          посещённым этапом агента в текущем цикле до следующего
                          этапа плана или коммита.
                        </p>
                      )}
                      <button
                        type="button"
                        disabled={locked || !target}
                        onClick={() =>
                          target &&
                          onSubmit({
                            node_id: target.node_id,
                            execution_id: target.execution_id,
                            review_revision: draft.revision,
                          })
                        }
                      >
                        Передать замечания и перезапустить этап
                      </button>
                    </>
                  )}
                </>
              )}
            </>
          )}
        </>
      )}
    </section>
  )
}
