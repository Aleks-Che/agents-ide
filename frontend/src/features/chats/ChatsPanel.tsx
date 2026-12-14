import { useCallback, useMemo, useState } from 'react'
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import { ApiError } from '../../api/client'
import type { SidebarActivity } from '../../api/activity'
import {
  nativeChatsApi,
  type HarnessKind,
  type NativeSessionItem,
  type NativeSessionPage,
  type SessionKind,
  type SourceFilter,
  type SourceKind,
  type UnifiedProjectItem,
} from '../../api/native_chats'
import {
  chatsApi,
  describeError,
  projectsApi,
  type Chat,
} from '../../api/projects'
import type { HarnessProfile } from '../../api/settings'
import {
  SOURCE_KIND_LABELS,
  formatTransferTimestamp,
} from '../../api/transfers'
import { ActivityIndicators } from '../../app/ActivityIndicators'
import { ContextMenu } from '../../app/ContextMenu'
import {
  contextMenuHandlers,
  type ContextMenuTarget,
} from '../../app/context_menu'
import { formatDateTime } from '../../app/format'
import { Modal } from '../../app/Modal'
import { useCsrfToken } from '../../app/session'
import { assistanceZone } from '../assistance/targets'
import { EditorError } from '../settings/EditorError'
import type {
  TransferOperationType,
  TransferWizardRequest,
} from '../transfers/TransferWizardModal'

export interface NativeSelectedSession {
  sourceKind: HarnessKind
  profileId: string
  profileName: string | null
  sessionId: string
  title: string
  cwd: string | null
  externalProjectId: string | null
  sessionKind: SessionKind
  archived: boolean
  provenance?: Record<string, unknown> | null
  metadata?: Record<string, unknown> | null
}

function compositeSessionKey(
  sourceKind: SourceKind,
  profileId: string | null | undefined,
  sessionId: string,
): string {
  return `${sourceKind}:${profileId ?? 'local'}:${sessionId}`
}

interface MultiSelectEntry {
  key: string
  sourceKind: SourceKind
  profileId: string | null
  projectId: string | null
  cwd: string | null
  sessionId: string
  title: string
}

interface IdeChatMenuTarget extends ContextMenuTarget {
  chat: Chat
}

interface NativeChatMenuTarget extends ContextMenuTarget {
  item: NativeSessionItem
}

export interface ChatsPanelProps {
  activity: SidebarActivity['chats']
  sourceFilter: SourceFilter
  selectedProfileId: string | null
  harnesses: HarnessProfile[]
  projectId: string
  projectCwd: string | null
  unifiedProject: UnifiedProjectItem | null
  selectedId: string | null
  selectedCompositeKey: string | null
  onSelect: (chat: Chat) => void
  onSelectNative: (session: NativeSelectedSession) => void
  onSelectUnifiedIdeChat: (localProjectId: string, chatId: string) => void
  onChatRemoved?: (chatId: string) => void
  onOpenTransfer: (request: TransferWizardRequest) => void
}

function formatSessionTime(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—'
  return formatTransferTimestamp(value)
}

function isAntigravityAppProfile(profile: HarnessProfile): boolean {
  return (
    profile.harness_kind === 'antigravity' &&
    String(profile.settings?.client_variant ?? 'cli').toLowerCase() === 'app'
  )
}

function sessionSourceBadge(item: NativeSessionItem): string {
  if (item.source_kind === 'ide') return SOURCE_KIND_LABELS.ide
  const isAntigravityApp =
    item.source_kind === 'antigravity' &&
    item.metadata?.client_variant === 'app'
  const base = isAntigravityApp
    ? 'Antigravity App (эксп.)'
    : SOURCE_KIND_LABELS[item.source_kind]
  return item.profile_name ? `${base} · ${item.profile_name}` : base
}

function collectWarnings(pages: NativeSessionPage[] | undefined): string[] {
  if (!pages) return []
  const seen = new Set<string>()
  const result: string[] = []
  for (const page of pages) {
    for (const warning of page.warnings ?? []) {
      const msg =
        typeof warning.message === 'string' && warning.message.trim()
          ? warning.message.trim()
          : typeof warning.detail === 'string' && warning.detail.trim()
            ? warning.detail.trim()
            : 'Часть диалогов временно недоступна.'
      const profile =
        typeof warning.profile_name === 'string' && warning.profile_name.trim()
          ? `${warning.profile_name.trim()}: `
          : ''
      const full = `${profile}${msg}`
      if (!seen.has(full)) {
        seen.add(full)
        result.push(full)
      }
    }
  }
  return result
}

function flattenSessions(
  pages: NativeSessionPage[] | undefined,
): NativeSessionItem[] {
  if (!pages) return []
  const seen = new Set<string>()
  const result: NativeSessionItem[] = []
  for (const page of pages) {
    for (const item of page.items ?? []) {
      const key = compositeSessionKey(
        item.source_kind,
        item.profile_id,
        item.external_session_id,
      )
      if (seen.has(key)) continue
      seen.add(key)
      result.push(item)
    }
  }
  return result
}

export function ChatsPanel({
  activity,
  sourceFilter,
  selectedProfileId,
  harnesses,
  projectId,
  projectCwd,
  unifiedProject,
  selectedId,
  selectedCompositeKey,
  onSelect,
  onSelectNative,
  onSelectUnifiedIdeChat,
  onChatRemoved,
  onOpenTransfer,
}: ChatsPanelProps) {
  const client = useQueryClient()
  const csrf = useCsrfToken()
  const [createOpen, setCreateOpen] = useState(false)
  const [editingChat, setEditingChat] = useState<Chat | null>(null)
  const [ideMenu, setIdeMenu] = useState<IdeChatMenuTarget | null>(null)
  const [nativeMenu, setNativeMenu] = useState<NativeChatMenuTarget | null>(
    null,
  )
  const [showBranches, setShowBranches] = useState(false)
  const [showArchived, setShowArchived] = useState(false)
  const [showService, setShowService] = useState(false)
  const [selectMode, setSelectMode] = useState(false)
  const [selectedMap, setSelectedMap] = useState<
    Record<string, MultiSelectEntry>
  >({})

  const closeIdeMenu = useCallback(() => setIdeMenu(null), [])
  const closeNativeMenu = useCallback(() => setNativeMenu(null), [])

  const isIdeMode = sourceFilter === 'ide'
  const hasProject = isIdeMode ? Boolean(projectId) : Boolean(unifiedProject)

  const ideChats = useQuery({
    queryKey: ['chats', { projectId, includeArchived: false }],
    queryFn: () => chatsApi.list({ projectId, includeArchived: false }),
    enabled: isIdeMode && Boolean(projectId),
  })

  const ideArchivedChats = useQuery({
    queryKey: ['chats', { projectId, includeArchived: true }],
    queryFn: () => chatsApi.list({ projectId, includeArchived: true }),
    enabled: isIdeMode && Boolean(projectId) && showArchived,
    select: (list) => list.filter((item) => item.archived),
  })

  const resolvedSingleSource = useMemo(() => {
    if (isIdeMode || sourceFilter === 'all' || !unifiedProject) return null
    const matching = (unifiedProject.sources ?? []).filter(
      (src) => src.source_kind === sourceFilter && src.profile_id,
    )
    if (selectedProfileId) {
      const exact = matching.find((src) => src.profile_id === selectedProfileId)
      return {
        profileId: selectedProfileId,
        externalProjectId: exact?.external_project_id ?? null,
      }
    }
    if (matching.length === 1 && matching[0].profile_id) {
      return {
        profileId: matching[0].profile_id,
        externalProjectId: matching[0].external_project_id ?? null,
      }
    }
    return null
  }, [isIdeMode, selectedProfileId, sourceFilter, unifiedProject])

  const fetchNativePage = useCallback(
    (
      opts: { archived: boolean; sessionKind: SessionKind | null },
      cursor: string | null,
      signal: AbortSignal,
    ): Promise<NativeSessionPage> => {
      if (!unifiedProject) {
        return Promise.resolve({ items: [], has_more: false, warnings: [] })
      }
      if (resolvedSingleSource) {
        return nativeChatsApi.listProfileSessions(
          resolvedSingleSource.profileId,
          {
            projectId: resolvedSingleSource.externalProjectId,
            cwd: unifiedProject.canonical_path,
            archived: opts.archived,
            sessionKind: opts.sessionKind,
            cursor,
            limit: 50,
          },
          signal,
        )
      }
      return nativeChatsApi.listUnifiedSessions(
        {
          sourceFilter,
          profileId: selectedProfileId,
          localProjectId: unifiedProject.local_project_id ?? null,
          cwd: unifiedProject.canonical_path,
          archived: opts.archived,
          sessionKind: opts.sessionKind,
          cursor,
          limit: 50,
        },
        signal,
      )
    },
    [resolvedSingleSource, selectedProfileId, sourceFilter, unifiedProject],
  )

  const nativeMain = useInfiniteQuery({
    queryKey: [
      'unified-sessions',
      'main',
      sourceFilter,
      resolvedSingleSource?.profileId ?? selectedProfileId ?? null,
      unifiedProject?.id ?? '',
      unifiedProject?.canonical_path ?? '',
    ],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      fetchNativePage(
        { archived: false, sessionKind: 'main' },
        pageParam,
        signal,
      ),
    getNextPageParam: (page) =>
      page.has_more && page.next_cursor ? page.next_cursor : undefined,
    enabled: !isIdeMode && Boolean(unifiedProject),
  })

  const nativeBranches = useInfiniteQuery({
    queryKey: [
      'unified-sessions',
      'branch',
      sourceFilter,
      resolvedSingleSource?.profileId ?? selectedProfileId ?? null,
      unifiedProject?.id ?? '',
      unifiedProject?.canonical_path ?? '',
    ],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      fetchNativePage(
        { archived: false, sessionKind: 'branch' },
        pageParam,
        signal,
      ),
    getNextPageParam: (page) =>
      page.has_more && page.next_cursor ? page.next_cursor : undefined,
    enabled: !isIdeMode && Boolean(unifiedProject) && showBranches,
  })

  const nativeArchived = useInfiniteQuery({
    queryKey: [
      'unified-sessions',
      'archived',
      sourceFilter,
      resolvedSingleSource?.profileId ?? selectedProfileId ?? null,
      unifiedProject?.id ?? '',
      unifiedProject?.canonical_path ?? '',
    ],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      fetchNativePage({ archived: true, sessionKind: null }, pageParam, signal),
    getNextPageParam: (page) =>
      page.has_more && page.next_cursor ? page.next_cursor : undefined,
    enabled: !isIdeMode && Boolean(unifiedProject) && showArchived,
  })

  const nativeService = useInfiniteQuery({
    queryKey: [
      'unified-sessions',
      'service',
      sourceFilter,
      resolvedSingleSource?.profileId ?? selectedProfileId ?? null,
      unifiedProject?.id ?? '',
      unifiedProject?.canonical_path ?? '',
    ],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      fetchNativePage(
        { archived: false, sessionKind: 'service' },
        pageParam,
        signal,
      ),
    getNextPageParam: (page) =>
      page.has_more && page.next_cursor ? page.next_cursor : undefined,
    enabled: !isIdeMode && Boolean(unifiedProject) && showService,
  })

  const archiveIdeChat = useMutation({
    mutationFn: (chat: Chat) =>
      chatsApi.archive(
        chat.id,
        { archive: true, expected_version: chat.version },
        csrf,
      ),
    onSuccess: (archived) => {
      client.setQueryData<Chat[]>(
        ['chats', { projectId, includeArchived: false }],
        (previous = []) => previous.filter((item) => item.id !== archived.id),
      )
      void client.invalidateQueries({ queryKey: ['chats'] })
      void client.invalidateQueries({ queryKey: ['unified-sessions'] })
      onChatRemoved?.(archived.id)
    },
  })

  function toggleMultiSelect(entry: MultiSelectEntry) {
    setSelectedMap((previous) => {
      if (previous[entry.key]) {
        const next = { ...previous }
        delete next[entry.key]
        return next
      }
      return { ...previous, [entry.key]: entry }
    })
  }

  function handleSelectNativeItem(item: NativeSessionItem) {
    if (item.source_kind === 'ide') {
      const localId =
        unifiedProject?.local_project_id ?? item.external_project_id ?? ''
      if (localId) {
        onSelectUnifiedIdeChat(localId, item.external_session_id)
      }
      return
    }
    const profileId = item.profile_id ?? resolvedSingleSource?.profileId ?? ''
    onSelectNative({
      sourceKind: item.source_kind,
      profileId,
      profileName: item.profile_name ?? null,
      sessionId: item.external_session_id,
      title: item.title,
      cwd: item.cwd ?? unifiedProject?.canonical_path ?? null,
      externalProjectId: item.external_project_id ?? null,
      sessionKind: item.session_kind ?? 'main',
      archived: Boolean(item.archived),
      provenance: item.provenance ?? null,
      metadata: item.metadata ?? null,
    })
  }

  function openSingleNativeTransfer(
    item: NativeSessionItem,
    operation: TransferOperationType,
  ) {
    const profileId =
      item.source_kind === 'ide'
        ? null
        : (item.profile_id ?? resolvedSingleSource?.profileId ?? null)
    const sourceProjId =
      item.source_kind === 'ide'
        ? (unifiedProject?.local_project_id ?? null)
        : (item.external_project_id ?? null)
    onOpenTransfer({
      initialOperation: operation,
      sourceKind: item.source_kind,
      sourceProfileId: profileId,
      sourceProjectId: sourceProjId,
      sourceCwd: item.cwd ?? unifiedProject?.canonical_path ?? null,
      selectedSessionIds: [item.external_session_id],
    })
  }

  const selectedEntries = Object.values(selectedMap)
  const distinctSelectedSources = new Set(
    selectedEntries.map(
      (entry) => `${entry.sourceKind}:${entry.profileId ?? ''}`,
    ),
  )
  const hasMixedSources = distinctSelectedSources.size > 1

  function openBatchTransfer(operation: 'copy_chats' | 'move_chats') {
    if (selectedEntries.length === 0 || hasMixedSources) return
    const first = selectedEntries[0]
    onOpenTransfer({
      initialOperation: operation,
      sourceKind: first.sourceKind,
      sourceProfileId: first.profileId,
      sourceProjectId: first.projectId,
      sourceCwd:
        first.cwd ?? projectCwd ?? unifiedProject?.canonical_path ?? null,
      selectedSessionIds: selectedEntries.map((entry) => entry.sessionId),
    })
  }

  const mainNativeItems = flattenSessions(nativeMain.data?.pages)
  const branchNativeItems = flattenSessions(nativeBranches.data?.pages)
  const archivedNativeItems = flattenSessions(nativeArchived.data?.pages)
  const serviceNativeItems = flattenSessions(nativeService.data?.pages)
  const nativeWarnings = collectWarnings(nativeMain.data?.pages)

  return (
    <section className="panel" aria-labelledby="chats-heading">
      <header className="panel-header">
        <span className="section-label" id="chats-heading">
          Диалоги
        </span>
        <div className="panel-header-actions">
          <button
            type="button"
            className={`quiet${selectMode ? ' selected' : ''}`}
            aria-pressed={selectMode}
            disabled={!hasProject}
            onClick={() => {
              setSelectMode((prev) => {
                if (prev) setSelectedMap({})
                return !prev
              })
            }}
          >
            {selectMode ? 'Готово' : 'Выбрать чаты'}
          </button>
          <button
            type="button"
            className="quiet"
            onClick={() => setCreateOpen(true)}
            aria-label="Новый диалог"
            disabled={!hasProject}
          >
            + Новый
          </button>
        </div>
      </header>

      {hasProject ? (
        <div
          className="session-filter-toggles"
          role="group"
          aria-label="Дополнительные группы диалогов"
        >
          {!isIdeMode ? (
            <button
              type="button"
              className={`filter-chip${showBranches ? ' selected' : ''}`}
              aria-pressed={showBranches}
              onClick={() => setShowBranches((prev) => !prev)}
            >
              Ветки
            </button>
          ) : null}
          <button
            type="button"
            className={`filter-chip${showArchived ? ' selected' : ''}`}
            aria-pressed={showArchived}
            onClick={() => setShowArchived((prev) => !prev)}
          >
            Архив
          </button>
          {!isIdeMode ? (
            <button
              type="button"
              className={`filter-chip${showService ? ' selected' : ''}`}
              aria-pressed={showService}
              onClick={() => setShowService((prev) => !prev)}
            >
              Служебные
            </button>
          ) : null}
        </div>
      ) : null}

      {selectMode && hasProject ? (
        <div
          className="selection-action-bar"
          role="region"
          aria-label="Действия с выбранными чатами"
        >
          <div className="selection-action-summary">
            <strong>Выбрано: {selectedEntries.length}</strong>
            <button
              type="button"
              className="quiet"
              disabled={selectedEntries.length === 0}
              onClick={() => setSelectedMap({})}
            >
              Снять выбор
            </button>
          </div>
          {hasMixedSources ? (
            <p className="hint" style={{ margin: 0 }}>
              Для пакетного переноса выберите чаты из одного источника и
              профиля.
            </p>
          ) : null}
          <div className="selection-action-buttons">
            <button
              type="button"
              className="quiet"
              disabled={selectedEntries.length === 0 || hasMixedSources}
              onClick={() => openBatchTransfer('copy_chats')}
            >
              Копировать в…
            </button>
            <button
              type="button"
              className="quiet"
              disabled={selectedEntries.length === 0 || hasMixedSources}
              onClick={() => openBatchTransfer('move_chats')}
            >
              Перенести…
            </button>
          </div>
        </div>
      ) : null}

      {!hasProject ? (
        <p className="panel-empty">Выберите проект, чтобы увидеть диалоги.</p>
      ) : isIdeMode ? (
        <div className="panel-scroll">
          <ChatsList
            chats={ideChats.data ?? []}
            loading={ideChats.isLoading}
            error={ideChats.error ? describeError(ideChats.error) : null}
            selectedId={selectedId}
            activity={activity}
            selectMode={selectMode}
            selectedMap={selectedMap}
            projectId={projectId}
            projectCwd={projectCwd}
            onSelect={onSelect}
            onToggleSelect={toggleMultiSelect}
            onContextMenu={(target) => setIdeMenu(target)}
            onRetry={() => void ideChats.refetch()}
          />
          {showArchived ? (
            <div className="session-group-section">
              <span className="section-label">Архив</span>
              {ideArchivedChats.isLoading ? (
                <p className="panel-empty" role="status">
                  Загружаем архив…
                </p>
              ) : ideArchivedChats.error ? (
                <p className="panel-empty error">
                  {describeError(ideArchivedChats.error)}
                </p>
              ) : (ideArchivedChats.data?.length ?? 0) === 0 ? (
                <p className="panel-empty">Архивных диалогов нет.</p>
              ) : (
                <ul
                  className="panel-list"
                  role="listbox"
                  aria-label="Архивные диалоги"
                >
                  {(ideArchivedChats.data ?? []).map((chat) => {
                    const key = compositeSessionKey('ide', null, chat.id)
                    const selected = chat.id === selectedId
                    return (
                      <li
                        key={chat.id}
                        className={selectMode ? 'panel-item-row' : undefined}
                      >
                        {selectMode ? (
                          <input
                            type="checkbox"
                            className="panel-item-checkbox"
                            aria-label={`Выбрать чат «${chat.title}»`}
                            checked={Boolean(selectedMap[key])}
                            onChange={() =>
                              toggleMultiSelect({
                                key,
                                sourceKind: 'ide',
                                profileId: null,
                                projectId,
                                cwd: projectCwd,
                                sessionId: chat.id,
                                title: chat.title,
                              })
                            }
                          />
                        ) : null}
                        <button
                          type="button"
                          role="option"
                          aria-selected={selected}
                          className={`panel-item${selected ? ' selected' : ''}`}
                          onClick={() => onSelect(chat)}
                          {...contextMenuHandlers((target) =>
                            setIdeMenu({ ...target, chat }),
                          )}
                        >
                          <span className="panel-item-title">
                            <strong>{chat.title}</strong>
                          </span>
                          <span className="meta">
                            <span className="pill plain">Архив</span>
                            <span>{formatDateTime(chat.updated_at)}</span>
                          </span>
                        </button>
                      </li>
                    )
                  })}
                </ul>
              )}
            </div>
          ) : null}
        </div>
      ) : (
        <div className="panel-scroll">
          {nativeWarnings.length > 0 ? (
            <div className="panel-warning" role="status">
              {nativeWarnings.map((warning, idx) => (
                <p key={idx}>{warning}</p>
              ))}
            </div>
          ) : null}
          <NativeSessionsList
            items={mainNativeItems}
            loading={nativeMain.isLoading}
            error={nativeMain.error ? describeError(nativeMain.error) : null}
            emptyMessage="В проекте ещё нет диалогов. Нажмите «+ Новый», чтобы начать."
            listLabel="Диалоги"
            showSourceBadges={sourceFilter === 'all'}
            selectedCompositeKey={selectedCompositeKey}
            selectMode={selectMode}
            selectedMap={selectedMap}
            unifiedProject={unifiedProject}
            resolvedSingleProfileId={resolvedSingleSource?.profileId ?? null}
            hasNextPage={Boolean(nativeMain.hasNextPage)}
            fetchingNextPage={nativeMain.isFetchingNextPage}
            onLoadMore={() => void nativeMain.fetchNextPage()}
            onSelect={handleSelectNativeItem}
            onToggleSelect={toggleMultiSelect}
            onContextMenu={(target) => setNativeMenu(target)}
            onRetry={() => void nativeMain.refetch()}
          />
          {showBranches ? (
            <div className="session-group-section">
              <span className="section-label">Ветки</span>
              <NativeSessionsList
                items={branchNativeItems}
                loading={nativeBranches.isLoading}
                error={
                  nativeBranches.error
                    ? describeError(nativeBranches.error)
                    : null
                }
                emptyMessage="Веток нет."
                listLabel="Ветки диалогов"
                showSourceBadges={sourceFilter === 'all'}
                selectedCompositeKey={selectedCompositeKey}
                selectMode={selectMode}
                selectedMap={selectedMap}
                unifiedProject={unifiedProject}
                resolvedSingleProfileId={
                  resolvedSingleSource?.profileId ?? null
                }
                hasNextPage={Boolean(nativeBranches.hasNextPage)}
                fetchingNextPage={nativeBranches.isFetchingNextPage}
                onLoadMore={() => void nativeBranches.fetchNextPage()}
                onSelect={handleSelectNativeItem}
                onToggleSelect={toggleMultiSelect}
                onContextMenu={(target) => setNativeMenu(target)}
                onRetry={() => void nativeBranches.refetch()}
              />
            </div>
          ) : null}
          {showArchived ? (
            <div className="session-group-section">
              <span className="section-label">Архив</span>
              <NativeSessionsList
                items={archivedNativeItems}
                loading={nativeArchived.isLoading}
                error={
                  nativeArchived.error
                    ? describeError(nativeArchived.error)
                    : null
                }
                emptyMessage="Архивных диалогов нет."
                listLabel="Архивные диалоги"
                showSourceBadges={sourceFilter === 'all'}
                selectedCompositeKey={selectedCompositeKey}
                selectMode={selectMode}
                selectedMap={selectedMap}
                unifiedProject={unifiedProject}
                resolvedSingleProfileId={
                  resolvedSingleSource?.profileId ?? null
                }
                hasNextPage={Boolean(nativeArchived.hasNextPage)}
                fetchingNextPage={nativeArchived.isFetchingNextPage}
                onLoadMore={() => void nativeArchived.fetchNextPage()}
                onSelect={handleSelectNativeItem}
                onToggleSelect={toggleMultiSelect}
                onContextMenu={(target) => setNativeMenu(target)}
                onRetry={() => void nativeArchived.refetch()}
              />
            </div>
          ) : null}
          {showService ? (
            <div className="session-group-section">
              <span className="section-label">Служебные</span>
              <NativeSessionsList
                items={serviceNativeItems}
                loading={nativeService.isLoading}
                error={
                  nativeService.error
                    ? describeError(nativeService.error)
                    : null
                }
                emptyMessage="Служебных сессий нет."
                listLabel="Служебные диалоги"
                showSourceBadges={sourceFilter === 'all'}
                selectedCompositeKey={selectedCompositeKey}
                selectMode={selectMode}
                selectedMap={selectedMap}
                unifiedProject={unifiedProject}
                resolvedSingleProfileId={
                  resolvedSingleSource?.profileId ?? null
                }
                hasNextPage={Boolean(nativeService.hasNextPage)}
                fetchingNextPage={nativeService.isFetchingNextPage}
                onLoadMore={() => void nativeService.fetchNextPage()}
                onSelect={handleSelectNativeItem}
                onToggleSelect={toggleMultiSelect}
                onContextMenu={(target) => setNativeMenu(target)}
                onRetry={() => void nativeService.refetch()}
              />
            </div>
          ) : null}
        </div>
      )}

      {ideMenu ? (
        <ContextMenu
          target={ideMenu}
          label={`Действия с диалогом «${ideMenu.chat.title}»`}
          onClose={closeIdeMenu}
          items={[
            {
              label: 'Копировать чат в…',
              onSelect: () =>
                onOpenTransfer({
                  initialOperation: 'copy_chat',
                  sourceKind: 'ide',
                  sourceProfileId: null,
                  sourceProjectId: projectId,
                  sourceCwd: projectCwd,
                  selectedSessionIds: [ideMenu.chat.id],
                }),
            },
            {
              label: 'Продолжить в…',
              onSelect: () =>
                onOpenTransfer({
                  initialOperation: 'continue_in',
                  sourceKind: 'ide',
                  sourceProfileId: null,
                  sourceProjectId: projectId,
                  sourceCwd: projectCwd,
                  selectedSessionIds: [ideMenu.chat.id],
                }),
            },
            {
              label: 'Перенести в…',
              onSelect: () =>
                onOpenTransfer({
                  initialOperation: 'move_chat',
                  sourceKind: 'ide',
                  sourceProfileId: null,
                  sourceProjectId: projectId,
                  sourceCwd: projectCwd,
                  selectedSessionIds: [ideMenu.chat.id],
                }),
            },
            {
              label: 'Переименовать',
              onSelect: () => setEditingChat(ideMenu.chat),
            },
            ...(!ideMenu.chat.archived
              ? [
                  {
                    label: 'Архивировать',
                    onSelect: () => archiveIdeChat.mutate(ideMenu.chat),
                    disabled: archiveIdeChat.isPending || !csrf,
                    danger: true,
                  },
                ]
              : []),
          ]}
        />
      ) : null}

      {nativeMenu ? (
        <ContextMenu
          target={nativeMenu}
          label={`Действия с диалогом «${nativeMenu.item.title}»`}
          onClose={closeNativeMenu}
          items={[
            {
              label: 'Копировать чат в…',
              onSelect: () =>
                openSingleNativeTransfer(nativeMenu.item, 'copy_chat'),
            },
            {
              label: 'Продолжить в…',
              onSelect: () =>
                openSingleNativeTransfer(nativeMenu.item, 'continue_in'),
            },
            {
              label: 'Перенести в…',
              onSelect: () =>
                openSingleNativeTransfer(nativeMenu.item, 'move_chat'),
            },
          ]}
        />
      ) : null}

      {editingChat ? (
        <EditChatDialog
          chat={editingChat}
          onClose={() => setEditingChat(null)}
          onSaved={(updated) => {
            setEditingChat(null)
            client.setQueryData<Chat[]>(
              ['chats', { projectId, includeArchived: false }],
              (previous = []) =>
                previous.map((item) =>
                  item.id === updated.id ? updated : item,
                ),
            )
            void client.invalidateQueries({ queryKey: ['chats'] })
            void client.invalidateQueries({ queryKey: ['unified-sessions'] })
          }}
        />
      ) : null}

      {createOpen && isIdeMode ? (
        <CreateChatDialog
          projectId={projectId}
          onClose={() => setCreateOpen(false)}
          onCreated={(created) => {
            setCreateOpen(false)
            client.setQueryData<Chat[]>(
              ['chats', { projectId, includeArchived: false }],
              (previous = []) => [
                created,
                ...previous.filter((item) => item.id !== created.id),
              ],
            )
            void client.invalidateQueries({
              queryKey: ['chats', { projectId }],
            })
            void client.invalidateQueries({ queryKey: ['unified-sessions'] })
            onSelect(created)
          }}
        />
      ) : null}

      {createOpen && !isIdeMode && unifiedProject ? (
        <CreateUnifiedChatDialog
          sourceFilter={sourceFilter}
          selectedProfileId={selectedProfileId}
          unifiedProject={unifiedProject}
          harnesses={harnesses}
          onClose={() => setCreateOpen(false)}
          onCreatedIde={(localId, created) => {
            setCreateOpen(false)
            void client.invalidateQueries({ queryKey: ['projects'] })
            void client.invalidateQueries({ queryKey: ['unified-projects'] })
            void client.invalidateQueries({ queryKey: ['chats'] })
            void client.invalidateQueries({ queryKey: ['unified-sessions'] })
            onSelectUnifiedIdeChat(localId, created.id)
          }}
          onCreatedNative={(created) => {
            setCreateOpen(false)
            void client.invalidateQueries({ queryKey: ['unified-projects'] })
            void client.invalidateQueries({ queryKey: ['unified-sessions'] })
            onSelectNative(created)
          }}
        />
      ) : null}
    </section>
  )
}

interface ChatsListProps {
  chats: Chat[]
  loading: boolean
  error: string | null
  selectedId: string | null
  activity: SidebarActivity['chats']
  selectMode: boolean
  selectedMap: Record<string, MultiSelectEntry>
  projectId: string
  projectCwd: string | null
  onSelect: (chat: Chat) => void
  onToggleSelect: (entry: MultiSelectEntry) => void
  onContextMenu: (target: IdeChatMenuTarget) => void
  onRetry: () => void
}

function ChatsList({
  chats,
  loading,
  error,
  selectedId,
  activity,
  selectMode,
  selectedMap,
  projectId,
  projectCwd,
  onSelect,
  onToggleSelect,
  onContextMenu,
  onRetry,
}: ChatsListProps) {
  if (loading) {
    return (
      <p className="panel-empty" role="status">
        Загружаем диалоги…
      </p>
    )
  }
  if (error) {
    return (
      <div className="panel-empty">
        <p className="error">{error}</p>
        <button type="button" className="quiet" onClick={onRetry}>
          Повторить
        </button>
      </div>
    )
  }
  if (chats.length === 0) {
    return (
      <p className="panel-empty">
        В проекте ещё нет диалогов. Нажмите «+ Новый», чтобы начать.
      </p>
    )
  }
  return (
    <ul className="panel-list" role="listbox" aria-label="Диалоги">
      {chats.map((chat) => {
        const selected = chat.id === selectedId
        const key = compositeSessionKey('ide', null, chat.id)
        return (
          <li
            key={chat.id}
            className={selectMode ? 'panel-item-row' : undefined}
          >
            {selectMode ? (
              <input
                type="checkbox"
                className="panel-item-checkbox"
                aria-label={`Выбрать чат «${chat.title}»`}
                checked={Boolean(selectedMap[key])}
                onChange={() =>
                  onToggleSelect({
                    key,
                    sourceKind: 'ide',
                    profileId: null,
                    projectId,
                    cwd: projectCwd,
                    sessionId: chat.id,
                    title: chat.title,
                  })
                }
              />
            ) : null}
            <button
              type="button"
              role="option"
              {...assistanceZone(
                { zone: 'chat', project_id: projectId, chat_id: chat.id },
                chat.title,
              )}
              aria-selected={selected}
              className={`panel-item${selected ? ' selected' : ''}`}
              onClick={() => onSelect(chat)}
              {...contextMenuHandlers((target) =>
                onContextMenu({ ...target, chat }),
              )}
            >
              <span className="panel-item-title">
                <strong>{chat.title}</strong>
                <ActivityIndicators
                  activity={activity?.[chat.id]}
                  scope="chat"
                />
              </span>
              <span className="meta">
                <span>{formatDateTime(chat.updated_at)}</span>
              </span>
            </button>
          </li>
        )
      })}
    </ul>
  )
}

interface NativeSessionsListProps {
  items: NativeSessionItem[]
  loading: boolean
  error: string | null
  emptyMessage: string
  listLabel: string
  showSourceBadges: boolean
  selectedCompositeKey: string | null
  selectMode: boolean
  selectedMap: Record<string, MultiSelectEntry>
  unifiedProject: UnifiedProjectItem | null
  resolvedSingleProfileId: string | null
  hasNextPage: boolean
  fetchingNextPage: boolean
  onLoadMore: () => void
  onSelect: (item: NativeSessionItem) => void
  onToggleSelect: (entry: MultiSelectEntry) => void
  onContextMenu: (target: NativeChatMenuTarget) => void
  onRetry: () => void
}

function NativeSessionsList({
  items,
  loading,
  error,
  emptyMessage,
  listLabel,
  showSourceBadges,
  selectedCompositeKey,
  selectMode,
  selectedMap,
  unifiedProject,
  resolvedSingleProfileId,
  hasNextPage,
  fetchingNextPage,
  onLoadMore,
  onSelect,
  onToggleSelect,
  onContextMenu,
  onRetry,
}: NativeSessionsListProps) {
  if (loading) {
    return (
      <p className="panel-empty" role="status">
        Загружаем диалоги…
      </p>
    )
  }
  if (error) {
    return (
      <div className="panel-empty">
        <p className="error">{error}</p>
        <button type="button" className="quiet" onClick={onRetry}>
          Повторить
        </button>
      </div>
    )
  }
  if (items.length === 0) {
    return <p className="panel-empty">{emptyMessage}</p>
  }
  return (
    <>
      <ul className="panel-list" role="listbox" aria-label={listLabel}>
        {items.map((item) => {
          const profileId =
            item.source_kind === 'ide'
              ? null
              : (item.profile_id ?? resolvedSingleProfileId ?? null)
          const key = compositeSessionKey(
            item.source_kind,
            profileId,
            item.external_session_id,
          )
          const selected = key === selectedCompositeKey
          return (
            <li key={key} className={selectMode ? 'panel-item-row' : undefined}>
              {selectMode ? (
                <input
                  type="checkbox"
                  className="panel-item-checkbox"
                  aria-label={`Выбрать чат «${item.title}»`}
                  checked={Boolean(selectedMap[key])}
                  onChange={() =>
                    onToggleSelect({
                      key,
                      sourceKind: item.source_kind,
                      profileId,
                      projectId:
                        item.source_kind === 'ide'
                          ? (unifiedProject?.local_project_id ?? null)
                          : (item.external_project_id ?? null),
                      cwd: item.cwd ?? unifiedProject?.canonical_path ?? null,
                      sessionId: item.external_session_id,
                      title: item.title,
                    })
                  }
                />
              ) : null}
              <button
                type="button"
                role="option"
                aria-selected={selected}
                className={`panel-item${selected ? ' selected' : ''}`}
                onClick={() => onSelect(item)}
                {...contextMenuHandlers((target) =>
                  onContextMenu({ ...target, item }),
                )}
              >
                <span className="panel-item-title">
                  <strong>{item.title}</strong>
                </span>
                <span className="meta meta-wrap">
                  {showSourceBadges ? (
                    <span
                      className={`pill source-badge source-badge-${item.source_kind}`}
                    >
                      {sessionSourceBadge(item)}
                    </span>
                  ) : item.source_kind === 'antigravity' &&
                    item.metadata?.client_variant === 'app' ? (
                    <span className="pill source-badge source-badge-antigravity">
                      Antigravity App (эксп.)
                    </span>
                  ) : null}
                  {item.session_kind === 'branch' ? (
                    <span className="pill plain">Ветка</span>
                  ) : item.session_kind === 'service' ? (
                    <span className="pill plain">Служебный</span>
                  ) : null}
                  {item.archived ? (
                    <span className="pill plain">Архив</span>
                  ) : null}
                  <span>
                    {formatSessionTime(item.updated_at ?? item.created_at)}
                  </span>
                </span>
              </button>
            </li>
          )
        })}
      </ul>
      {hasNextPage ? (
        <button
          type="button"
          className="quiet load-more-button"
          disabled={fetchingNextPage}
          onClick={onLoadMore}
        >
          {fetchingNextPage ? 'Загружаем…' : 'Загрузить ещё'}
        </button>
      ) : null}
    </>
  )
}

interface CreateChatDialogProps {
  projectId: string
  onClose: () => void
  onCreated: (chat: Chat) => void
}

function CreateChatDialog({
  projectId,
  onClose,
  onCreated,
}: CreateChatDialogProps) {
  const csrf = useCsrfToken()
  const [title, setTitle] = useState('')
  const create = useMutation({
    mutationFn: () => chatsApi.create(projectId, { title: title.trim() }, csrf),
    onSuccess: onCreated,
  })
  const submit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    create.mutate()
  }
  return (
    <Modal
      onClose={onClose}
      busy={create.isPending}
      labelledBy="create-chat-title"
    >
      <form className="dialog" onSubmit={submit}>
        <header>
          <h3 id="create-chat-title">Новый диалог</h3>
          <button
            type="button"
            className="quiet"
            aria-label="Закрыть"
            onClick={onClose}
          >
            ×
          </button>
        </header>
        <label htmlFor="chat-title">Название</label>
        <input
          id="chat-title"
          type="text"
          autoFocus
          required
          maxLength={128}
          value={title}
          onChange={(event) => setTitle(event.target.value)}
        />
        {create.error ? (
          <p className="error" role="alert">
            {renderChatError(create.error)}
          </p>
        ) : null}
        <footer>
          <button type="button" className="quiet" onClick={onClose}>
            Отмена
          </button>
          <button
            type="submit"
            disabled={create.isPending || !title.trim() || !csrf}
          >
            {create.isPending ? 'Создаём…' : 'Создать'}
          </button>
        </footer>
      </form>
    </Modal>
  )
}

interface TargetProfileChoice {
  key: string
  sourceKind: SourceKind
  profileId: string | null
  profileName: string | null
  label: string
}

export function CreateUnifiedChatDialog({
  sourceFilter,
  selectedProfileId,
  unifiedProject,
  harnesses,
  onClose,
  onCreatedIde,
  onCreatedNative,
}: {
  sourceFilter: SourceFilter
  selectedProfileId: string | null
  unifiedProject: UnifiedProjectItem
  harnesses: HarnessProfile[]
  onClose: () => void
  onCreatedIde: (localProjectId: string, chat: Chat) => void
  onCreatedNative: (session: NativeSelectedSession) => void
}) {
  const csrf = useCsrfToken()
  const [title, setTitle] = useState('')

  const { targetChoices, skippedAppNames } = useMemo<{
    targetChoices: TargetProfileChoice[]
    skippedAppNames: string[]
  }>(() => {
    const list: TargetProfileChoice[] = []
    const skippedApp: string[] = []
    const skippedAppProfileIds = new Set<string>()
    if (sourceFilter === 'all') {
      list.push({
        key: 'ide:local',
        sourceKind: 'ide',
        profileId: null,
        profileName: null,
        label: SOURCE_KIND_LABELS.ide,
      })
    }
    const seenProfileIds = new Set<string>()
    for (const profile of harnesses) {
      if (profile.archived) continue
      if (sourceFilter !== 'all' && profile.harness_kind !== sourceFilter) {
        continue
      }
      if (isAntigravityAppProfile(profile)) {
        skippedAppProfileIds.add(profile.id)
        skippedApp.push(profile.name)
        continue
      }
      seenProfileIds.add(profile.id)
      const kindLabel = SOURCE_KIND_LABELS[profile.harness_kind]
      list.push({
        key: `${profile.harness_kind}:${profile.id}`,
        sourceKind: profile.harness_kind,
        profileId: profile.id,
        profileName: profile.name,
        label: `${profile.name} (${kindLabel})`,
      })
    }
    for (const src of unifiedProject.sources ?? []) {
      if (src.source_kind === 'ide' || !src.profile_id) continue
      if (sourceFilter !== 'all' && src.source_kind !== sourceFilter) continue
      if (
        seenProfileIds.has(src.profile_id) ||
        skippedAppProfileIds.has(src.profile_id)
      ) {
        continue
      }
      seenProfileIds.add(src.profile_id)
      list.push({
        key: `${src.source_kind}:${src.profile_id}`,
        sourceKind: src.source_kind,
        profileId: src.profile_id,
        profileName: src.profile_name ?? null,
        label: src.profile_name
          ? `${src.profile_name} (${SOURCE_KIND_LABELS[src.source_kind]})`
          : SOURCE_KIND_LABELS[src.source_kind],
      })
    }
    return { targetChoices: list, skippedAppNames: skippedApp }
  }, [harnesses, sourceFilter, unifiedProject.sources])

  const defaultChoiceKey = useMemo(() => {
    if (selectedProfileId) {
      const match = targetChoices.find((c) => c.profileId === selectedProfileId)
      if (match) return match.key
    }
    return targetChoices[0]?.key ?? ''
  }, [selectedProfileId, targetChoices])

  const [selectedChoiceKey, setSelectedChoiceKey] = useState(defaultChoiceKey)
  const chosen =
    targetChoices.find((c) => c.key === selectedChoiceKey) ?? targetChoices[0]

  const create = useMutation({
    mutationFn: async () => {
      if (!chosen) {
        throw new Error('Выберите профиль для создания диалога.')
      }
      if (chosen.sourceKind === 'ide') {
        let localId = unifiedProject.local_project_id ?? null
        if (!localId) {
          const createdProject = await projectsApi.create(
            {
              name: unifiedProject.name,
              workspace_path: unifiedProject.canonical_path,
            },
            csrf,
          )
          localId = createdProject.id
        }
        const chat = await chatsApi.create(
          localId,
          { title: title.trim() },
          csrf,
        )
        return { kind: 'ide' as const, localId, chat }
      }
      const matchedSource = (unifiedProject.sources ?? []).find(
        (s) =>
          s.source_kind === chosen.sourceKind &&
          s.profile_id === chosen.profileId,
      )
      const created = await nativeChatsApi.createSession(
        chosen.profileId!,
        {
          cwd: unifiedProject.canonical_path,
          title: title.trim(),
          project_id: matchedSource?.external_project_id ?? null,
        },
        csrf,
      )
      return {
        kind: 'native' as const,
        session: {
          sourceKind: chosen.sourceKind,
          profileId: chosen.profileId!,
          profileName: created.profile_name ?? chosen.profileName,
          sessionId: created.external_session_id,
          title: created.title,
          cwd: created.cwd ?? unifiedProject.canonical_path,
          externalProjectId: created.external_project_id ?? null,
          sessionKind: created.session_kind ?? 'main',
          archived: Boolean(created.archived),
          provenance: created.provenance ?? null,
          metadata: created.metadata ?? null,
        } satisfies NativeSelectedSession,
      }
    },
    onSuccess: (result) => {
      if (result.kind === 'ide') {
        onCreatedIde(result.localId, result.chat)
      } else {
        onCreatedNative(result.session)
      }
    },
  })

  return (
    <Modal
      onClose={onClose}
      busy={create.isPending}
      labelledBy="create-unified-chat-title"
    >
      <form
        className="dialog"
        onSubmit={(event) => {
          event.preventDefault()
          create.mutate()
        }}
      >
        <header>
          <h3 id="create-unified-chat-title">Новый диалог</h3>
          <button
            type="button"
            className="quiet"
            aria-label="Закрыть"
            onClick={onClose}
          >
            ×
          </button>
        </header>
        <label htmlFor="chat-target-profile">Профиль</label>
        <select
          id="chat-target-profile"
          value={chosen?.key ?? ''}
          onChange={(event) => setSelectedChoiceKey(event.target.value)}
        >
          {targetChoices.length === 0 ? (
            <option value="">Нет доступных профилей</option>
          ) : (
            targetChoices.map((choice) => (
              <option key={choice.key} value={choice.key}>
                {choice.label}
              </option>
            ))
          )}
        </select>
        {skippedAppNames.length > 0 ? (
          <p className="hint" role="status">
            Профили Antigravity App не поддерживают создание пустых диалогов без
            отправки первого запроса модели и скрыты из списка (
            {skippedAppNames.join(', ')}). Используйте Antigravity CLI или
            перенос в режиме «Черновик первого сообщения».
          </p>
        ) : null}
        <label htmlFor="chat-title">Название</label>
        <input
          id="chat-title"
          type="text"
          autoFocus
          required
          maxLength={128}
          value={title}
          onChange={(event) => setTitle(event.target.value)}
        />
        {create.error ? (
          <p className="error" role="alert">
            {renderChatError(create.error)}
          </p>
        ) : null}
        <footer>
          <button type="button" className="quiet" onClick={onClose}>
            Отмена
          </button>
          <button
            type="submit"
            disabled={create.isPending || !title.trim() || !chosen || !csrf}
          >
            {create.isPending ? 'Создаём…' : 'Создать'}
          </button>
        </footer>
      </form>
    </Modal>
  )
}

function EditChatDialog({
  chat: initial,
  onClose,
  onSaved,
}: {
  chat: Chat
  onClose: () => void
  onSaved: (chat: Chat) => void
}) {
  const csrf = useCsrfToken()
  const [chat, setChat] = useState(initial)
  const [title, setTitle] = useState(initial.title)
  const save = useMutation({
    mutationFn: () =>
      chatsApi.update(
        chat.id,
        { title: title.trim(), expected_version: chat.version },
        csrf,
      ),
    onSuccess: onSaved,
  })
  const reload = useMutation({
    mutationFn: () => chatsApi.get(chat.id),
    onSuccess: (updated) => {
      setChat(updated)
      setTitle(updated.title)
      save.reset()
    },
  })
  return (
    <Modal
      onClose={onClose}
      busy={save.isPending || reload.isPending}
      labelledBy="chat-edit-title"
    >
      <form
        className="dialog"
        onSubmit={(event) => {
          event.preventDefault()
          if (title.trim() && !save.isPending) save.mutate()
        }}
      >
        <header>
          <h3 id="chat-edit-title">Переименовать диалог</h3>
          <button
            type="button"
            className="quiet"
            aria-label="Закрыть"
            onClick={onClose}
          >
            ×
          </button>
        </header>
        <label htmlFor="chat-edit-name">Название</label>
        <input
          id="chat-edit-name"
          required
          autoFocus
          maxLength={128}
          value={title}
          onChange={(event) => setTitle(event.target.value)}
        />
        <EditorError
          error={save.error ?? reload.error}
          onReload={() => reload.mutate()}
        />
        <footer>
          <button type="button" className="quiet" onClick={onClose}>
            Отмена
          </button>
          <button disabled={!csrf || !title.trim()}>Сохранить</button>
        </footer>
      </form>
    </Modal>
  )
}

function renderChatError(error: unknown): string {
  if (error instanceof ApiError) return error.body.message
  return describeError(error)
}
