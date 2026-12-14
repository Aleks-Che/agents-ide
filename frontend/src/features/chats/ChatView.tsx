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
  isNativeTurnRecoverableOrActive,
  isSourceKind,
  nativeChatsApi,
  nativeTurnPollQueryOptions,
  nativeTurnsQueryOptions,
  selectEffectiveNativeTurn,
  selectRecoveredNativeTurn,
  upsertNativeTurn,
  type NativeMessageItem,
  type NativeTurnRecord,
  type ResolveNativePermissionRequest,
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
    case 'waiting_permission':
      return 'Ожидает подтверждения разрешения инструмента…'
    case 'permission_denied':
      return 'Запрос разрешения инструмента отклонён'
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

interface ParsedPermissionOption {
  optionId: string
  label: string
  kind: string | null
}

interface ParsedPendingPermission {
  requestId: string
  sessionId: string
  title: string
  description: string | null
  options: ParsedPermissionOption[]
}

interface ParsedPermissionDeniedEvent {
  requestId: string | null
  toolTitle: string | null
  reason: string | null
  deniedByUser: boolean
  optionId: string | null
}

function asRecord(value: unknown): Record<string, unknown> | null {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    return value as Record<string, unknown>
  }
  return null
}

function nonEmptyString(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null
}

function labelPermissionOptionKind(kind: string | null): string | null {
  switch (kind?.toLowerCase()) {
    case 'allow_once':
      return 'Разрешить один раз'
    case 'allow_always':
      return 'Всегда разрешать'
    case 'reject_once':
      return 'Отклонить'
    case 'reject_always':
      return 'Всегда отклонять'
    default:
      return null
  }
}

function isRejectOptionKind(kind: string | null): boolean {
  const normalized = kind?.toLowerCase() ?? ''
  return (
    normalized === 'reject_once' ||
    normalized === 'reject_always' ||
    normalized === 'reject' ||
    normalized === 'deny' ||
    normalized === 'cancel'
  )
}

function isAllowOptionKind(kind: string | null): boolean {
  const normalized = kind?.toLowerCase() ?? ''
  return (
    normalized === 'allow_once' ||
    normalized === 'allow_always' ||
    normalized === 'allow' ||
    normalized === 'approve'
  )
}

function parsePendingPermission(
  raw: Record<string, unknown>,
  fallbackSessionId: string,
): ParsedPendingPermission | null {
  const requestId =
    nonEmptyString(raw.request_id) ??
    (typeof raw.request_id === 'number' ? String(raw.request_id) : null)
  if (!requestId) return null

  const sessionId = nonEmptyString(raw.session_id) ?? fallbackSessionId
  const toolCall = asRecord(raw.tool_call)
  const rawInput = asRecord(toolCall?.rawInput)
  const title =
    nonEmptyString(toolCall?.title) ??
    nonEmptyString(toolCall?.name) ??
    nonEmptyString(toolCall?.tool_name) ??
    'Запрос разрешения на выполнение инструмента'
  const description =
    nonEmptyString(toolCall?.description) ??
    nonEmptyString(toolCall?.summary) ??
    nonEmptyString(toolCall?.command) ??
    nonEmptyString(rawInput?.command) ??
    null

  const options: ParsedPermissionOption[] = []
  if (Array.isArray(raw.options)) {
    for (const entry of raw.options) {
      const opt = asRecord(entry)
      if (!opt) continue
      const optionId =
        nonEmptyString(opt.optionId) ?? nonEmptyString(opt.option_id)
      if (!optionId) continue
      const kind = nonEmptyString(opt.kind)
      const label =
        nonEmptyString(opt.name) ??
        nonEmptyString(opt.label) ??
        labelPermissionOptionKind(kind) ??
        optionId
      options.push({ optionId, label, kind })
    }
  }

  return {
    requestId,
    sessionId,
    title,
    description,
    options,
  }
}

function extractPermissionDeniedEvents(
  events: Array<Record<string, unknown>> | undefined,
): ParsedPermissionDeniedEvent[] {
  if (!events || events.length === 0) return []
  const result: ParsedPermissionDeniedEvent[] = []
  for (const ev of events) {
    if (ev.type !== 'permission.denied') continue
    const toolCall = asRecord(ev.tool_call)
    result.push({
      requestId:
        nonEmptyString(ev.request_id) ??
        (typeof ev.request_id === 'number' ? String(ev.request_id) : null),
      toolTitle:
        nonEmptyString(toolCall?.title) ??
        nonEmptyString(toolCall?.name) ??
        nonEmptyString(toolCall?.tool_name) ??
        null,
      reason: nonEmptyString(ev.reason),
      deniedByUser: Boolean(ev.denied_by_user),
      optionId: nonEmptyString(ev.option_id),
    })
  }
  return result
}

export interface NativeTurnStatusProps {
  turn: NativeTurnRecord
  sessionId: string
  csrf: string
  polling?: boolean
  submittingRequestId?: string | null
  permissionError?: { requestId: string; message: string } | null
  onCheckStatus?: () => void
  onResolvePermission: (
    requestId: string,
    body: ResolveNativePermissionRequest,
  ) => void
}

export function NativeTurnStatus({
  turn,
  sessionId,
  csrf,
  polling = false,
  submittingRequestId = null,
  permissionError = null,
  onCheckStatus,
  onResolvePermission,
}: NativeTurnStatusProps) {
  const normalizedStatus = turn.status.toLowerCase()
  const pendingPermissions = (turn.pending_permissions ?? [])
    .map((item) => parsePendingPermission(item, sessionId))
    .filter((item): item is ParsedPendingPermission => item !== null)

  if (normalizedStatus === 'permission_denied') {
    const deniedEvents = extractPermissionDeniedEvents(turn.events)
    const unavailableWithoutInteractive = deniedEvents.some(
      (ev) => ev.reason === 'interactive_permission_unavailable',
    )
    const deniedByUser = deniedEvents.some((ev) => ev.deniedByUser)

    return (
      <section
        className="native-permission-denied-banner"
        role="alert"
        aria-label="Запрос разрешения инструмента отклонён"
      >
        <strong>Запрос разрешения инструмента отклонён</strong>
        <p>
          {unavailableWithoutInteractive
            ? 'Ход прерван: запрос разрешения инструмента был автоматически отклонён, так как интерактивное подтверждение было недоступно.'
            : deniedByUser
              ? 'Ход прерван: запрос разрешения инструмента был отклонён пользователем.'
              : 'Ход прерван: запрос разрешения инструмента был отклонён или недоступен без интерактивного подтверждения.'}
        </p>
        {deniedEvents.length > 0 ? (
          <ul>
            {deniedEvents.map((ev, index) => (
              <li key={ev.requestId ?? `denied:${index}`}>
                {ev.toolTitle ? (
                  <>
                    <strong>{ev.toolTitle}</strong>
                    {' · '}
                  </>
                ) : null}
                {ev.requestId ? (
                  <>
                    запрос <code>{ev.requestId}</code>
                  </>
                ) : (
                  'инструмент не получил разрешение'
                )}
                {ev.reason ? (
                  <>
                    {' · причина: '}
                    <code>{ev.reason}</code>
                  </>
                ) : null}
                {ev.optionId ? (
                  <>
                    {' · вариант: '}
                    <code>{ev.optionId}</code>
                  </>
                ) : null}
              </li>
            ))}
          </ul>
        ) : null}
        {turn.assistant_text ? (
          <p className="native-turn-reply">{turn.assistant_text}</p>
        ) : null}
      </section>
    )
  }

  return (
    <>
      <div className="probe-summary" role="status" aria-live="polite">
        <div className="meta">
          <strong>{labelTurnStatus(turn.status)}</strong>
          {isNativeTurnRecoverableOrActive(turn) && onCheckStatus ? (
            <button
              type="button"
              className="quiet"
              disabled={polling}
              onClick={onCheckStatus}
            >
              Проверить статус
            </button>
          ) : null}
        </div>
        {turn.assistant_text ? (
          <p className="native-turn-reply">{turn.assistant_text}</p>
        ) : null}
      </div>

      {pendingPermissions.length > 0 ? (
        <section
          className="native-permission-card"
          role="region"
          aria-label="Запрос разрешения инструмента"
        >
          <strong>Требуется подтверждение инструмента</strong>
          {pendingPermissions.map((perm) => {
            const isSubmitting = submittingRequestId === perm.requestId
            const disabled = !csrf || isSubmitting
            const itemError =
              permissionError && permissionError.requestId === perm.requestId
                ? permissionError.message
                : null

            return (
              <div key={perm.requestId} className="native-permission-item">
                <div className="native-permission-title">
                  <strong>{perm.title}</strong>
                </div>
                {perm.description ? (
                  <p className="native-permission-description">
                    {perm.description}
                  </p>
                ) : null}
                <div className="native-permission-meta muted">
                  <span>
                    Сессия: <code>{perm.sessionId}</code>
                  </span>
                  <span>
                    Запрос: <code>{perm.requestId}</code>
                  </span>
                </div>
                <div className="native-permission-actions">
                  {perm.options.length > 0 ? (
                    perm.options.map((opt) => (
                      <button
                        key={opt.optionId}
                        type="button"
                        className={
                          isRejectOptionKind(opt.kind)
                            ? 'quiet danger'
                            : isAllowOptionKind(opt.kind)
                              ? 'quiet primary'
                              : 'quiet'
                        }
                        disabled={disabled}
                        onClick={() =>
                          onResolvePermission(perm.requestId, {
                            option_id: opt.optionId,
                          })
                        }
                      >
                        {isSubmitting ? 'Отправляем…' : opt.label}
                      </button>
                    ))
                  ) : (
                    <>
                      <button
                        type="button"
                        className="quiet primary"
                        disabled={disabled}
                        onClick={() =>
                          onResolvePermission(perm.requestId, {
                            decision: 'allow',
                          })
                        }
                      >
                        {isSubmitting ? 'Отправляем…' : 'Разрешить'}
                      </button>
                      <button
                        type="button"
                        className="quiet danger"
                        disabled={disabled}
                        onClick={() =>
                          onResolvePermission(perm.requestId, {
                            decision: 'deny',
                          })
                        }
                      >
                        {isSubmitting ? 'Отправляем…' : 'Отклонить'}
                      </button>
                    </>
                  )}
                </div>
                {itemError ? (
                  <p className="error" role="alert">
                    {itemError}
                  </p>
                ) : null}
              </div>
            )
          })}
        </section>
      ) : null}
    </>
  )
}

function formatProvenanceHeading(provenance: Record<string, unknown>): string {
  const mode = provenance.mode
  if (mode === 'context_handoff' || mode === 'first_message_draft') {
    return 'Переданный контекст'
  }
  const sourceKind = provenance.source_kind
  const sourceLabel =
    typeof sourceKind === 'string' && isSourceKind(sourceKind)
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

export function NativeChatView({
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
  const [permissionError, setPermissionError] = useState<{
    profileId: string
    sessionId: string
    turnId: string
    requestId: string
    message: string
  } | null>(null)
  const [resumeCopied, setResumeCopied] = useState(false)
  const [resumeCopyError, setResumeCopyError] = useState<string | null>(null)
  const lastCompletedTurnRef = useRef<string | null>(null)

  const scopedActiveTurn =
    activeTurn &&
    activeTurn.profile_id === session.profileId &&
    activeTurn.session_id === session.sessionId
      ? activeTurn
      : null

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

  const turnsQuery = useQuery(
    nativeTurnsQueryOptions(session.profileId, session.sessionId),
  )

  const recoveredActiveTurn = selectRecoveredNativeTurn(
    turnsQuery.data,
    session.profileId,
    session.sessionId,
  )

  const effectiveActiveTurn = selectEffectiveNativeTurn(
    scopedActiveTurn,
    recoveredActiveTurn,
  )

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
      setPermissionError(null)
      setActiveTurn(turn)
      client.setQueryData<NativeTurnRecord[]>(
        ['native_turns', turn.profile_id, turn.session_id],
        (prev) => upsertNativeTurn(prev, turn),
      )
      void client.invalidateQueries({
        queryKey: ['native-messages', turn.profile_id, turn.session_id],
      })
      void client.invalidateQueries({ queryKey: ['unified-sessions'] })
    },
  })

  const resolvePermission = useMutation({
    mutationFn: (variables: {
      profileId: string
      sessionId: string
      turnId: string
      requestId: string
      body: ResolveNativePermissionRequest
    }) =>
      nativeChatsApi.resolveNativeTurnPermission(
        variables.profileId,
        variables.sessionId,
        variables.turnId,
        variables.requestId,
        variables.body,
        csrf,
      ),
    onMutate: async (variables) => {
      setPermissionError(null)
      await Promise.all([
        client.cancelQueries({
          queryKey: [
            'native-turn',
            variables.profileId,
            variables.sessionId,
            variables.turnId,
          ],
        }),
        client.cancelQueries({
          queryKey: ['native_turns', variables.profileId, variables.sessionId],
        }),
      ])
    },
    onSuccess: (updatedTurn, variables) => {
      setPermissionError(null)
      client.setQueryData(
        [
          'native-turn',
          variables.profileId,
          variables.sessionId,
          updatedTurn.turn_id,
        ],
        updatedTurn,
      )
      client.setQueryData<NativeTurnRecord[]>(
        ['native_turns', variables.profileId, variables.sessionId],
        (prev) => upsertNativeTurn(prev, updatedTurn),
      )
      if (
        updatedTurn.profile_id === session.profileId &&
        updatedTurn.session_id === session.sessionId
      ) {
        setActiveTurn(updatedTurn)
      }
      void client.invalidateQueries({
        queryKey: [
          'native-turn',
          variables.profileId,
          variables.sessionId,
          updatedTurn.turn_id,
        ],
      })
      void client.invalidateQueries({
        queryKey: ['native_turns', variables.profileId, variables.sessionId],
      })
    },
    onError: (error, variables) => {
      setPermissionError({
        profileId: variables.profileId,
        sessionId: variables.sessionId,
        turnId: variables.turnId,
        requestId: variables.requestId,
        message: renderMessageError(error),
      })
    },
  })

  const turnPoll = useQuery(
    nativeTurnPollQueryOptions(
      session.profileId,
      session.sessionId,
      effectiveActiveTurn,
    ),
  )

  const scopedPolledTurn =
    turnPoll.data &&
    effectiveActiveTurn &&
    turnPoll.data.profile_id === session.profileId &&
    turnPoll.data.session_id === session.sessionId &&
    turnPoll.data.turn_id === effectiveActiveTurn.turn_id
      ? turnPoll.data
      : null

  const displayedTurn = scopedPolledTurn ?? effectiveActiveTurn
  const activePermissionError =
    displayedTurn &&
    permissionError &&
    permissionError.profileId === session.profileId &&
    permissionError.sessionId === session.sessionId &&
    permissionError.turnId === displayedTurn.turn_id
      ? {
          requestId: permissionError.requestId,
          message: permissionError.message,
        }
      : null
  const submittingRequestId =
    resolvePermission.isPending &&
    displayedTurn &&
    resolvePermission.variables?.profileId === session.profileId &&
    resolvePermission.variables?.sessionId === session.sessionId &&
    resolvePermission.variables?.turnId === displayedTurn.turn_id
      ? resolvePermission.variables.requestId
      : null

  useEffect(() => {
    if (
      displayedTurn &&
      !isNativeTurnRecoverableOrActive(displayedTurn) &&
      lastCompletedTurnRef.current !==
        `${displayedTurn.profile_id}:${displayedTurn.session_id}:${displayedTurn.turn_id}:${displayedTurn.status}`
    ) {
      lastCompletedTurnRef.current = `${displayedTurn.profile_id}:${displayedTurn.session_id}:${displayedTurn.turn_id}:${displayedTurn.status}`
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

  const messageWarnings = (messagesQuery.data?.pages ?? []).flatMap(
    (page) => page.warnings ?? [],
  )
  const hasLimitedExportWarning = messageWarnings.some(
    (warning) => warning.code === 'limited_export',
  )
  const hasSchemaMismatchWarning = messageWarnings.some(
    (warning) => warning.code === 'schema_version_mismatch',
  )
  const warningDetails: string[] = []
  const seenWarningDetails = new Set<string>()
  for (const warning of messageWarnings) {
    const text =
      typeof warning.message === 'string' && warning.message.trim()
        ? warning.message.trim()
        : typeof warning.detail === 'string' && warning.detail.trim()
          ? warning.detail.trim()
          : null
    if (text && !seenWarningDetails.has(text)) {
      seenWarningDetails.add(text)
      warningDetails.push(text)
    }
  }

  const isAntigravityApp =
    session.sourceKind === 'antigravity' &&
    session.metadata?.client_variant === 'app'
  const resumeCommand =
    session.sourceKind === 'antigravity' &&
    typeof session.metadata?.resume_command === 'string' &&
    session.metadata.resume_command.trim()
      ? session.metadata.resume_command.trim()
      : null

  async function copyResumeCommand() {
    if (!resumeCommand) return
    setResumeCopyError(null)
    setResumeCopied(false)
    try {
      await navigator.clipboard.writeText(resumeCommand)
      setResumeCopied(true)
    } catch {
      setResumeCopyError(
        'Не удалось скопировать команду. Выделите её вручную и нажмите Ctrl+C.',
      )
    }
  }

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
    typeof provenance.source_kind === 'string' &&
    isSourceKind(provenance.source_kind)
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
            {isAntigravityApp
              ? 'Antigravity App (эксп.)'
              : SOURCE_KIND_LABELS[session.sourceKind]}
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
            disabled={messagesQuery.isFetching || turnsQuery.isFetching}
            onClick={() => {
              void messagesQuery.refetch()
              void turnsQuery.refetch()
            }}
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

      {resumeCommand ? (
        <section
          className="resume-command-banner"
          aria-label="Команда продолжения в Antigravity CLI"
        >
          <span className="muted">
            Продолжить эту сессию в терминале Antigravity CLI:
          </span>
          <div className="resume-command-row">
            <code>{resumeCommand}</code>
            <button
              type="button"
              className="quiet"
              onClick={() => void copyResumeCommand()}
            >
              {resumeCopied ? 'Скопировано' : 'Копировать'}
            </button>
          </div>
          {resumeCopyError ? (
            <p className="error" role="alert" style={{ margin: 0 }}>
              {resumeCopyError}
            </p>
          ) : null}
        </section>
      ) : null}

      {hasLimitedExportWarning ||
      hasSchemaMismatchWarning ||
      warningDetails.length > 0 ? (
        <section
          className="native-warning-banner"
          role="status"
          aria-label="Ограничения чтения истории"
        >
          <strong>
            {hasSchemaMismatchWarning
              ? 'Несовместимая версия схемы базы (schema_version_mismatch)'
              : hasLimitedExportWarning
                ? 'Ограниченный экспорт истории (limited_export)'
                : 'Предупреждение при загрузке истории'}
          </strong>
          {hasSchemaMismatchWarning ? (
            <p>
              Локальная база Antigravity App использует версию схемы, отличную
              от поддерживаемой. Полная переписка пропущена, но локальные
              метаданные и сохранённая история в Agents IDE остаются доступны.
            </p>
          ) : hasLimitedExportWarning ? (
            <p>
              Полный экспорт истории ограничен (например, бинарный формат
              Protobuf в Antigravity App или отсутствие replay у ACP-сервера).
              Локальные метаданные и сохранённая история в Agents IDE остаются
              доступны.
            </p>
          ) : null}
          {warningDetails.length > 0 ? (
            <ul>
              {warningDetails.map((detail, index) => (
                <li key={index}>{detail}</li>
              ))}
            </ul>
          ) : null}
        </section>
      ) : null}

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
        <NativeTurnStatus
          turn={displayedTurn}
          sessionId={session.sessionId}
          csrf={csrf}
          polling={turnPoll.isFetching}
          submittingRequestId={submittingRequestId}
          permissionError={activePermissionError}
          onCheckStatus={() => void turnPoll.refetch()}
          onResolvePermission={(requestId, body) =>
            resolvePermission.mutate({
              profileId: session.profileId,
              sessionId: session.sessionId,
              turnId: displayedTurn.turn_id,
              requestId,
              body,
            })
          }
        />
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
