import { useCallback, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Check, ClipboardPaste, Copy } from 'lucide-react'
import {
  ApiError,
  request,
  type Session,
  type SystemStatus,
} from '../api/client'
import {
  nativeChatsApi,
  type SourceFilter,
  type SourceKind,
  type UnifiedProjectItem,
} from '../api/native_chats'
import { chatsApi, projectsApi, type Project } from '../api/projects'
import { harnessApi } from '../api/settings'
import { ProjectsPanel } from '../features/projects/ProjectsPanel'
import {
  ChatsPanel,
  type NativeSelectedSession,
} from '../features/chats/ChatsPanel'
import { ChatView } from '../features/chats/ChatView'
import {
  SettingsView,
  type SettingsSection,
} from '../features/settings/SettingsView'
import { LibraryView } from '../features/bindings/LibraryView'
import { RunsView } from '../features/runs/RunsView'
import { AttentionInbox } from '../features/runs/AttentionInbox'
import { getSidebarActivity } from '../api/activity'
import type { AssistanceTarget } from '../api/assistance'
import { AssistanceProvider } from '../features/assistance/AssistanceProvider'
import { assistanceZone } from '../features/assistance/targets'
import {
  TransferWizardModal,
  type TransferTargetLink,
  type TransferWizardRequest,
} from '../features/transfers/TransferWizardModal'
import { TransferJournalModal } from '../features/transfers/TransferJournalModal'
import { basename } from './format'

const pairingCommand = 'agents-ide auth pair-code'

function normalizePathKey(value: string | null | undefined): string {
  if (!value) return ''
  return value.replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase()
}

function compositeSessionKey(
  sourceKind: SourceKind,
  profileId: string | null | undefined,
  sessionId: string,
): string {
  return `${sourceKind}:${profileId ?? 'local'}:${sessionId}`
}

export function App() {
  const client = useQueryClient()
  const [code, setCode] = useState('')
  const codeInput = useRef<HTMLInputElement>(null)
  const [commandCopied, setCommandCopied] = useState(false)
  const [clipboardError, setClipboardError] = useState<string | null>(null)

  async function copyCommand() {
    setClipboardError(null)
    setCommandCopied(false)
    try {
      await navigator.clipboard.writeText(pairingCommand)
      setCommandCopied(true)
    } catch {
      setClipboardError(
        'Не удалось скопировать команду. Выделите её и нажмите Ctrl+C.',
      )
    }
  }

  async function pasteCode() {
    setClipboardError(null)
    try {
      const text = (await navigator.clipboard.readText()).trim()
      if (!text) {
        setClipboardError(
          'В буфере обмена нет текста. Скопируйте код из терминала.',
        )
      } else if (text.length > 128) {
        setClipboardError(
          'Код слишком длинный. Скопируйте только код из терминала.',
        )
      } else {
        setCode(text)
      }
    } catch {
      setClipboardError(
        'Не удалось прочитать буфер обмена. Вставьте код с помощью Ctrl+V.',
      )
    }
    codeInput.current?.focus()
  }

  const session = useQuery({
    queryKey: ['session'],
    queryFn: () => request<Session>('/auth/session'),
    refetchInterval: 30_000,
  })
  const authExpired =
    session.error instanceof ApiError && session.error.status === 401
  const signedIn = !!session.data && !authExpired
  const system = useQuery({
    queryKey: ['system'],
    queryFn: () => request<SystemStatus>('/system/status'),
    enabled: signedIn,
    refetchInterval: 5_000,
  })
  const pair = useMutation({
    mutationFn: () =>
      request<Session>('/auth/pair', {
        method: 'POST',
        body: JSON.stringify({ code }),
      }),
    onSuccess: (data) => {
      setCode('')
      setCommandCopied(false)
      setClipboardError(null)
      client.setQueryData(['session'], data)
      void client.invalidateQueries({ queryKey: ['session'] })
    },
  })
  const logout = useMutation({
    mutationFn: () =>
      request<void>(
        '/auth/logout',
        { method: 'POST' },
        session.data?.csrf_token,
      ),
    onSuccess: () => {
      client.clear()
      void client.invalidateQueries({ queryKey: ['session'] })
    },
  })
  const connectionError =
    session.error &&
    !(session.error instanceof ApiError && session.error.status === 401)

  if (!signedIn) {
    return (
      <div className="shell">
        <aside className="sidebar">
          <a className="brand" href="/" aria-label="Agents IDE — главная">
            <span className="brand-mark">A</span> Agents IDE
          </a>
          <span className="section-label">РАБОЧАЯ ОБЛАСТЬ</span>
          <div className="nav-current">
            Обзор <span>01</span>
          </div>
          <div className="sidebar-empty">
            Здесь появятся ваши проекты и чаты.
          </div>
          <div className="sidebar-footer">
            <span className="dot" /> Локальная среда
          </div>
        </aside>
        <div className="workspace">
          <header>
            <span>
              Рабочая область <span className="slash">/</span> Обзор
            </span>
            <span className="version">Каркас · v0.1</span>
          </header>
          <main>
            <p className="eyebrow">AGENTS IDE</p>
            <h1>
              Место для работы
              <br />
              ваших агентов.
            </h1>
            <p className="intro">
              Проекты, диалоги и процессы выполнения — в одной локальной рабочей
              области.
            </p>
            <section className="card pairing" aria-labelledby="pair-title">
              <div className="card-heading">
                <span className="step-number">01</span>
                <h2 id="pair-title">Подключить этот браузер</h2>
              </div>
              <p>
                Получите одноразовый код в терминале на этом компьютере. Он
                действует 5 минут.
              </p>
              <div className="command pairing-command">
                <code>{pairingCommand}</code>
                <button
                  type="button"
                  className="quiet pairing-clipboard-button"
                  onClick={() => void copyCommand()}
                  aria-label={
                    commandCopied ? 'Команда скопирована' : 'Копировать команду'
                  }
                  title={
                    commandCopied ? 'Команда скопирована' : 'Копировать команду'
                  }
                >
                  {commandCopied ? (
                    <Check size={18} aria-hidden="true" />
                  ) : (
                    <Copy size={18} aria-hidden="true" />
                  )}
                </button>
              </div>
              <form
                onSubmit={(event) => {
                  event.preventDefault()
                  pair.mutate()
                }}
              >
                <label htmlFor="pair-code">Код подключения</label>
                <div className="input-row">
                  <div className="pairing-code-field">
                    <input
                      ref={codeInput}
                      id="pair-code"
                      type="password"
                      value={code}
                      onChange={(event) => {
                        setCode(event.target.value)
                        setClipboardError(null)
                      }}
                      autoComplete="off"
                      spellCheck={false}
                      required
                      maxLength={128}
                      placeholder="Вставьте код из терминала"
                    />
                    <button
                      type="button"
                      className="quiet pairing-clipboard-button"
                      onClick={() => void pasteCode()}
                      disabled={pair.isPending}
                      aria-label="Вставить код из буфера обмена"
                      title="Вставить код из буфера обмена"
                    >
                      <ClipboardPaste size={18} aria-hidden="true" />
                    </button>
                  </div>
                  <button disabled={pair.isPending || !code}>
                    {pair.isPending ? 'Подключение…' : 'Подключиться →'}
                  </button>
                </div>
              </form>
              {clipboardError ? (
                <p className="error" role="alert">
                  {clipboardError}
                </p>
              ) : null}
              {pair.error ? (
                <p className="error" role="alert">
                  {pair.error.message}
                </p>
              ) : null}
              {connectionError ? (
                <p className="error" role="alert">
                  API недоступен. Запустите локальные службы и повторите
                  попытку. Журнал ошибок:{' '}
                  <code>./scripts/agents-ide.ps1 logs</code>
                </p>
              ) : null}
            </section>
            <section className="next-section">
              <span className="section-label">СЛЕДУЮЩИЙ ЭТАП</span>
              <div className="next-row">
                <h2>От идеи к выполнению</h2>
                <span className="badge">В разработке</span>
              </div>
              <p>
                Добавление проектов, чатов и настроек исполнителей появится на
                следующем этапе.
              </p>
              <div className="future-items">
                <span>01 &nbsp; Проекты</span>
                <span>02 &nbsp; Диалоги</span>
                <span>03 &nbsp; Процессы</span>
              </div>
            </section>
          </main>
          <footer>
            Ваши проекты остаются на вашем компьютере.
            <span>Этапы 0 / 1</span>
          </footer>
        </div>
      </div>
    )
  }

  return (
    <SignedInShell
      system={system.data}
      systemLoading={system.isLoading}
      systemError={
        session.error
          ? describeSystemError(session.error)
          : system.error
            ? describeSystemError(system.error)
            : null
      }
      onLogout={() => logout.mutate()}
      logoutPending={logout.isPending}
    />
  )
}

interface SignedInShellProps {
  system: SystemStatus | undefined
  systemLoading: boolean
  systemError: string | null
  onLogout: () => void
  logoutPending: boolean
}

function SignedInShell({
  system,
  systemLoading,
  systemError,
  onLogout,
  logoutPending,
}: SignedInShellProps) {
  const queryClient = useQueryClient()
  const selectionNonceRef = useRef(0)

  const activity = useQuery({
    queryKey: ['sidebar_activity'],
    queryFn: getSidebarActivity,
    refetchInterval: 3000,
  })
  const harnesses = useQuery({
    queryKey: ['harness_profiles', { includeArchived: false }],
    queryFn: () => harnessApi.list({ includeArchived: false }),
  })

  const [sourceFilter, setSourceFilter] = useState<SourceFilter>('ide')
  const [selectedProfileId, setSelectedProfileId] = useState<string | null>(
    null,
  )
  const [selectedProject, setSelectedProject] = useState<Project | null>(null)
  const [selectedUnifiedProject, setSelectedUnifiedProject] =
    useState<UnifiedProjectItem | null>(null)
  const [selectedChatId, setSelectedChatId] = useState<string | null>(null)
  const [selectedNativeSession, setSelectedNativeSession] =
    useState<NativeSelectedSession | null>(null)
  const [view, setView] = useState<MainView>('chats')
  const [editorTemplateId, setEditorTemplateId] = useState<string | null>(null)
  const [settingsSection, setSettingsSection] =
    useState<SettingsSection>('harnesses')
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [transferRequest, setTransferRequest] =
    useState<TransferWizardRequest | null>(null)
  const [transferJournalOpen, setTransferJournalOpen] = useState(false)

  const activeIdeProjectId =
    sourceFilter === 'ide'
      ? (selectedProject?.id ?? '')
      : !selectedNativeSession && selectedProject?.id
        ? selectedProject.id
        : ''

  const chats = useQuery({
    queryKey: [
      'chats',
      { projectId: activeIdeProjectId, includeArchived: false },
    ],
    queryFn: () => chatsApi.list({ projectId: activeIdeProjectId }),
    enabled: Boolean(activeIdeProjectId),
  })
  const projects = useQuery({
    queryKey: ['projects', { includeArchived: false }],
    queryFn: () => projectsApi.list({ includeArchived: false }),
    enabled: view === 'library',
  })

  const selectedChat =
    sourceFilter === 'ide'
      ? (chats.data?.find((chat) => chat.id === selectedChatId) ??
        chats.data?.[0] ??
        null)
      : !selectedNativeSession && selectedChatId
        ? (chats.data?.find((chat) => chat.id === selectedChatId) ?? null)
        : null

  const activeCompositeKey = selectedNativeSession
    ? compositeSessionKey(
        selectedNativeSession.sourceKind,
        selectedNativeSession.profileId,
        selectedNativeSession.sessionId,
      )
    : selectedChat
      ? compositeSessionKey('ide', null, selectedChat.id)
      : ''

  const invalidateTransferQueries = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['projects'] })
    void queryClient.invalidateQueries({ queryKey: ['unified-projects'] })
    void queryClient.invalidateQueries({ queryKey: ['chats'] })
    void queryClient.invalidateQueries({ queryKey: ['unified-sessions'] })
    void queryClient.invalidateQueries({ queryKey: ['native-messages'] })
    void queryClient.invalidateQueries({ queryKey: ['messages'] })
    void queryClient.invalidateQueries({ queryKey: ['transfers'] })
  }, [queryClient])

  const handleSourceFilterChange = useCallback(
    (nextFilter: SourceFilter) => {
      if (nextFilter === sourceFilter) return
      selectionNonceRef.current += 1
      setSourceFilter(nextFilter)
      setSelectedProfileId(null)
      setSelectedUnifiedProject(null)
      setSelectedNativeSession(null)
      if (nextFilter !== 'ide') {
        setSelectedProject(null)
        setSelectedChatId(null)
        if (view === 'runs') setView('chats')
      }
    },
    [sourceFilter, view],
  )

  const handleSelectUnifiedIdeChat = useCallback(
    (localProjectId: string, chatId: string) => {
      const nonce = ++selectionNonceRef.current
      setSelectedNativeSession(null)
      setSelectedChatId(chatId)
      if (selectedProject?.id === localProjectId) return
      void projectsApi
        .get(localProjectId)
        .then((proj) => {
          if (selectionNonceRef.current !== nonce) return
          setSelectedProject(proj)
        })
        .catch(() => {
          // Ignore stale/missing project fetch
        })
    },
    [selectedProject?.id],
  )

  const handleOpenTransferTarget = useCallback(
    async (target: TransferTargetLink) => {
      const nonce = ++selectionNonceRef.current
      setTransferRequest(null)
      setTransferJournalOpen(false)
      invalidateTransferQueries()
      setView('chats')

      if (target.kind === 'ide') {
        setSourceFilter('ide')
        setSelectedProfileId(null)
        setSelectedUnifiedProject(null)
        setSelectedNativeSession(null)
        try {
          if (target.sessionId) {
            const chat = await chatsApi.get(target.sessionId)
            const proj = await projectsApi.get(chat.project_id)
            if (selectionNonceRef.current !== nonce) return
            setSelectedProject(proj)
            setSelectedChatId(chat.id)
            return
          }
          const allProjects = await projectsApi.list({ includeArchived: false })
          if (selectionNonceRef.current !== nonce) return
          const targetNorm = normalizePathKey(target.cwd)
          const matched =
            allProjects.find(
              (p) =>
                normalizePathKey(p.workspace.normalized_path) === targetNorm,
            ) ?? allProjects[0]
          if (matched) {
            setSelectedProject(matched)
            setSelectedChatId(null)
          }
        } catch {
          // Leave IDE source active so user sees refreshed list
        }
        return
      }

      setSourceFilter(target.kind)
      setSelectedProfileId(target.profileId ?? null)
      setSelectedProject(null)
      setSelectedChatId(null)

      const profileMatch = (harnesses.data ?? []).find(
        (h) => h.id === target.profileId,
      )

      if (target.sessionId && target.profileId) {
        setSelectedNativeSession({
          sourceKind: target.kind,
          profileId: target.profileId,
          profileName: profileMatch?.name ?? null,
          sessionId: target.sessionId,
          title: target.sessionId,
          cwd: target.cwd,
          externalProjectId: null,
          sessionKind: 'main',
          archived: false,
          provenance: null,
          metadata: null,
        })
      } else {
        setSelectedNativeSession(null)
      }

      try {
        const projectList = await nativeChatsApi.listUnifiedProjects({
          sourceFilter: target.kind,
          profileId: target.profileId ?? null,
        })
        if (selectionNonceRef.current !== nonce) return
        const targetNorm = normalizePathKey(target.cwd)
        const matchedProject =
          (projectList.items ?? []).find(
            (item) => normalizePathKey(item.canonical_path) === targetNorm,
          ) ??
          (projectList.items ?? [])[0] ??
          (target.cwd
            ? ({
                id: `target:${target.kind}:${targetNorm}`,
                name: basename(target.cwd) || target.cwd,
                canonical_path: target.cwd,
                sources: target.profileId
                  ? [
                      {
                        source_kind: target.kind,
                        profile_id: target.profileId,
                        profile_name: profileMatch?.name ?? null,
                        store_id: target.profileId,
                        binding_status: 'active',
                      },
                    ]
                  : [],
                workspace: {
                  entered_path: target.cwd,
                  canonical_path: target.cwd,
                  exists: true,
                },
              } satisfies UnifiedProjectItem)
            : null)
        if (matchedProject) {
          setSelectedUnifiedProject(matchedProject)
        }
        if (target.sessionId && target.profileId) {
          const sessionsPage = await nativeChatsApi.listProfileSessions(
            target.profileId,
            { cwd: target.cwd ?? matchedProject?.canonical_path ?? null },
          )
          if (selectionNonceRef.current !== nonce) return
          const matchedSession = (sessionsPage.items ?? []).find(
            (item) => item.external_session_id === target.sessionId,
          )
          if (matchedSession) {
            setSelectedNativeSession({
              sourceKind: target.kind,
              profileId: target.profileId,
              profileName:
                matchedSession.profile_name ?? profileMatch?.name ?? null,
              sessionId: matchedSession.external_session_id,
              title: matchedSession.title,
              cwd: matchedSession.cwd ?? target.cwd,
              externalProjectId: matchedSession.external_project_id ?? null,
              sessionKind: matchedSession.session_kind ?? 'main',
              archived: Boolean(matchedSession.archived),
              provenance: matchedSession.provenance ?? null,
              metadata: matchedSession.metadata ?? null,
            })
          }
        }
      } catch {
        // Keep immediate native session selection active
      }
    },
    [harnesses.data, invalidateTransferQueries],
  )

  const assistanceTarget: AssistanceTarget =
    view === 'attention'
      ? { zone: 'application' }
      : view === 'settings'
        ? { zone: 'settings' }
        : view === 'library'
          ? { zone: 'templates' }
          : selectedProject
            ? view === 'runs'
              ? { zone: 'runs', project_id: selectedProject.id }
              : selectedChat
                ? {
                    zone: 'chat',
                    project_id: selectedProject.id,
                    chat_id: selectedChat.id,
                  }
                : { zone: 'project', project_id: selectedProject.id }
            : { zone: 'application' }

  const hasSelectedProject =
    sourceFilter === 'ide'
      ? Boolean(selectedProject)
      : Boolean(selectedUnifiedProject || selectedNativeSession)

  const activeProjectTitle =
    sourceFilter === 'ide'
      ? selectedProject?.name
      : (selectedUnifiedProject?.name ?? selectedProject?.name)

  const activeSessionTitle = selectedNativeSession
    ? selectedNativeSession.title
    : selectedChat?.title

  return (
    <AssistanceProvider
      currentTarget={assistanceTarget}
      onOpenSource={async (projectId, chatId) => {
        const project = await projectsApi.get(projectId)
        selectionNonceRef.current += 1
        setSourceFilter('ide')
        setSelectedProfileId(null)
        setSelectedUnifiedProject(null)
        setSelectedNativeSession(null)
        setSelectedProject(project)
        setSelectedChatId(chatId)
        setView(chatId ? 'chats' : 'runs')
      }}
      onOpenConnections={() => {
        setSettingsSection('connections')
        setView('settings')
      }}
    >
      <div className="shell workspace-shell">
        <aside className="sidebar">
          <a className="brand" href="/" aria-label="Agents IDE — главная">
            <span className="brand-mark">A</span> Agents IDE
          </a>
          <span className="section-label">РАБОЧАЯ ОБЛАСТЬ</span>
          <ProjectsPanel
            activity={activity.data?.projects}
            sourceFilter={sourceFilter}
            onSourceFilterChange={handleSourceFilterChange}
            selectedProfileId={selectedProfileId}
            onSelectedProfileIdChange={(profileId) => {
              selectionNonceRef.current += 1
              setSelectedProfileId(profileId)
              setSelectedUnifiedProject(null)
              setSelectedNativeSession(null)
            }}
            harnesses={harnesses.data ?? []}
            selectedId={selectedProject?.id ?? null}
            selectedUnifiedId={selectedUnifiedProject?.id ?? null}
            onRenamed={(project) => {
              setSelectedProject((selected) =>
                selected?.id === project.id ? project : selected,
              )
            }}
            onRemoved={(projectId) => {
              if (selectedProject?.id !== projectId) return
              setSelectedProject(null)
              setSelectedChatId(null)
              if (view === 'runs') setView('chats')
            }}
            onSelect={(project) => {
              selectionNonceRef.current += 1
              setSelectedUnifiedProject(null)
              setSelectedNativeSession(null)
              setSelectedProject(project)
              if (project.id !== selectedProject?.id) setSelectedChatId(null)
              if (view !== 'library') setView('chats')
            }}
            onSelectUnified={(unified) => {
              selectionNonceRef.current += 1
              setSelectedUnifiedProject(unified)
              if (unified.id !== selectedUnifiedProject?.id) {
                setSelectedNativeSession(null)
                setSelectedChatId(null)
                setSelectedProject(null)
              }
              if (view !== 'library') setView('chats')
            }}
            onOpenTransfer={(req) => setTransferRequest(req)}
            onOpenTransferJournal={() => setTransferJournalOpen(true)}
          />
          <nav className="sidebar-nav" aria-label="Разделы">
            <button
              type="button"
              className={`quiet nav-button${view === 'attention' ? ' selected' : ''}`}
              aria-pressed={view === 'attention'}
              onClick={() => setView('attention')}
            >
              Нужен ответ
            </button>
            <button
              type="button"
              className={`quiet nav-button${view === 'chats' ? ' selected' : ''}`}
              aria-pressed={view === 'chats'}
              onClick={() => setView('chats')}
              disabled={!hasSelectedProject}
            >
              Диалоги
            </button>
            <button
              type="button"
              className={`quiet nav-button${view === 'library' ? ' selected' : ''}`}
              aria-pressed={view === 'library'}
              {...assistanceZone({ zone: 'templates' }, 'Шаблоны')}
              onClick={() => {
                setEditorTemplateId(null)
                setView('library')
              }}
            >
              Шаблоны
            </button>
            <button
              type="button"
              className={`quiet nav-button${view === 'runs' ? ' selected' : ''}`}
              aria-pressed={view === 'runs'}
              onClick={() => setView('runs')}
              disabled={!selectedProject}
            >
              Запуски
            </button>
            <button
              type="button"
              className={`quiet nav-button${view === 'settings' ? ' selected' : ''}`}
              aria-pressed={view === 'settings'}
              {...assistanceZone({ zone: 'settings' }, 'Настройки')}
              onClick={() => setView('settings')}
            >
              Настройки
            </button>
          </nav>
          <div className="sidebar-footer">
            <span className="dot" /> Локальная среда
          </div>
        </aside>
        <aside className="subpanel" hidden={view !== 'chats'}>
          <ChatsPanel
            activity={activity.data?.chats}
            key={`${sourceFilter}:${selectedProfileId ?? 'all'}:${sourceFilter === 'ide' ? (selectedProject?.id ?? '') : (selectedUnifiedProject?.id ?? '')}`}
            sourceFilter={sourceFilter}
            selectedProfileId={selectedProfileId}
            harnesses={harnesses.data ?? []}
            projectId={selectedProject?.id ?? ''}
            projectCwd={selectedProject?.workspace.normalized_path ?? null}
            unifiedProject={selectedUnifiedProject}
            selectedId={selectedChat?.id ?? null}
            selectedCompositeKey={activeCompositeKey || null}
            onSelect={(chat) => {
              setSelectedNativeSession(null)
              setSelectedChatId(chat.id)
            }}
            onSelectNative={(nativeSession) => {
              selectionNonceRef.current += 1
              setSelectedChatId(null)
              setSelectedNativeSession(nativeSession)
            }}
            onSelectUnifiedIdeChat={handleSelectUnifiedIdeChat}
            onChatRemoved={(id) =>
              setSelectedChatId((selected) =>
                selected === id ? null : selected,
              )
            }
            onOpenTransfer={(req) => setTransferRequest(req)}
          />
        </aside>
        <div className="workspace">
          <header>
            <span>
              {view === 'attention'
                ? 'Нужен ответ'
                : view === 'settings'
                  ? 'Настройки'
                  : view === 'library'
                    ? 'Шаблоны'
                    : view === 'runs'
                      ? selectedProject
                        ? `Запуски · ${selectedProject.name}`
                        : 'Запуски'
                      : activeProjectTitle
                        ? activeProjectTitle
                        : 'Обзор'}
              {view === 'chats' && activeSessionTitle ? (
                <>
                  <span className="slash">/</span>
                  {activeSessionTitle}
                </>
              ) : null}
            </span>
            <span className="version">
              {system?.version ? `v${system.version}` : 'Этап 9 · MVP'}
            </span>
          </header>
          <main
            className="workspace-main"
            {...assistanceZone(
              assistanceTarget,
              activeSessionTitle ?? activeProjectTitle ?? 'Рабочая область',
            )}
          >
            {systemError ? (
              <p role="status" className="error">
                Связь со службами: {systemError}. Сохранённый экран остаётся
                доступен.{' '}
                <button
                  type="button"
                  className="quiet"
                  onClick={() => {
                    setSettingsSection('logs')
                    setView('settings')
                  }}
                >
                  Журнал приложения
                </button>
              </p>
            ) : system && system.worker.status !== 'running' ? (
              <p role="status" className="hint">
                Исполнитель недоступен. Задания ожидают запуска службы.{' '}
                <button
                  type="button"
                  className="quiet"
                  onClick={() => {
                    setSettingsSection('logs')
                    setView('settings')
                  }}
                >
                  Журнал приложения
                </button>
              </p>
            ) : null}
            {view === 'attention' ? (
              <AttentionInbox />
            ) : view === 'settings' ? (
              <SettingsView
                section={settingsSection}
                onSectionChange={setSettingsSection}
              />
            ) : view === 'library' ? (
              <LibraryView
                projects={(projects.data ?? []) as Project[]}
                selectedProjectId={selectedProject?.id ?? null}
                initialEditorTemplateId={editorTemplateId}
                onSelectProject={(project) => {
                  if (project.id !== selectedProject?.id)
                    setSelectedChatId(null)
                  setSelectedProject(project)
                }}
                onOpenChats={() => setView('chats')}
              />
            ) : view === 'runs' ? (
              <RunsView
                key={selectedProject?.id ?? 'runs'}
                project={selectedProject}
                chats={chats.data ?? []}
                selectedChatId={selectedChatId}
                onSelectChat={setSelectedChatId}
              />
            ) : hasSelectedProject ? (
              <ChatView
                key={activeCompositeKey || 'empty'}
                projectId={
                  selectedProject?.id ??
                  selectedUnifiedProject?.local_project_id ??
                  null
                }
                projectCwd={
                  selectedProject?.workspace.normalized_path ??
                  selectedUnifiedProject?.canonical_path ??
                  null
                }
                chat={selectedNativeSession ? null : selectedChat}
                nativeSession={selectedNativeSession}
                draftText={drafts[activeCompositeKey] ?? ''}
                onOpenTemplates={(templateId) => {
                  setEditorTemplateId(templateId ?? null)
                  setView('library')
                }}
                onDraftChange={(text) => {
                  if (activeCompositeKey)
                    setDrafts((previous) => ({
                      ...previous,
                      [activeCompositeKey]: text,
                    }))
                }}
                onArchived={(id) =>
                  setSelectedChatId((selected) =>
                    selected === id ? null : selected,
                  )
                }
                onOpenTransfer={(req) => setTransferRequest(req)}
              />
            ) : (
              <WelcomePane
                system={system}
                loading={systemLoading}
                error={systemError}
              />
            )}
          </main>
          <footer>
            <span>Откройте диалог проекта и нажмите «Запустить шаблон».</span>
            <button
              type="button"
              className="quiet"
              onClick={onLogout}
              disabled={logoutPending}
            >
              Выйти
            </button>
          </footer>
        </div>
      </div>

      {transferRequest ? (
        <TransferWizardModal
          open
          {...transferRequest}
          harnesses={harnesses.data ?? []}
          onClose={() => setTransferRequest(null)}
          onOpenTarget={(target) => void handleOpenTransferTarget(target)}
          onCompleted={() => invalidateTransferQueries()}
        />
      ) : null}

      <TransferJournalModal
        open={transferJournalOpen}
        onClose={() => setTransferJournalOpen(false)}
        onSelectJob={(jobId) => {
          setTransferJournalOpen(false)
          setTransferRequest({
            initialOperation: 'copy_chat',
            sourceKind: 'ide',
            existingJobId: jobId,
          })
        }}
        onOpenTarget={(target) => void handleOpenTransferTarget(target)}
      />
    </AssistanceProvider>
  )
}

type MainView = 'chats' | 'library' | 'runs' | 'settings' | 'attention'

interface WelcomePaneProps {
  system: SystemStatus | undefined
  loading: boolean
  error: string | null
}

function WelcomePane({ system, loading, error }: WelcomePaneProps) {
  return (
    <section className="main-pane">
      <header className="main-header">
        <div>
          <span className="eyebrow">ОБЗОР</span>
          <h2>Добро пожаловать в Agents IDE</h2>
          <span className="muted">
            Выберите проект слева, чтобы открыть диалоги и настройки запуска.
          </span>
        </div>
      </header>
      <section className="card" aria-labelledby="system-title">
        <div className="card-heading">
          <span className="step-number">01</span>
          <h2 id="system-title">Состояние служб</h2>
        </div>
        {system && !error ? (
          <>
            <div className="status-grid">
              <Status
                label="API"
                ready={system.api === 'ready'}
                text="Подключён"
              />
              <Status
                label="Хранилище"
                ready={system.database === 'ready'}
                text={system.database === 'ready' ? 'Готово' : 'Недоступно'}
              />
              <Status
                label="Исполнитель"
                ready={system.worker.status === 'running'}
                text={
                  system.worker.status === 'running' ? 'Работает' : 'Не запущен'
                }
              />
            </div>
            <p>
              Исполнитель работает отдельно от браузера. Его состояние
              сохраняется в локальной базе данных.
            </p>
          </>
        ) : loading ? (
          <p role="status">Проверяем службы…</p>
        ) : (
          <p className="error" role="alert">
            {error ?? 'Не удалось получить состояние служб.'}
          </p>
        )}
      </section>
      <section className="next-section">
        <span className="section-label">ЧТО ДАЛЬШЕ</span>
        <div className="next-row">
          <h2>Настройки и запуск</h2>
          <span className="badge">Этап 9</span>
        </div>
        <p>
          В настройках доступны профили, подключения и группы моделей. В
          шаблонах можно скопировать пресет и создать привязку проекта.
        </p>
        <div className="future-items">
          <span>01 &nbsp; Настройки</span>
          <span>02 &nbsp; Группы</span>
          <span>03 &nbsp; Запуск</span>
        </div>
      </section>
    </section>
  )
}

function Status({
  label,
  ready,
  text,
}: {
  label: string
  ready: boolean
  text: string
}) {
  return (
    <div className="service">
      <span>{label}</span>
      <strong>
        <span className={`dot ${ready ? '' : 'offline'}`} />
        {text}
      </strong>
    </div>
  )
}

function describeSystemError(error: unknown): string {
  if (error instanceof ApiError) return error.body.message
  if (error instanceof Error) return error.message
  return 'Не удалось получить состояние служб.'
}
