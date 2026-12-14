import { useEffect, useRef, useState } from 'react'
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import { ApiError } from '../../api/client'
import { bindingsApi } from '../../api/bindings'
import {
  nativeChatsApi,
  type NativeMessageItem,
  type NativeTurnRecord,
} from '../../api/native_chats'
import {
  chatsApi,
  describeError,
  messagesApi,
  projectsApi,
  type Chat,
  type Message,
  type Project,
} from '../../api/projects'
import {
  SOURCE_KIND_LABELS,
  TRANSFER_MODE_LABELS,
  formatTransferTimestamp,
  type TransferMode,
} from '../../api/transfers'
import { ChatRunsList, LaunchRunDialog } from '../runs/LaunchRunDialog'
import { RunScreen } from '../runs/RunsPanel'
import { ChatRunProgress } from '../runs/ChatRunProgress'
import { runsApi } from '../../api/runs'
import { formatDateTime } from '../../app/format'
import { useCsrfToken } from '../../app/session'
import { useAssistance } from '../assistance/context'
import { CouncilPanel, CouncilReviewer } from '../planning/CouncilPanel'
import {
  planningApi,
  type PlanningJobView,
  type PlanningSource,
} from '../../api/planning'
import type {
  TransferOperationType,
  TransferWizardRequest,
} from '../transfers/TransferWizardModal'
import type { NativeSelectedSession } from './ChatsPanel'

export interface ChatViewProps {
  projectId: string | null
  projectCwd?: string | null
  chat: Chat | null
  nativeSession?: NativeSelectedSession | null
  draftText: string
  onDraftChange: (text: string) => void
  onArchived: (id: string) => void
  onOpenTemplates: (templateId?: string) => void
  onOpenTransfer?: (request: TransferWizardRequest) => void
}

export function ChatView(props: ChatViewProps) {
  if (props.nativeSession) {
    return (
      <NativeChatView
        session={props.nativeSession}
        draftText={props.draftText}
        onDraftChange={props.onDraftChange}
        onOpenTransfer={props.onOpenTransfer}
      />
    )
  }
  return <IdeChatView {...props} />
}

function IdeChatView({
  projectId,
  projectCwd,
  chat,
  onArchived,
  draftText,
  onDraftChange,
  onOpenTemplates,
  onOpenTransfer,
}: ChatViewProps) {
  const assistance = useAssistance()
  const client = useQueryClient()
  const csrf = useCsrfToken()
  const [launchOpen, setLaunchOpen] = useState(false)
  const [openRunId, setOpenRunId] = useState<string | null>(null)
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null)
  const [lastLaunched, setLastLaunched] = useState<string | null>(null)
  const [councilOpen, setCouncilOpen] = useState(false)
  const [councilJobId, setCouncilJobId] = useState<string | null>(null)
  const [planningSource, setPlanningSource] = useState<PlanningSource | null>(
    null,
  )
  const councilJobs = useQuery({
    queryKey: ['planning-jobs', chat?.id],
    queryFn: () =>
      planningApi.list({ chatId: chat!.id, includeCompleted: true }),
    enabled: Boolean(chat),
    refetchInterval: 5000,
  })
  const runs = useQuery({
    queryKey: [
      'runs_for_chat',
      { projectId: projectId ?? '', chatId: chat?.id ?? '' },
    ],
    queryFn: () => runsApi.list({ projectId: projectId!, chatId: chat!.id }),
    enabled: Boolean(projectId && chat),
    refetchInterval: 3000,
  })
  const selectedRun =
    runs.data?.find((run) => run.id === selectedRunId) ??
    runs.data?.find(
      (run) => !['completed', 'failed', 'cancelled'].includes(run.state),
    ) ??
    runs.data?.[0]

  const messages = useInfiniteQuery({
    queryKey: ['messages', { chatId: chat?.id ?? '' }],
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) =>
      messagesApi.list({
        chatId: chat!.id,
        limit: 200,
        latest: true,
        beforeId: pageParam,
      }),
    getNextPageParam: (page) => (page.length === 200 ? page[0].id : undefined),
    enabled: Boolean(chat),
  })

  const project = useQuery({
    queryKey: ['project', { projectId: projectId ?? '' }],
    queryFn: () => projectsApi.list({ includeArchived: true }),
    enabled: Boolean(projectId),
    select: (list) => list.find((item) => item.id === projectId) ?? null,
  })

  const bindings = useQuery({
    queryKey: ['bindings', { projectId: projectId ?? '' }],
    queryFn: () => bindingsApi.list({ projectId: projectId ?? undefined }),
    enabled: Boolean(projectId),
  })

  const archiveChat = useMutation({
    mutationFn: () =>
      chatsApi.archive(
        chat!.id,
        { archive: true, expected_version: chat!.version },
        csrf,
      ),
    onSuccess: (archived) => {
      client.setQueryData<Chat[]>(
        ['chats', { projectId, includeArchived: false }],
        (previous = []) => previous.filter((item) => item.id !== archived.id),
      )
      void client.invalidateQueries({
        queryKey: ['chats', { projectId, includeArchived: false }],
      })
      onArchived(archived.id)
    },
  })

  const createMessage = useMutation({
    mutationFn: () =>
      messagesApi.create(
        chat!.id,
        { content: draftText.trim(), role: 'user' },
        csrf,
      ),
    onSuccess: () => {
      onDraftChange('')
      void client.invalidateQueries({
        queryKey: ['messages', { chatId: chat!.id }],
      })
    },
  })

  const projectValue: Project | null = project.data ?? null

  const councilJob = useQuery({
    queryKey: ['planning-job', councilJobId],
    queryFn: () => planningApi.get(councilJobId!),
    enabled: Boolean(councilJobId),
    refetchInterval: (query) => {
      const data = query.state.data as PlanningJobView | undefined
      if (!data) return false
      if (
        data.state === 'confirmed' ||
        data.state === 'cancelled' ||
        data.state === 'failed'
      ) {
        return false
      }
      return 3000
    },
  })

  function triggerIdeTransfer(operation: TransferOperationType) {
    if (!chat || !onOpenTransfer) return
    onOpenTransfer({
      initialOperation: operation,
      sourceKind: 'ide',
      sourceProfileId: null,
      sourceProjectId: projectId,
      sourceCwd: projectValue?.workspace.normalized_path ?? projectCwd ?? null,
      selectedSessionIds: [chat.id],
    })
  }

  if (!chat) {
    return (
      <section className="main-pane">
        <header className="main-header">
          <h2>Диалог не выбран</h2>
          <span className="muted">
            Создайте или выберите диалог, чтобы начать работу.
          </span>
        </header>
      </section>
    )
  }

  return (
    <section className="main-pane" aria-labelledby="chat-title">
      <header className="main-header">
        <div>
          <span className="eyebrow">Диалог</span>
          <h2 id="chat-title">{chat.title}</h2>
          {projectId && (
            <button
              type="button"
              className="quiet"
              onClick={() =>
                assistance.open({
                  zone: 'chat',
                  project_id: projectId,
                  chat_id: chat.id,
                })
              }
            >
              Спросить ИИ об этом диалоге
            </button>
          )}
          <span className="muted">
            Создан {formatDateTime(chat.created_at)} · обновлён{' '}
            {formatDateTime(chat.updated_at)}
          </span>
        </div>
        <div className="actions chat-header-actions">
          <button
            type="button"
            className="quiet primary"
            onClick={() => setLaunchOpen(true)}
            disabled={
              !csrf ||
              archiveChat.isPending ||
              createMessage.isPending ||
              !projectValue ||
              projectValue.archived ||
              chat.archived
            }
            aria-label="Запустить шаблон"
            title="START — запустить шаблон"
          >
            <span aria-hidden="true">▶</span> Запустить шаблон
          </button>
          <button
            type="button"
            className="quiet"
            onClick={() => setCouncilOpen(true)}
            disabled={
              !csrf ||
              archiveChat.isPending ||
              createMessage.isPending ||
              !projectValue ||
              projectValue.archived ||
              chat.archived
            }
            aria-label="Составить план несколькими моделями"
          >
            Совет моделей
          </button>
          {onOpenTransfer ? (
            <>
              <button
                type="button"
                className="quiet"
                onClick={() => triggerIdeTransfer('copy_chat')}
                disabled={archiveChat.isPending || createMessage.isPending}
              >
                Копировать в…
              </button>
              <button
                type="button"
                className="quiet"
                onClick={() => triggerIdeTransfer('continue_in')}
                disabled={archiveChat.isPending || createMessage.isPending}
              >
                Продолжить в…
              </button>
              <button
                type="button"
                className="quiet"
                onClick={() => triggerIdeTransfer('move_chat')}
                disabled={archiveChat.isPending || createMessage.isPending}
              >
                Перенести в…
              </button>
            </>
          ) : null}
          <button
            type="button"
            className="quiet danger"
            onClick={() => archiveChat.mutate()}
            disabled={archiveChat.isPending || createMessage.isPending || !csrf}
            aria-label="Архивировать диалог"
          >
            {archiveChat.isPending ? 'Архивируем…' : 'Архивировать'}
          </button>
        </div>
      </header>
      {project.error ? (
        <p role="alert" className="error">
          Не удалось загрузить проект: {describeError(project.error)}{' '}
          <button type="button" onClick={() => void project.refetch()}>
            Повторить загрузку проекта
          </button>
        </p>
      ) : null}
      {lastLaunched ? (
        <p className="hint" role="status">
          Запуск создан. Этапы и сообщения агента отображаются в этом диалоге.
        </p>
      ) : null}
      {archiveChat.error ? (
        <p className="error" role="alert">
          {renderMessageError(archiveChat.error)}
        </p>
      ) : null}
      {messages.hasNextPage ? (
        <button
          type="button"
          className="quiet"
          disabled={messages.isFetchingNextPage}
          onClick={() => void messages.fetchNextPage()}
        >
          Загрузить более ранние сообщения
        </button>
      ) : null}
      <MessagesList
        messages={
          messages.data ? [...messages.data.pages].reverse().flat() : []
        }
        loading={messages.isLoading}
        error={messages.error ? describeError(messages.error) : null}
      />
      {selectedRun ? (
        <ChatRunProgress
          key={`progress:${selectedRun.id}`}
          runId={selectedRun.id}
          onDetails={() => setOpenRunId(selectedRun.id)}
          onNewRun={() => setLaunchOpen(true)}
          onRestarted={(id) => setSelectedRunId(id)}
        />
      ) : null}
      <form
        className="composer"
        onSubmit={(event) => {
          event.preventDefault()
          createMessage.mutate()
        }}
      >
        <label htmlFor="message-input" className="muted">
          Новое сообщение
        </label>
        <textarea
          id="message-input"
          value={draftText}
          onChange={(event) => onDraftChange(event.target.value)}
          placeholder="Опишите задачу или отправьте пояснение…"
          rows={4}
          disabled={!csrf || createMessage.isPending || archiveChat.isPending}
        />
        {createMessage.error ? (
          <p className="error" role="alert">
            {renderMessageError(createMessage.error)}
          </p>
        ) : null}
        <footer>
          <span className="muted">
            Это заметка диалога. Для ответа работающему агенту используйте поле
            внутри текущего этапа.
          </span>
          <button
            type="submit"
            disabled={
              createMessage.isPending ||
              archiveChat.isPending ||
              !draftText.trim() ||
              !csrf
            }
          >
            {createMessage.isPending ? 'Отправляем…' : 'Отправить'}
          </button>
        </footer>
      </form>
      <section className="chat-runs" aria-labelledby="chat-runs-title">
        <header>
          <h3 id="chat-runs-title">Запуски этого диалога</h3>
          <span className="muted">
            История запусков, созданных для выбранного диалога.
          </span>
        </header>
        <ChatRunsList
          projectId={projectId ?? ''}
          chatId={chat.id}
          onSelectRun={(id) => {
            setSelectedRunId(id)
            setOpenRunId(id)
          }}
        />
      </section>
      {launchOpen && projectValue ? (
        <LaunchRunDialog
          planningSource={planningSource}
          project={projectValue}
          chat={chat}
          draft={draftText}
          bindings={bindings.data ?? []}
          bindingsLoading={bindings.isLoading}
          bindingsError={bindings.error}
          onRetryBindings={() => void bindings.refetch()}
          onOpenTemplates={onOpenTemplates}
          onClose={() => {
            setLaunchOpen(false)
            setPlanningSource(null)
          }}
          onLaunched={(run) => {
            setLaunchOpen(false)
            setPlanningSource(null)
            setLastLaunched(run.id)
            setSelectedRunId(run.id)
            void client.invalidateQueries({ queryKey: ['runs_for_chat'] })
          }}
        />
      ) : null}
      {councilJobs.error ? (
        <p role="alert">
          Не удалось загрузить планы.{' '}
          <button onClick={() => void councilJobs.refetch()}>
            Повторить загрузку планов
          </button>
        </p>
      ) : null}
      {councilJobs.data?.length ? (
        <section className="chat-runs" aria-label="Планы этого диалога">
          <h3>Планы этого диалога</h3>
          {councilJobs.data.map((job) => (
            <button key={job.id} onClick={() => setCouncilJobId(job.id)}>
              {job.task_text.slice(0, 70)} · {job.state}
            </button>
          ))}
        </section>
      ) : null}
      {councilJob.error ? (
        <p role="alert">
          Не удалось загрузить план.{' '}
          <button onClick={() => void councilJob.refetch()}>
            Повторить загрузку плана
          </button>
        </p>
      ) : null}
      {councilOpen && projectValue ? (
        <CouncilPanel
          projectId={projectValue.id}
          chatId={chat.id}
          open={councilOpen}
          onClose={() => setCouncilOpen(false)}
          onLaunched={(job) => {
            setCouncilJobId(job.id)
            setCouncilOpen(false)
            void client.invalidateQueries({ queryKey: ['planning-jobs'] })
          }}
        />
      ) : null}
      {councilJobId && councilJob.data ? (
        <CouncilReviewer
          job={councilJob.data}
          onClose={() => setCouncilJobId(null)}
          onUse={(source) => {
            setPlanningSource(source)
            setCouncilJobId(null)
            setLaunchOpen(true)
          }}
        />
      ) : null}
      {openRunId ? (
        <RunScreen
          key={`details:${openRunId}`}
          runId={openRunId}
          onClose={() => setOpenRunId(null)}
        />
      ) : null}
    </section>
  )
}

function isTurnActive(status: string | undefined): boolean {
  if (!status) return false
  return [
    'accepted',
    'queued',
    'pending',
    'running',
    'in_progress',
    'started',
  ].includes(status.toLowerCase())
}

function labelTurnStatus(status: string): string {
  switch (status.toLowerCase()) {
    case 'accepted':
      return 'Запрос принят, агент работает…'
    case 'queued':
    case 'pending':
      return 'В очереди…'
    case 'running':
    case 'in_progress':
    case 'started':
      return 'Агент формирует ответ…'
    case 'completed':
    case 'succeeded':
    case 'done':
      return 'Ответ получен'
    case 'failed':
    case 'error':
      return 'Ошибка выполнения'
    case 'cancelled':
      return 'Отменено'
    default:
      return status
  }
}

function formatProvenanceHeading(provenance: Record<string, unknown>): string {
  const mode = provenance.mode
  if (mode === 'context_handoff' || mode === 'first_message_draft') {
    return 'Переданный контекст'
  }
  const sourceKind = provenance.source_kind
  const sourceLabel =
    sourceKind === 'ide' || sourceKind === 'codex' || sourceKind === 'opencode'
      ? SOURCE_KIND_LABELS[sourceKind]
      : null
  return sourceLabel
    ? `Скопировано из ${sourceLabel}`
    : 'Скопировано из другого профиля'
}

function renderNativeMessageText(item: NativeMessageItem): string {
  if (item.text && item.text.trim()) return item.text
  const parts = item.parts ?? []
  return parts
    .map((part) => {
      if (part.type === 'tool_excerpt') {
        const header = part.tool_name ? `[${part.tool_name}] ` : '[Инструмент] '
        return `${header}${part.text ?? ''}`.trim()
      }
      if (part.type === 'attachment') {
        return `[Вложение: ${part.filename ?? part.mime_type ?? 'файл'}]`
      }
      return part.text ?? ''
    })
    .filter(Boolean)
    .join('\n')
}

function NativeChatView({
  session,
  draftText,
  onDraftChange,
  onOpenTransfer,
}: {
  session: NativeSelectedSession
  draftText: string
  onDraftChange: (text: string) => void
  onOpenTransfer?: (request: TransferWizardRequest) => void
}) {
  const client = useQueryClient()
  const csrf = useCsrfToken()
  const listRef = useRef<HTMLOListElement>(null)
  const [activeTurn, setActiveTurn] = useState<NativeTurnRecord | null>(null)
  const lastCompletedTurnRef = useRef<string | null>(null)

  const messagesQuery = useInfiniteQuery({
    queryKey: ['native-messages', session.profileId, session.sessionId],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      nativeChatsApi.listSessionMessages(
        session.profileId,
        session.sessionId,
        { cursor: pageParam, limit: 100 },
        signal,
      ),
    getNextPageParam: (page) =>
      page.has_more && page.next_cursor ? page.next_cursor : undefined,
    enabled: Boolean(session.profileId && session.sessionId),
  })

  const sendTurn = useMutation({
    mutationFn: (text: string) =>
      nativeChatsApi.sendTurn(
        session.profileId,
        session.sessionId,
        { text },
        csrf,
      ),
    onSuccess: (turn) => {
      onDraftChange('')
      setActiveTurn(turn)
      void client.invalidateQueries({
        queryKey: ['native-messages', session.profileId, session.sessionId],
      })
      void client.invalidateQueries({ queryKey: ['unified-sessions'] })
    },
  })

  const turnPoll = useQuery({
    queryKey: [
      'native-turn',
      session.profileId,
      session.sessionId,
      activeTurn?.turn_id ?? '',
    ],
    queryFn: ({ signal }) =>
      nativeChatsApi.getTurn(
        session.profileId,
        session.sessionId,
        activeTurn!.turn_id,
        signal,
      ),
    enabled: Boolean(activeTurn && isTurnActive(activeTurn.status)),
    refetchInterval: (query) => {
      const status = query.state.data?.status ?? activeTurn?.status
      return isTurnActive(status) ? 1500 : false
    },
  })

  const displayedTurn = turnPoll.data ?? activeTurn

  useEffect(() => {
    if (
      displayedTurn &&
      !isTurnActive(displayedTurn.status) &&
      lastCompletedTurnRef.current !==
        `${displayedTurn.turn_id}:${displayedTurn.status}`
    ) {
      lastCompletedTurnRef.current = `${displayedTurn.turn_id}:${displayedTurn.status}`
      void client.invalidateQueries({
        queryKey: ['native-messages', session.profileId, session.sessionId],
      })
      void client.refetchQueries({
        queryKey: ['native-messages', session.profileId, session.sessionId],
      })
      void client.invalidateQueries({ queryKey: ['unified-sessions'] })
    }
  }, [client, displayedTurn, session.profileId, session.sessionId])

  const firstPage = messagesQuery.data?.pages[0]
  const provenance = firstPage?.provenance ?? session.provenance ?? null
  const hasProvenance =
    provenance !== null && Object.keys(provenance).length > 0
  const savedHistoryMessages = firstPage?.saved_history_messages ?? null

  const allMessages: NativeMessageItem[] = []
  const seenKeys = new Set<string>()
  for (const page of messagesQuery.data?.pages ?? []) {
    for (const msg of page.items ?? []) {
      const key = msg.external_id ?? `ord:${msg.ordinal}`
      if (seenKeys.has(key)) continue
      seenKeys.add(key)
      allMessages.push(msg)
    }
  }
  allMessages.sort((a, b) => a.ordinal - b.ordinal)

  const lastMessageKey =
    allMessages.at(-1)?.external_id ?? allMessages.at(-1)?.ordinal
  useEffect(() => {
    if (listRef.current) {
      listRef.current.scrollTop = listRef.current.scrollHeight
    }
  }, [lastMessageKey])

  function triggerNativeTransfer(operation: TransferOperationType) {
    if (!onOpenTransfer) return
    onOpenTransfer({
      initialOperation: operation,
      sourceKind: session.sourceKind,
      sourceProfileId: session.profileId,
      sourceProjectId: session.externalProjectId,
      sourceCwd: session.cwd,
      selectedSessionIds: [session.sessionId],
    })
  }

  const provenanceMode =
    provenance && typeof provenance.mode === 'string'
      ? (provenance.mode as TransferMode)
      : null
  const provenanceSourceKind =
    provenance &&
    (provenance.source_kind === 'ide' ||
      provenance.source_kind === 'codex' ||
      provenance.source_kind === 'opencode')
      ? provenance.source_kind
      : null
  const provenanceSourceTitle =
    provenance && typeof provenance.source_title === 'string'
      ? provenance.source_title
      : null
  const provenanceSourceSessionId =
    provenance && typeof provenance.source_session_id === 'string'
      ? provenance.source_session_id
      : null

  return (
    <section className="main-pane" aria-labelledby="chat-title">
      <header className="main-header">
        <div>
          <span className="eyebrow">
            {SOURCE_KIND_LABELS[session.sourceKind]}
            {session.profileName ? ` · ${session.profileName}` : ''}
          </span>
          <h2 id="chat-title">{session.title}</h2>
          <div className="meta meta-wrap">
            {session.cwd ? (
              <span className="muted" title={session.cwd}>
                {session.cwd}
              </span>
            ) : null}
            {session.sessionKind === 'branch' ? (
              <span className="pill plain">Ветка</span>
            ) : session.sessionKind === 'service' ? (
              <span className="pill plain">Служебный</span>
            ) : null}
            {session.archived ? (
              <span className="pill plain">Архив</span>
            ) : null}
          </div>
        </div>
        <div className="actions chat-header-actions">
          <button
            type="button"
            className="quiet"
            disabled={messagesQuery.isFetching}
            onClick={() => void messagesQuery.refetch()}
          >
            {messagesQuery.isFetching ? 'Обновляем…' : 'Обновить'}
          </button>
          {onOpenTransfer ? (
            <>
              <button
                type="button"
                className="quiet"
                onClick={() => triggerNativeTransfer('copy_chat')}
              >
                Копировать в…
              </button>
              <button
                type="button"
                className="quiet"
                onClick={() => triggerNativeTransfer('continue_in')}
              >
                Продолжить в…
              </button>
              <button
                type="button"
                className="quiet"
                onClick={() => triggerNativeTransfer('move_chat')}
              >
                Перенести в…
              </button>
            </>
          ) : null}
        </div>
      </header>

      {hasProvenance ||
      (savedHistoryMessages && savedHistoryMessages.length > 0) ? (
        <section
          className="provenance-banner"
          aria-label="Происхождение диалога"
        >
          <strong>
            {hasProvenance
              ? formatProvenanceHeading(provenance)
              : 'Переданный контекст'}
          </strong>
          {hasProvenance ? (
            <div className="muted">
              {provenanceSourceKind ? (
                <>Источник: {SOURCE_KIND_LABELS[provenanceSourceKind]}</>
              ) : null}
              {provenanceSourceTitle ? <> · «{provenanceSourceTitle}»</> : null}
              {!provenanceSourceTitle && provenanceSourceSessionId ? (
                <>
                  {' '}
                  · <code>{provenanceSourceSessionId}</code>
                </>
              ) : null}
              {provenanceMode && TRANSFER_MODE_LABELS[provenanceMode] ? (
                <> · Режим: {TRANSFER_MODE_LABELS[provenanceMode]}</>
              ) : null}
            </div>
          ) : null}
          {savedHistoryMessages && savedHistoryMessages.length > 0 ? (
            <details className="saved-history-details">
              <summary>
                Сохранённая в IDE история ({savedHistoryMessages.length})
              </summary>
              <ol
                className="messages saved-history-list"
                aria-label="Сохранённая в IDE история"
              >
                {savedHistoryMessages.map((msg) => (
                  <li
                    key={msg.external_id ?? `saved:${msg.ordinal}`}
                    className={`message role-${msg.role ?? 'user'}`}
                  >
                    <header>
                      <span className="role">
                        {labelRole(msg.role ?? 'user')}
                      </span>
                      <span className="muted">
                        {formatTransferTimestamp(msg.created_at)}
                      </span>
                    </header>
                    <p>{renderNativeMessageText(msg)}</p>
                  </li>
                ))}
              </ol>
            </details>
          ) : null}
        </section>
      ) : null}

      {messagesQuery.hasNextPage ? (
        <button
          type="button"
          className="quiet"
          disabled={messagesQuery.isFetchingNextPage}
          onClick={() => void messagesQuery.fetchNextPage()}
        >
          {messagesQuery.isFetchingNextPage ? 'Загружаем…' : 'Загрузить ещё'}
        </button>
      ) : null}

      {messagesQuery.isLoading ? (
        <p className="panel-empty" role="status">
          Загружаем сообщения…
        </p>
      ) : messagesQuery.error ? (
        <div className="panel-empty">
          <p className="error" role="alert">
            {describeError(messagesQuery.error)}
          </p>
          <button
            type="button"
            className="quiet"
            onClick={() => void messagesQuery.refetch()}
          >
            Повторить
          </button>
        </div>
      ) : allMessages.length === 0 ? (
        <p className="panel-empty">
          Сообщений ещё нет. Отправьте первое сообщение в этот диалог.
        </p>
      ) : (
        <ol ref={listRef} className="messages" aria-label="Сообщения диалога">
          {allMessages.map((message) => (
            <li
              key={message.external_id ?? `ord:${message.ordinal}`}
              className={`message role-${message.role ?? 'user'}`}
            >
              <header>
                <span className="role">
                  {labelRole(message.role ?? 'user')}
                </span>
                <span className="muted">
                  {formatTransferTimestamp(message.created_at)}
                </span>
              </header>
              <p>{renderNativeMessageText(message)}</p>
            </li>
          ))}
        </ol>
      )}

      {displayedTurn ? (
        <div className="probe-summary" role="status" aria-live="polite">
          <div className="meta">
            <strong>{labelTurnStatus(displayedTurn.status)}</strong>
            {isTurnActive(displayedTurn.status) ? (
              <button
                type="button"
                className="quiet"
                disabled={turnPoll.isFetching}
                onClick={() => void turnPoll.refetch()}
              >
                Проверить статус
              </button>
            ) : null}
          </div>
          {displayedTurn.assistant_text ? (
            <p className="native-turn-reply">{displayedTurn.assistant_text}</p>
          ) : null}
        </div>
      ) : null}

      <form
        className="composer"
        onSubmit={(event) => {
          event.preventDefault()
          if (!draftText.trim() || sendTurn.isPending) return
          sendTurn.mutate(draftText.trim())
        }}
      >
        <label htmlFor="message-input" className="muted">
          Новое сообщение
        </label>
        <textarea
          id="message-input"
          value={draftText}
          onChange={(event) => onDraftChange(event.target.value)}
          placeholder={`Отправить сообщение в ${SOURCE_KIND_LABELS[session.sourceKind]}…`}
          rows={4}
          disabled={!csrf || sendTurn.isPending || session.archived}
        />
        {sendTurn.error ? (
          <p className="error" role="alert">
            {renderMessageError(sendTurn.error)}
          </p>
        ) : null}
        <footer>
          <span className="muted">
            Сообщение будет отправлено напрямую в нативную сессию{' '}
            {SOURCE_KIND_LABELS[session.sourceKind]}.
          </span>
          <button
            type="submit"
            disabled={
              sendTurn.isPending ||
              !draftText.trim() ||
              !csrf ||
              session.archived
            }
          >
            {sendTurn.isPending ? 'Отправляем…' : 'Отправить'}
          </button>
        </footer>
      </form>
    </section>
  )
}

interface MessagesListProps {
  messages: Message[]
  loading: boolean
  error: string | null
}

function MessagesList({ messages, loading, error }: MessagesListProps) {
  const listRef = useRef<HTMLOListElement>(null)
  const lastId = messages.at(-1)?.id
  useEffect(() => {
    if (listRef.current)
      listRef.current.scrollTop = listRef.current.scrollHeight
  }, [lastId])
  if (loading) {
    return (
      <p className="panel-empty" role="status">
        Загружаем сообщения…
      </p>
    )
  }
  if (error) {
    return <p className="error">{error}</p>
  }
  if (messages.length === 0) {
    return (
      <p className="panel-empty">
        Сообщений ещё нет. Отправьте первое пояснение или задачу.
      </p>
    )
  }
  return (
    <ol ref={listRef} className="messages" aria-label="Сообщения диалога">
      {messages.map((message) => (
        <li key={message.id} className={`message role-${message.role}`}>
          <header>
            <span className="role">{labelRole(message.role)}</span>
            <span className="muted">{formatDateTime(message.created_at)}</span>
          </header>
          <p>{message.content}</p>
        </li>
      ))}
    </ol>
  )
}

function labelRole(role: string): string {
  switch (role) {
    case 'user':
      return 'Вы'
    case 'assistant':
      return 'Ассистент'
    case 'system':
      return 'Система'
    case 'note':
      return 'Заметка'
    default:
      return role
  }
}

function renderMessageError(error: unknown): string {
  if (error instanceof ApiError) return error.body.message
  return describeError(error)
}
