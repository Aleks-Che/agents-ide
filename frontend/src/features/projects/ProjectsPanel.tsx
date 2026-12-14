import { ArrowLeftRight } from 'lucide-react'
import { Modal } from '../../app/Modal'
import { assistanceZone } from '../assistance/targets'
import { EditorError } from '../settings/EditorError'
import { useCallback, useState } from 'react'
import {
  contextMenuHandlers,
  type ContextMenuTarget,
} from '../../app/context_menu'
import { ContextMenu } from '../../app/ContextMenu'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ApiError } from '../../api/client'
import {
  isHarnessSourceKind,
  nativeChatsApi,
  type SourceFilter,
  type UnifiedProjectItem,
  type UnifiedProjectSource,
} from '../../api/native_chats'
import { describeError, projectsApi, type Project } from '../../api/projects'
import type { HarnessProfile } from '../../api/settings'
import { SOURCE_KIND_LABELS } from '../../api/transfers'
import {
  probeWorkspace,
  summariseProbe,
  type WorkspaceSummary,
} from '../../api/workspace'
import { basename, formatDateTime, shortHash } from '../../app/format'
import { useCsrfToken } from '../../app/session'
import type { SidebarActivity } from '../../api/activity'
import { ActivityIndicators } from '../../app/ActivityIndicators'
import type {
  TransferOperationType,
  TransferSourceOption,
  TransferWizardRequest,
} from '../transfers/TransferWizardModal'

interface ProjectMenuTarget extends ContextMenuTarget {
  project: Project
}

interface UnifiedProjectMenuTarget extends ContextMenuTarget {
  project: UnifiedProjectItem
}

const SOURCE_FILTER_OPTIONS: Array<{ value: SourceFilter; label: string }> = [
  { value: 'ide', label: 'Agents IDE' },
  { value: 'codex', label: 'Codex' },
  { value: 'opencode', label: 'OpenCode' },
  { value: 'antigravity', label: 'Antigravity' },
  { value: 'all', label: 'Все' },
]

function formatCatalogWarning(warning: Record<string, unknown>): string {
  const message =
    typeof warning.message === 'string' && warning.message.trim()
      ? warning.message.trim()
      : typeof warning.detail === 'string' && warning.detail.trim()
        ? warning.detail.trim()
        : typeof warning.reason === 'string' && warning.reason.trim()
          ? warning.reason.trim()
          : 'Часть профилей временно недоступна.'
  const profileName =
    typeof warning.profile_name === 'string' && warning.profile_name.trim()
      ? warning.profile_name.trim()
      : null
  return profileName ? `${profileName}: ${message}` : message
}

function sourceBadgeLabel(
  source: UnifiedProjectSource,
  multiProfileKinds: Set<string>,
): string {
  if (source.source_kind === 'ide') return 'IDE'
  const base = SOURCE_KIND_LABELS[source.source_kind]
  if (multiProfileKinds.has(source.source_kind) && source.profile_name) {
    return `${base} · ${source.profile_name}`
  }
  return base
}

function buildAvailableSources(
  item: UnifiedProjectItem,
  sourceFilter: SourceFilter,
  profileId: string | null,
): TransferSourceOption[] {
  const seen = new Set<string>()
  const options: TransferSourceOption[] = []
  for (const src of item.sources ?? []) {
    if (sourceFilter !== 'all' && src.source_kind !== sourceFilter) continue
    if (profileId && (src.profile_id ?? null) !== profileId) continue
    const key = `${src.source_kind}:${src.profile_id ?? ''}`
    if (seen.has(key)) continue
    seen.add(key)
    const label =
      src.source_kind === 'ide'
        ? SOURCE_KIND_LABELS.ide
        : src.profile_name
          ? `${src.profile_name} (${SOURCE_KIND_LABELS[src.source_kind]})`
          : SOURCE_KIND_LABELS[src.source_kind]
    options.push({
      sourceKind: src.source_kind,
      profileId: src.profile_id ?? null,
      label,
      projectId:
        src.source_kind === 'ide'
          ? (item.local_project_id ?? null)
          : (src.external_project_id ?? null),
      bindingId: src.binding_id ?? null,
      cwd: item.canonical_path,
    })
  }
  return options
}

// eslint-disable-next-line react-refresh/only-export-components
export function buildUnifiedTransferRequest(
  item: UnifiedProjectItem,
  operation: TransferOperationType,
  sourceFilter: SourceFilter,
  profileId: string | null,
): TransferWizardRequest {
  const availableSources = buildAvailableSources(item, sourceFilter, profileId)
  if (sourceFilter === 'all' || availableSources.length > 1) {
    return {
      initialOperation: operation,
      sourceKind: 'all',
      sourceProjectId: null,
      sourceCwd: item.canonical_path,
      availableSources,
    }
  }
  if (availableSources.length === 1) {
    const only = availableSources[0]
    return {
      initialOperation: operation,
      sourceKind: only.sourceKind,
      sourceProfileId: only.profileId,
      sourceProjectId: only.projectId ?? null,
      sourceCwd: only.cwd ?? item.canonical_path,
      availableSources,
    }
  }
  const matchedSource = (item.sources ?? []).find(
    (src) =>
      src.source_kind === sourceFilter &&
      (!profileId || (src.profile_id ?? null) === profileId),
  )
  return {
    initialOperation: operation,
    sourceKind: sourceFilter,
    sourceProfileId: profileId,
    sourceProjectId:
      sourceFilter === 'ide'
        ? (item.local_project_id ?? null)
        : (matchedSource?.external_project_id ?? null),
    sourceCwd: item.canonical_path,
    availableSources,
  }
}

export interface ProjectsPanelProps {
  activity: SidebarActivity['projects']
  sourceFilter: SourceFilter
  onSourceFilterChange: (filter: SourceFilter) => void
  selectedProfileId: string | null
  onSelectedProfileIdChange: (profileId: string | null) => void
  harnesses: HarnessProfile[]
  selectedId: string | null
  selectedUnifiedId: string | null
  onSelect: (project: Project) => void
  onSelectUnified: (project: UnifiedProjectItem) => void
  onRenamed: (project: Project) => void
  onRemoved: (projectId: string) => void
  onOpenTransfer: (request: TransferWizardRequest) => void
  onOpenTransferJournal: () => void
}

export function ProjectsPanel({
  activity,
  sourceFilter,
  onSourceFilterChange,
  selectedProfileId,
  onSelectedProfileIdChange,
  harnesses,
  selectedId,
  selectedUnifiedId,
  onSelect,
  onSelectUnified,
  onRenamed,
  onRemoved,
  onOpenTransfer,
  onOpenTransferJournal,
}: ProjectsPanelProps) {
  const client = useQueryClient()
  const csrf = useCsrfToken()
  const [createOpen, setCreateOpen] = useState(false)
  const [editing, setEditing] = useState<Project | null>(null)
  const [menu, setMenu] = useState<ProjectMenuTarget | null>(null)
  const [unifiedMenu, setUnifiedMenu] =
    useState<UnifiedProjectMenuTarget | null>(null)
  const closeMenu = useCallback(() => setMenu(null), [])
  const closeUnifiedMenu = useCallback(() => setUnifiedMenu(null), [])

  const projects = useQuery({
    queryKey: ['projects', { includeArchived: false }],
    queryFn: () => projectsApi.list({ includeArchived: false }),
    enabled: sourceFilter === 'ide',
  })

  const matchingProfiles = isHarnessSourceKind(sourceFilter)
    ? harnesses.filter(
        (profile) => !profile.archived && profile.harness_kind === sourceFilter,
      )
    : []

  const activeProfileFilter =
    isHarnessSourceKind(sourceFilter) &&
    selectedProfileId &&
    matchingProfiles.some((profile) => profile.id === selectedProfileId)
      ? selectedProfileId
      : null

  const unifiedProjects = useQuery({
    queryKey: ['unified-projects', sourceFilter, activeProfileFilter],
    queryFn: ({ signal }) =>
      nativeChatsApi.listUnifiedProjects(
        { sourceFilter, profileId: activeProfileFilter },
        signal,
      ),
    enabled: sourceFilter !== 'ide',
  })

  const remove = useMutation({
    mutationFn: (project: Project) =>
      projectsApi.archive(
        project.id,
        { archive: true, expected_version: project.version },
        csrf,
      ),
    onSuccess: (removed) => {
      client.setQueryData<Project[]>(
        ['projects', { includeArchived: false }],
        (previous = []) => previous.filter((item) => item.id !== removed.id),
      )
      void client.invalidateQueries({ queryKey: ['projects'] })
      void client.invalidateQueries({ queryKey: ['unified-projects'] })
      onRemoved(removed.id)
    },
    onError: () => {
      void client.invalidateQueries({ queryKey: ['projects'] })
    },
  })

  const multiProfileKinds = new Set<string>()
  const countsByKind = new Map<string, number>()
  for (const profile of harnesses) {
    if (profile.archived) continue
    const next = (countsByKind.get(profile.harness_kind) ?? 0) + 1
    countsByKind.set(profile.harness_kind, next)
    if (next > 1) multiProfileKinds.add(profile.harness_kind)
  }

  return (
    <section className="panel" aria-labelledby="projects-heading">
      <header className="panel-header">
        <span className="section-label" id="projects-heading">
          Проекты
        </span>
        <div className="panel-header-actions">
          <button
            type="button"
            className="quiet icon-button"
            onClick={onOpenTransferJournal}
            aria-label="Журнал переносов"
            title="Журнал переносов"
          >
            <ArrowLeftRight size={14} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="quiet"
            onClick={() => setCreateOpen(true)}
            aria-label="Новый проект"
          >
            + Новый
          </button>
        </div>
      </header>
      <div
        className="source-switcher"
        role="group"
        aria-label="Источник проектов"
      >
        {SOURCE_FILTER_OPTIONS.map((option) => (
          <button
            key={option.value}
            type="button"
            className={`source-switcher-btn${sourceFilter === option.value ? ' selected' : ''}`}
            aria-pressed={sourceFilter === option.value}
            onClick={() => onSourceFilterChange(option.value)}
          >
            {option.label}
          </button>
        ))}
      </div>
      {matchingProfiles.length > 1 ? (
        <div className="panel-profile-filter">
          <select
            aria-label="Профиль источника"
            value={activeProfileFilter ?? ''}
            onChange={(event) =>
              onSelectedProfileIdChange(event.target.value || null)
            }
          >
            <option value="">Все профили ({matchingProfiles.length})</option>
            {matchingProfiles.map((profile) => (
              <option key={profile.id} value={profile.id}>
                {profile.name}
              </option>
            ))}
          </select>
        </div>
      ) : null}
      {sourceFilter === 'ide' ? (
        <ProjectsList
          activity={activity}
          projects={projects.data ?? []}
          loading={projects.isLoading}
          error={projects.error ? describeError(projects.error) : null}
          selectedId={selectedId}
          onSelect={onSelect}
          onContextMenu={(target) => {
            if (!remove.isPending) remove.reset()
            setMenu(target)
          }}
          onRetry={() => void projects.refetch()}
        />
      ) : (
        <UnifiedProjectsList
          sourceFilter={sourceFilter}
          items={unifiedProjects.data?.items ?? []}
          warnings={unifiedProjects.data?.warnings ?? []}
          loading={unifiedProjects.isLoading}
          error={
            unifiedProjects.error ? describeError(unifiedProjects.error) : null
          }
          selectedId={selectedUnifiedId}
          multiProfileKinds={multiProfileKinds}
          onSelect={onSelectUnified}
          onContextMenu={(target) => setUnifiedMenu(target)}
          onRetry={() => void unifiedProjects.refetch()}
        />
      )}
      {menu ? (
        <ContextMenu
          target={menu}
          label={`Действия с проектом «${menu.project.name}»`}
          onClose={closeMenu}
          items={[
            {
              label: 'Переименовать',
              onSelect: () => setEditing(menu.project),
            },
            {
              label: 'Удалить из списка',
              onSelect: () => remove.mutate(menu.project),
              disabled: remove.isPending || !csrf,
              danger: true,
              title: 'Файлы проекта на диске сохранятся',
            },
            {
              label: 'Копировать проект в…',
              onSelect: () =>
                onOpenTransfer({
                  initialOperation: 'copy_project',
                  sourceKind: 'ide',
                  sourceProfileId: null,
                  sourceProjectId: menu.project.id,
                  sourceCwd: menu.project.workspace.normalized_path,
                }),
            },
            {
              label: 'Перенести проект в…',
              onSelect: () =>
                onOpenTransfer({
                  initialOperation: 'move_project',
                  sourceKind: 'ide',
                  sourceProfileId: null,
                  sourceProjectId: menu.project.id,
                  sourceCwd: menu.project.workspace.normalized_path,
                }),
            },
          ]}
        />
      ) : null}
      {unifiedMenu ? (
        <ContextMenu
          target={unifiedMenu}
          label={`Действия с проектом «${unifiedMenu.project.name}»`}
          onClose={closeUnifiedMenu}
          items={[
            {
              label: 'Копировать проект в…',
              onSelect: () =>
                onOpenTransfer(
                  buildUnifiedTransferRequest(
                    unifiedMenu.project,
                    'copy_project',
                    sourceFilter,
                    activeProfileFilter,
                  ),
                ),
            },
            {
              label: 'Перенести проект в…',
              onSelect: () =>
                onOpenTransfer(
                  buildUnifiedTransferRequest(
                    unifiedMenu.project,
                    'move_project',
                    sourceFilter,
                    activeProfileFilter,
                  ),
                ),
            },
          ]}
        />
      ) : null}
      {remove.isPending ? (
        <p className="panel-empty" role="status">
          Удаляем проект из списка…
        </p>
      ) : null}
      {remove.error ? (
        <p className="panel-empty error" role="alert">
          Не удалось удалить «{remove.variables?.name}» из списка.{' '}
          {remove.error instanceof ApiError &&
          remove.error.body.code === 'project_has_active_runs'
            ? 'Сначала завершите активные запуски проекта.'
            : describeError(remove.error)}
        </p>
      ) : null}
      {editing ? (
        <EditProjectDialog
          project={editing}
          onClose={() => setEditing(null)}
          onSaved={(updated) => {
            setEditing(null)
            client.setQueryData<Project[]>(
              ['projects', { includeArchived: false }],
              (previous = []) =>
                previous.map((item) =>
                  item.id === updated.id ? updated : item,
                ),
            )
            void client.invalidateQueries({ queryKey: ['projects'] })
            void client.invalidateQueries({ queryKey: ['unified-projects'] })
            onRenamed(updated)
          }}
        />
      ) : null}
      {createOpen ? (
        <CreateProjectDialog
          onClose={() => setCreateOpen(false)}
          onCreated={(created) => {
            setCreateOpen(false)
            void client.invalidateQueries({ queryKey: ['projects'] })
            void client.invalidateQueries({ queryKey: ['unified-projects'] })
            if (sourceFilter !== 'ide') {
              onSourceFilterChange('ide')
            }
            onSelect(created)
          }}
        />
      ) : null}
    </section>
  )
}

interface UnifiedProjectsListProps {
  sourceFilter: SourceFilter
  items: UnifiedProjectItem[]
  warnings: Array<Record<string, unknown>>
  loading: boolean
  error: string | null
  selectedId: string | null
  multiProfileKinds: Set<string>
  onSelect: (project: UnifiedProjectItem) => void
  onContextMenu: (target: UnifiedProjectMenuTarget) => void
  onRetry: () => void
}

function UnifiedProjectsList({
  sourceFilter,
  items,
  warnings,
  loading,
  error,
  selectedId,
  multiProfileKinds,
  onSelect,
  onContextMenu,
  onRetry,
}: UnifiedProjectsListProps) {
  if (loading) {
    return (
      <p className="panel-empty" role="status">
        Загружаем проекты…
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

  return (
    <>
      {warnings.length > 0 ? (
        <div className="panel-warning" role="status">
          {warnings.map((warning, index) => (
            <p key={index}>{formatCatalogWarning(warning)}</p>
          ))}
        </div>
      ) : null}
      {items.length === 0 ? (
        <p className="panel-empty">
          {sourceFilter === 'all'
            ? 'Проектов пока нет ни в одном источнике.'
            : isHarnessSourceKind(sourceFilter)
              ? `Проектов ${SOURCE_KIND_LABELS[sourceFilter]} пока не найдено.`
              : 'Проектов пока не найдено.'}
        </p>
      ) : (
        <ul className="panel-list" role="listbox" aria-label="Проекты">
          {items.map((item) => {
            const selected = item.id === selectedId
            const sources = item.sources ?? []
            const hasIdeOnlyBinding = sources.some(
              (src) => src.binding_status === 'ide_only_until_first_message',
            )
            const dedupBadges: Array<{
              key: string
              kind: string
              label: string
            }> = []
            const seenBadges = new Set<string>()
            for (const src of sources) {
              const label = sourceBadgeLabel(src, multiProfileKinds)
              const key = `${src.source_kind}:${label}`
              if (seenBadges.has(key)) continue
              seenBadges.add(key)
              dedupBadges.push({ key, kind: src.source_kind, label })
            }
            return (
              <li key={item.id}>
                <button
                  type="button"
                  role="option"
                  aria-selected={selected}
                  className={`panel-item${selected ? ' selected' : ''}`}
                  onClick={() => onSelect(item)}
                  {...contextMenuHandlers((target) =>
                    onContextMenu({ ...target, project: item }),
                  )}
                >
                  <span className="panel-item-title">
                    <strong>{item.name}</strong>
                  </span>
                  <span className="muted" title={item.canonical_path}>
                    {basename(item.canonical_path) || item.canonical_path}
                  </span>
                  <span className="meta meta-wrap">
                    {sourceFilter === 'all' || dedupBadges.length > 1 ? (
                      dedupBadges.map((badge) => (
                        <span
                          key={badge.key}
                          className={`pill source-badge source-badge-${badge.kind}`}
                        >
                          {badge.label}
                        </span>
                      ))
                    ) : item.workspace?.git_root ||
                      item.workspace?.git_branch ? (
                      <span className="pill" aria-label="Git репозиторий">
                        Git · {item.workspace.git_branch ?? 'локальный'}
                        {item.workspace.git_dirty ? ' · правки' : ''}
                      </span>
                    ) : (
                      <span className="pill plain">Каталог</span>
                    )}
                    {hasIdeOnlyBinding ? (
                      <span className="pill plain">
                        Только в IDE до первого сообщения
                      </span>
                    ) : null}
                  </span>
                </button>
              </li>
            )
          })}
        </ul>
      )}
    </>
  )
}

interface ProjectsListProps {
  activity: SidebarActivity['projects']
  projects: Project[]
  loading: boolean
  error: string | null
  selectedId: string | null
  onSelect: (project: Project) => void
  onContextMenu: (target: ProjectMenuTarget) => void
  onRetry: () => void
}

function ProjectsList({
  activity,
  projects,
  loading,
  error,
  selectedId,
  onSelect,
  onContextMenu,
  onRetry,
}: ProjectsListProps) {
  if (loading) {
    return (
      <p className="panel-empty" role="status">
        Загружаем проекты…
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
  if (projects.length === 0) {
    return (
      <p className="panel-empty">
        Проектов пока нет. Нажмите «+ Новый», чтобы добавить рабочий каталог.
      </p>
    )
  }
  return (
    <ul className="panel-list" role="listbox" aria-label="Проекты">
      {projects.map((project) => {
        const selected = project.id === selectedId
        return (
          <li key={project.id}>
            <button
              type="button"
              role="option"
              {...assistanceZone(
                { zone: 'project', project_id: project.id },
                project.name,
              )}
              aria-selected={selected}
              className={`panel-item${selected ? ' selected' : ''}`}
              onClick={() => onSelect(project)}
              {...contextMenuHandlers((target) =>
                onContextMenu({ ...target, project }),
              )}
            >
              <span className="panel-item-title">
                <strong>{project.name}</strong>
                <ActivityIndicators
                  activity={activity?.[project.id]}
                  scope="project"
                />
              </span>
              <span className="muted" title={project.workspace.normalized_path}>
                {basename(project.workspace.normalized_path) ||
                  project.workspace.entered_path}
              </span>
              <span className="meta">
                <WorkspaceBadge project={project} />
                <span>{formatDateTime(project.created_at)}</span>
              </span>
            </button>
          </li>
        )
      })}
    </ul>
  )
}

function WorkspaceBadge({ project }: { project: Project }) {
  const { workspace } = project
  if (workspace.git_root_path) {
    return (
      <span className="pill" aria-label="Git репозиторий">
        Git · {workspace.git_default_branch ?? 'локальный'}
        {workspace.git_dirty ? ' · правки' : ''}
      </span>
    )
  }
  return <span className="pill plain">Каталог</span>
}

interface CreateProjectDialogProps {
  onClose: () => void
  onCreated: (project: Project) => void
}

function CreateProjectDialog({ onClose, onCreated }: CreateProjectDialogProps) {
  const csrf = useCsrfToken()
  const [name, setName] = useState('')
  const [workspacePath, setWorkspacePath] = useState('')
  const probe = useMutation({
    mutationFn: (path: string) => probeWorkspace(path, csrf),
  })
  const create = useMutation({
    mutationFn: () =>
      projectsApi.create(
        { name: name.trim(), workspace_path: workspacePath.trim() },
        csrf,
      ),
    onSuccess: onCreated,
  })
  const submit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    create.mutate()
  }
  const probeMatchesPath = probe.variables === workspacePath.trim()
  const probeSummary =
    probeMatchesPath && probe.data ? summariseProbe(probe.data) : null
  const probeError =
    probeMatchesPath && probe.error ? renderProjectError(probe.error) : null

  return (
    <Modal
      onClose={onClose}
      busy={create.isPending}
      labelledBy="create-project-title"
    >
      <form className="dialog" onSubmit={submit}>
        <header>
          <h3 id="create-project-title">Новый проект</h3>
          <button
            type="button"
            className="quiet"
            aria-label="Закрыть"
            onClick={onClose}
          >
            ×
          </button>
        </header>
        <label htmlFor="project-name">Название</label>
        <input
          id="project-name"
          type="text"
          autoFocus
          required
          maxLength={128}
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
        <label htmlFor="project-path">Путь к рабочему каталогу</label>
        <div className="input-row">
          <input
            id="project-path"
            type="text"
            required
            spellCheck={false}
            value={workspacePath}
            placeholder="C:\work\my-project"
            onChange={(event) => setWorkspacePath(event.target.value)}
          />
          <button
            type="button"
            className="quiet"
            disabled={probe.isPending || !workspacePath.trim()}
            onClick={() => probe.mutate(workspacePath.trim())}
          >
            {probe.isPending ? 'Проверяем…' : 'Проверить'}
          </button>
        </div>
        <p className="hint">
          Путь должен существовать на локальном NTFS-томе и быть доступным
          приложению. Сетевые диски и UNC не поддерживаются.
        </p>
        <ProbeSummary summary={probeSummary} error={probeError} />
        {create.error ? (
          <p className="error" role="alert">
            {renderProjectError(create.error)}
          </p>
        ) : null}
        <footer>
          <button type="button" className="quiet" onClick={onClose}>
            Отмена
          </button>
          <button
            type="submit"
            disabled={
              create.isPending || !name.trim() || !workspacePath.trim() || !csrf
            }
          >
            {create.isPending ? 'Создаём…' : 'Создать'}
          </button>
        </footer>
      </form>
    </Modal>
  )
}

function ProbeSummary({
  summary,
  error,
}: {
  summary: WorkspaceSummary | null
  error: string | null
}) {
  if (error) {
    return (
      <p className="error" role="alert">
        {error}
      </p>
    )
  }
  if (!summary) {
    return null
  }
  return (
    <div className="probe-summary" aria-live="polite">
      <span className="muted">Нормализованный путь</span>
      <code title={summary.normalizedPath}>{summary.normalizedPath}</code>
      {summary.isGitRepo ? (
        <>
          <span className="muted">
            Git · {summary.gitDefaultBranch ?? 'локальный'}
            {summary.gitDirty ? ' · есть правки' : ''}
          </span>
          <span className="muted">HEAD {shortHash(summary.gitHeadSha, 7)}</span>
        </>
      ) : (
        <span className="muted">Каталог без Git</span>
      )}
    </div>
  )
}

function renderProjectError(error: unknown): string {
  if (error instanceof ApiError) {
    return error.body.message
  }
  return describeError(error)
}

function EditProjectDialog({
  project: initial,
  onClose,
  onSaved,
}: {
  project: Project
  onClose: () => void
  onSaved: (project: Project) => void
}) {
  const csrf = useCsrfToken()
  const [project, setProject] = useState(initial)
  const [name, setName] = useState(initial.name)
  const save = useMutation({
    mutationFn: () =>
      projectsApi.update(
        project.id,
        { name: name.trim(), expected_version: project.version },
        csrf,
      ),
    onSuccess: onSaved,
  })
  const reload = useMutation({
    mutationFn: () => projectsApi.get(project.id),
    onSuccess: (updated) => {
      setProject(updated)
      setName(updated.name)
      save.reset()
    },
  })
  return (
    <Modal
      onClose={onClose}
      busy={save.isPending || reload.isPending}
      labelledBy="project-edit-title"
    >
      <form
        className="dialog"
        onSubmit={(event) => {
          event.preventDefault()
          if (name.trim() && !save.isPending) save.mutate()
        }}
      >
        <header>
          <h3 id="project-edit-title">Переименовать проект</h3>
          <button
            type="button"
            className="quiet"
            aria-label="Закрыть"
            onClick={onClose}
          >
            ×
          </button>
        </header>
        <label htmlFor="project-edit-name">Название</label>
        <input
          id="project-edit-name"
          required
          autoFocus
          maxLength={128}
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
        <EditorError
          error={save.error ?? reload.error}
          onReload={() => reload.mutate()}
        />
        <footer>
          <button type="button" className="quiet" onClick={onClose}>
            Отмена
          </button>
          <button disabled={!csrf || !name.trim()}>Сохранить</button>
        </footer>
      </form>
    </Modal>
  )
}
