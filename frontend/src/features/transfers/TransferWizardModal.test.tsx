import { isValidElement, type ReactElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { nativeChatsApi } from '../../api/native_chats'
import {
  transfersApi,
  type TransferActionRequest,
  type TransferJobDetail,
  type TransferJobSummary,
  type TransferPreviewResponse,
} from '../../api/transfers'
import { buildUnifiedTransferRequest } from '../projects/ProjectsPanel'
import { TransferJournalModal } from './TransferJournalModal'
import {
  REDACTION_NOT_APPLIED_ERROR,
  TransferExecutionStep,
  TransferPreviewStep,
  TransferWizardModal,
  computePendingRedactions,
  computeRedactAllPayload,
  fetchProjectSessions,
  findUnappliedRequestedRedactions,
  hasPendingRedactionChanges,
  hasPendingRootMappingChanges,
  previewHasRedactionNotApplied,
  previewHasUnverifiedCapabilityIssue,
  resolveEffectiveSource,
  type TransferPreviewStepProps,
} from './TransferWizardModal'

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

function stubFetch(status = 200, payload: unknown = {}) {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(JSON.stringify(payload), {
      status,
      headers: { 'Content-Type': 'application/json' },
    }),
  )
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

type AnyElement = ReactElement<Record<string, unknown>>

function extractText(node: ReactNode): string {
  if (typeof node === 'string' || typeof node === 'number') {
    return String(node)
  }
  if (Array.isArray(node)) {
    return node.map(extractText).join('')
  }
  if (isValidElement(node)) {
    return extractText((node as AnyElement).props.children as ReactNode)
  }
  return ''
}

function collectElements(
  node: ReactNode,
  predicate: (el: AnyElement) => boolean,
  acc: AnyElement[] = [],
): AnyElement[] {
  if (Array.isArray(node)) {
    for (const child of node) collectElements(child, predicate, acc)
    return acc
  }
  if (isValidElement(node)) {
    const el = node as AnyElement
    if (predicate(el)) acc.push(el)
    if (el.props.children !== undefined) {
      collectElements(el.props.children as ReactNode, predicate, acc)
    }
  }
  return acc
}

function findButton(tree: ReactNode, labelIncludes: string): AnyElement {
  const matches = collectElements(
    tree,
    (el) => el.type === 'button' && extractText(el).includes(labelIncludes),
  )
  expect(
    matches.length,
    `Expected button containing "${labelIncludes}"`,
  ).toBeGreaterThan(0)
  return matches[0]
}

function makeBasePreview(
  overrides: Partial<TransferPreviewResponse> = {},
): TransferPreviewResponse {
  return {
    preview_id: 'prev-1',
    checksum: 'abcdef1234567890',
    expires_at: Math.floor(Date.now() / 1000) + 600,
    operation: 'copy_chat',
    source_kind: 'opencode',
    source_profile_id: 'prof-oc',
    source_store_id: 'store-oc',
    target_kind: 'codex',
    target_profile_id: 'prof-cx',
    target_store_id: 'store-cx',
    available_modes: ['context_handoff', 'first_message_draft'],
    unavailable_modes: {
      full_import:
        'Codex не подтверждает отображение импортированной истории с исходными ролями.',
    },
    recommended_mode: 'context_handoff',
    selected_mode: null,
    mode_warnings: [
      'Полный импорт с историей недоступен для выбранного профиля Codex.',
    ],
    blocked: false,
    block_reasons: [],
    same_store: false,
    same_store_copy: false,
    requires_root_mapping: false,
    ambiguous_session_ids: [],
    distinct_source_roots: ['C:/repo/app'],
    empty_binding_only: false,
    archive_eligible: false,
    archive_block_reasons: [],
    workspace_diff: {
      same_folder: true,
      different_root: false,
      different_revision: false,
      source: {
        path: 'C:/repo/app',
        canonical_path: 'C:/repo/app',
        exists: true,
        git_branch: 'main',
        git_head_sha: '1111111aaaaaaa',
        git_dirty: false,
      },
      target: {
        path: 'C:/repo/app',
        canonical_path: 'C:/repo/app',
        exists: true,
        git_branch: 'main',
        git_head_sha: '1111111aaaaaaa',
        git_dirty: false,
      },
      warnings: [],
    },
    items: [
      {
        source_session_id: 'sess-1',
        title: 'Разбор миграции',
        target_title: 'Разбор миграции',
        source_cwd: 'C:/repo/app',
        target_cwd: 'C:/repo/app',
        source_fingerprint: 'fp-1',
        snapshot_id: 'snap-1',
        message_count: 14,
        total_chars: 4200,
        estimated_context_chars: 1800,
        truncated: false,
        child_session_ids: [],
        activity: { active: false, has_open_approval: false, known: true },
        conflicts: [],
        conflict_resolution: 'suffix',
        excluded: [],
        losses: [],
        secret_findings: [],
        context_preview_text: 'Краткий контекст задачи и принятые решения.',
      },
    ],
    ...overrides,
  }
}

function makePreviewProps(
  overrides: Partial<TransferPreviewStepProps> = {},
): TransferPreviewStepProps {
  return {
    operation: 'copy_chat',
    preview: makeBasePreview(),
    selectedMode: null,
    onSelectMode: vi.fn(),
    conflictResolutions: {},
    onChangeConflictResolution: vi.fn(),
    rootMappings: {},
    onChangeRootMapping: vi.fn(),
    selectedRedactions: {},
    onToggleFindingRedaction: vi.fn(),
    onChangeFindingReplacement: vi.fn(),
    onRedactAllSecrets: vi.fn(),
    confirmEmptyBindingOnly: false,
    onChangeConfirmEmptyBindingOnly: vi.fn(),
    onRecalculate: vi.fn(),
    onBack: vi.fn(),
    onConfirm: vi.fn(),
    recalculating: false,
    submitting: false,
    ...overrides,
  }
}

function makeBaseJob(
  overrides: Partial<TransferJobDetail> = {},
): TransferJobDetail {
  return {
    id: 'job-1',
    idempotency_key: 'idem-1',
    preview_id: 'prev-1',
    preview_checksum: 'abcdef1234567890',
    operation: 'move_chats',
    mode: 'full_import',
    source_kind: 'codex',
    source_profile_id: 'prof-cx',
    source_store_id: 'store-cx',
    target_kind: 'opencode',
    target_profile_id: 'prof-oc',
    target_store_id: 'store-oc',
    state: 'completed',
    state_version: 5,
    total_items: 2,
    verified_items: 2,
    draft_ready_items: 0,
    failed_items: 0,
    reconciliation_items: 0,
    archived_items: 0,
    cancel_requested: false,
    source_binding_hidden: false,
    created_at: 1797193200,
    updated_at: 1797193260,
    items: [
      {
        id: 'item-1',
        ordinal: 0,
        source_session_id: 'src-1',
        source_title: 'Чат 1',
        source_cwd: 'C:/repo/app',
        target_cwd: 'C:/repo/app',
        source_fingerprint: 'fp-1',
        child_session_ids: ['child-1a', 'child-1b'],
        snapshot_id: 'snap-1',
        operation_marker: 'op-1',
        mode: 'full_import',
        conflict_resolution: 'suffix',
        target_title: 'Чат 1',
        target_session_id: 'dst-1',
        target_kind: 'opencode',
        target_profile_id: 'prof-oc',
        state: 'verified',
        verification_state: 'passed',
        verification: {
          checked_via_separate_connection: true,
          expected_messages: 10,
          verified_messages: 10,
        },
        archive_state: 'none',
        attempt_count: 1,
        created_at: 1797193200,
        updated_at: 1797193250,
        open_target: {
          target_kind: 'opencode',
          target_profile_id: 'prof-oc',
          target_session_id: 'dst-1',
          target_cwd: 'C:/repo/app',
        },
      },
    ],
    ...overrides,
  }
}

describe('nativeChatsApi and transfersApi transport', () => {
  it('encodes unified catalog filters and passes AbortSignal', async () => {
    const fetchMock = stubFetch(200, { items: [], warnings: [] })
    const controller = new AbortController()

    await nativeChatsApi.listUnifiedProjects(
      { sourceFilter: 'codex', profileId: 'p 1', includeHidden: true },
      controller.signal,
    )

    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe(
      '/api/catalog/projects?source_filter=codex&profile_id=p+1&include_hidden=true',
    )
    expect(init.signal).toBe(controller.signal)
  })

  it('sends CSRF token for inspectWorkspace and transfersApi.preview/action', async () => {
    const fetchMock = stubFetch(200, makeBasePreview())
    await transfersApi.preview(
      {
        operation: 'copy_chat',
        source_kind: 'opencode',
        source_profile_id: 'prof-oc',
        target_kind: 'codex',
        target_profile_id: 'prof-cx',
        session_ids: ['sess-1'],
        redact_finding_ids: { 'sess-1': ['f-1'] },
      },
      'csrf-token-1',
    )
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/transfers/preview')
    expect(init.method).toBe('POST')
    expect(init.headers.get('X-CSRF-Token')).toBe('csrf-token-1')
    expect(JSON.parse(init.body)).toMatchObject({
      redact_finding_ids: { 'sess-1': ['f-1'] },
    })

    const actionFetch = stubFetch(200, makeBaseJob())
    await transfersApi.action(
      'job-1',
      { action: 'retry_failed', expected_version: 5 },
      'csrf-token-2',
    )
    const [actionUrl, actionInit] = actionFetch.mock.calls[0]
    expect(actionUrl).toBe('/api/transfers/job-1/actions')
    expect(actionInit.headers.get('X-CSRF-Token')).toBe('csrf-token-2')
    expect(JSON.parse(actionInit.body)).toEqual({
      action: 'retry_failed',
      expected_version: 5,
    })
  })
})

describe('TransferPreviewStep', () => {
  it('shows warning when full_import is unavailable and requires explicit mode switch without silent downgrade', () => {
    const onSelectMode = vi.fn()
    const props = makePreviewProps({
      operation: 'copy_chat',
      selectedMode: null,
      onSelectMode,
    })

    const html = renderToStaticMarkup(<TransferPreviewStep {...props} />)
    expect(html).toContain('Полный импорт с историей недоступен')
    expect(html).toContain(
      'Codex не подтверждает отображение импортированной истории',
    )
    expect(html).toContain('Переключиться на «Продолжить с контекстом»')
    expect(html).toContain('Переключиться на «Черновик первого сообщения»')

    const tree = TransferPreviewStep(props)
    const confirmBtn = findButton(tree, 'Подтвердить и запустить')
    expect(confirmBtn.props.disabled).toBe(true)

    const switchContextBtn = findButton(
      tree,
      'Переключиться на «Продолжить с контекстом»',
    )
    ;(switchContextBtn.props.onClick as () => void)()
    expect(onSelectMode).toHaveBeenCalledWith('context_handoff')

    const switchDraftBtn = findButton(
      tree,
      'Переключиться на «Черновик первого сообщения»',
    )
    ;(switchDraftBtn.props.onClick as () => void)()
    expect(onSelectMode).toHaveBeenCalledWith('first_message_draft')

    const enabledTree = TransferPreviewStep({
      ...props,
      selectedMode: 'context_handoff',
    })
    expect(
      findButton(enabledTree, 'Подтвердить и запустить').props.disabled,
    ).toBe(false)
  })

  it('displays secret findings banner and triggers preview recalculation with redact_finding_ids', async () => {
    const previewFetch = stubFetch(200, makeBasePreview())
    const previewWithSecrets = makeBasePreview({
      items: [
        {
          ...makeBasePreview().items![0],
          secret_findings: [
            {
              finding_id: 'sec-1',
              kind: 'api_key',
              masked_preview: 'sk-proj-***999',
              message_ordinal: 2,
              part_index: 0,
              start: 10,
              end: 42,
            },
          ],
        },
      ],
    })

    const onRedactAllSecrets = vi.fn(() => {
      const allIds: Record<string, string[]> = {}
      for (const item of previewWithSecrets.items ?? []) {
        const ids = (item.secret_findings ?? []).map((f) => f.finding_id)
        if (ids.length > 0) allIds[item.source_session_id] = ids
      }
      void transfersApi.preview(
        {
          operation: 'copy_chat',
          source_kind: 'opencode',
          source_profile_id: 'prof-oc',
          target_kind: 'codex',
          target_profile_id: 'prof-cx',
          session_ids: ['sess-1'],
          redact_finding_ids: allIds,
        },
        'csrf-redact',
      )
    })
    const onToggleFindingRedaction = vi.fn()

    const props = makePreviewProps({
      preview: previewWithSecrets,
      selectedMode: 'context_handoff',
      onRedactAllSecrets,
      onToggleFindingRedaction,
    })

    const html = renderToStaticMarkup(<TransferPreviewStep {...props} />)
    expect(html).toContain('Обнаружены потенциальные секреты (1)')
    expect(html).toContain('sk-proj-***999')
    expect(html).toContain('api_key')

    const tree = TransferPreviewStep(props)
    const hideAllBtn = findButton(tree, 'Скрыть все секреты')
    ;(hideAllBtn.props.onClick as () => void)()

    expect(onRedactAllSecrets).toHaveBeenCalledTimes(1)
    expect(previewFetch).toHaveBeenCalledTimes(1)
    expect(JSON.parse(previewFetch.mock.calls[0][1].body)).toMatchObject({
      redact_finding_ids: { 'sess-1': ['sec-1'] },
    })

    const checkboxes = collectElements(
      tree,
      (el) => el.type === 'input' && el.props.type === 'checkbox',
    )
    expect(checkboxes.length).toBeGreaterThan(0)
    ;(
      checkboxes[0].props.onChange as (e: {
        target: { checked: boolean }
      }) => void
    )({ target: { checked: true } })
    expect(onToggleFindingRedaction).toHaveBeenCalledWith(
      'sess-1',
      'sec-1',
      true,
    )
  })

  it('blocks confirmation when multi-root mapping is required until roots are mapped and recalculated', () => {
    const onChangeRootMapping = vi.fn()
    const onRecalculate = vi.fn()
    const multiRootPreview = makeBasePreview({
      available_modes: ['full_import', 'context_handoff'],
      unavailable_modes: {},
      requires_root_mapping: true,
      ambiguous_session_ids: ['sess-1'],
      distinct_source_roots: ['C:/repo/root-a', 'C:/repo/root-b'],
      items: [
        {
          ...makeBasePreview().items![0],
          target_cwd: null,
        },
      ],
    })

    const unmappedProps = makePreviewProps({
      preview: multiRootPreview,
      selectedMode: 'full_import',
      rootMappings: {},
      onChangeRootMapping,
      onRecalculate,
    })

    const html = renderToStaticMarkup(
      <TransferPreviewStep {...unmappedProps} />,
    )
    expect(html).toContain('Сопоставление рабочих папок (несколько корней)')
    expect(html).toContain('C:/repo/root-a')
    expect(html).toContain('C:/repo/root-b')
    expect(html).toContain('Не указана рабочая папка для 1 чат(ов)')

    const unmappedTree = TransferPreviewStep(unmappedProps)
    expect(
      findButton(unmappedTree, 'Подтвердить и запустить').props.disabled,
    ).toBe(true)
    expect(
      findButton(unmappedTree, 'Применить папки и пересчитать предпросмотр')
        .props.disabled,
    ).toBe(true)

    const rootButton = findButton(unmappedTree, 'Использовать C:/repo/root-b')
    ;(rootButton.props.onClick as () => void)()
    expect(onChangeRootMapping).toHaveBeenCalledWith('sess-1', 'C:/repo/root-b')

    const mappedTree = TransferPreviewStep({
      ...unmappedProps,
      rootMappings: { 'sess-1': 'C:/repo/root-b' },
    })
    // Confirm remains disabled until the preview is recalculated with mapped roots
    expect(
      findButton(mappedTree, 'Подтвердить и запустить').props.disabled,
    ).toBe(true)
    const applyRootsBtn = findButton(
      mappedTree,
      'Применить папки и пересчитать предпросмотр',
    )
    expect(applyRootsBtn.props.disabled).toBe(false)
    ;(applyRootsBtn.props.onClick as () => void)()
    expect(onRecalculate).toHaveBeenCalledTimes(1)
  })
})

describe('TransferExecutionStep', () => {
  it('handles partial_failure with retry_failed and opens verified targets', () => {
    const onAction = vi.fn<(payload: TransferActionRequest) => void>()
    const onOpenTarget = vi.fn()
    const job = makeBaseJob({
      state: 'partial_failure',
      state_version: 7,
      total_items: 2,
      verified_items: 1,
      failed_items: 1,
      items: [
        makeBaseJob().items![0],
        {
          ...makeBaseJob().items![0],
          id: 'item-2',
          ordinal: 1,
          source_session_id: 'src-2',
          source_title: 'Сбойный чат',
          target_session_id: null,
          open_target: null,
          state: 'failed',
          verification_state: 'failed',
          error_message: 'Таймаут записи в хранилище',
        },
      ],
    })

    const html = renderToStaticMarkup(
      <TransferExecutionStep
        job={job}
        actionPending={false}
        draftTexts={{}}
        onChangeDraftText={vi.fn()}
        onAction={onAction}
        onOpenTarget={onOpenTarget}
        onClose={vi.fn()}
      />,
    )
    expect(html).toContain('Частичная ошибка')
    expect(html).toContain('Проверено через отдельное соединение')
    expect(html).toContain('Повторить только неудачные')
    expect(html).toContain('Открыть в OpenCode')

    const tree = TransferExecutionStep({
      job,
      actionPending: false,
      draftTexts: {},
      onChangeDraftText: vi.fn(),
      onAction,
      onOpenTarget,
      onClose: vi.fn(),
    })

    ;(
      findButton(tree, 'Повторить только неудачные').props.onClick as () => void
    )()
    expect(onAction).toHaveBeenCalledWith({
      action: 'retry_failed',
      expected_version: 7,
    })

    ;(findButton(tree, 'Открыть в OpenCode').props.onClick as () => void)()
    expect(onOpenTarget).toHaveBeenCalledWith({
      kind: 'opencode',
      profileId: 'prof-oc',
      sessionId: 'dst-1',
      cwd: 'C:/repo/app',
    })
  })

  it('shows editable draft_ready textarea and sends explicit send_draft action', () => {
    const onAction = vi.fn<(payload: TransferActionRequest) => void>()
    const onChangeDraftText = vi.fn()
    const job = makeBaseJob({
      mode: 'first_message_draft',
      state: 'draft_ready',
      state_version: 3,
      total_items: 1,
      verified_items: 0,
      draft_ready_items: 1,
      items: [
        {
          ...makeBaseJob().items![0],
          id: 'item-draft',
          mode: 'first_message_draft',
          state: 'draft_ready',
          draft_text: 'Исходный текст черновика',
        },
      ],
    })

    const props = {
      job,
      actionPending: false,
      draftTexts: { 'item-draft': 'Отредактированный черновик' },
      onChangeDraftText,
      onAction,
      onClose: vi.fn(),
    }

    const html = renderToStaticMarkup(<TransferExecutionStep {...props} />)
    expect(html).toContain(
      'Сессия ожидает отправки. Нажатие «Отправить» запустит модель.',
    )
    expect(html).toContain('Отредактированный черновик')

    const tree = TransferExecutionStep(props)
    const textareas = collectElements(tree, (el) => el.type === 'textarea')
    expect(textareas).toHaveLength(1)
    ;(
      textareas[0].props.onChange as (e: { target: { value: string } }) => void
    )({ target: { value: 'Новый текст' } })
    expect(onChangeDraftText).toHaveBeenCalledWith('item-draft', 'Новый текст')

    ;(findButton(tree, 'Отправить').props.onClick as () => void)()
    expect(onAction).toHaveBeenCalledWith({
      action: 'send_draft',
      expected_version: 3,
      item_id: 'item-draft',
      draft_text: 'Отредактированный черновик',
    })
  })

  it('lists exact originals and child sessions for awaiting_archive_confirmation and triggers confirm_archive', () => {
    const onAction = vi.fn<(payload: TransferActionRequest) => void>()
    const job = makeBaseJob({
      state: 'awaiting_archive_confirmation',
      state_version: 9,
      items: [
        {
          ...makeBaseJob().items![0],
          source_session_id: 'thread-main-42',
          source_title: 'Основной диалог',
          child_session_ids: ['branch-a', 'branch-b'],
        },
      ],
    })

    const props = {
      job,
      actionPending: false,
      draftTexts: {},
      onChangeDraftText: vi.fn(),
      onAction,
      onClose: vi.fn(),
    }

    const html = renderToStaticMarkup(<TransferExecutionStep {...props} />)
    expect(html).toContain('Подтверждение архивирования оригиналов')
    expect(html).toContain('Основной диалог')
    expect(html).toContain('thread-main-42')
    expect(html).toContain('branch-a')
    expect(html).toContain('branch-b')

    const tree = TransferExecutionStep(props)
    ;(
      findButton(tree, 'Подтвердить архивирование оригиналов').props
        .onClick as () => void
    )()
    expect(onAction).toHaveBeenCalledWith({
      action: 'confirm_archive',
      expected_version: 9,
    })
  })

  it('shows named archived/failed lists and triggers restore_originals when archived', () => {
    const onAction = vi.fn<(payload: TransferActionRequest) => void>()
    const job = makeBaseJob({
      state: 'partial_failure',
      state_version: 11,
      archived_items: 1,
      items: [
        {
          ...makeBaseJob().items![0],
          id: 'it-arch',
          source_session_id: 'src-arch',
          source_title: 'Архивированный чат',
          archive_state: 'archived',
        },
        {
          ...makeBaseJob().items![0],
          id: 'it-fail',
          source_session_id: 'src-fail',
          source_title: 'Чат с ошибкой архива',
          archive_state: 'archive_failed',
          error_message: 'Появилось новое сообщение',
        },
      ],
    })

    const props = {
      job,
      actionPending: false,
      draftTexts: {},
      onChangeDraftText: vi.fn(),
      onAction,
      onClose: vi.fn(),
    }

    const html = renderToStaticMarkup(<TransferExecutionStep {...props} />)
    expect(html).toContain('Частичная ошибка архивирования оригиналов')
    expect(html).toContain('Архивированный чат')
    expect(html).toContain('Чат с ошибкой архива')
    expect(html).toContain('Восстановить оригиналы')

    const tree = TransferExecutionStep(props)
    ;(findButton(tree, 'Восстановить оригиналы').props.onClick as () => void)()
    expect(onAction).toHaveBeenCalledWith({
      action: 'restore_originals',
      expected_version: 11,
    })
  })

  it('never displays archive confirmation or Все копии проверены for context_handoff / first_message_draft and separates IDE snapshot vs model state', () => {
    const contextJob = makeBaseJob({
      operation: 'move_chat',
      mode: 'context_handoff',
      state: 'awaiting_archive_confirmation',
      items: [
        {
          ...makeBaseJob().items![0],
          mode: 'context_handoff',
          snapshot_id: 'snap-ctx-1',
        },
      ],
    })
    const contextHtml = renderToStaticMarkup(
      <TransferExecutionStep
        job={contextJob}
        actionPending={false}
        draftTexts={{}}
        onChangeDraftText={vi.fn()}
        onAction={vi.fn()}
        onClose={vi.fn()}
      />,
    )
    expect(contextHtml).not.toContain('Все копии проверены')
    expect(contextHtml).not.toContain('Подтвердить архивирование оригиналов')
    expect(contextHtml).toContain('Сохранено в Agents IDE:')
    expect(contextHtml).toContain('snap-ctx-1')
    expect(contextHtml).toContain('Доступно модели:')
    expect(contextHtml).toContain('переданный пакет контекста')

    const draftJob = makeBaseJob({
      operation: 'continue_in',
      mode: 'first_message_draft',
      state: 'draft_ready',
      items: [
        {
          ...makeBaseJob().items![0],
          mode: 'first_message_draft',
          state: 'draft_ready',
          snapshot_id: 'snap-draft-1',
          draft_text: 'Контекст для первого сообщения',
        },
      ],
    })
    const draftHtml = renderToStaticMarkup(
      <TransferExecutionStep
        job={draftJob}
        actionPending={false}
        draftTexts={{}}
        onChangeDraftText={vi.fn()}
        onAction={vi.fn()}
        onClose={vi.fn()}
      />,
    )
    expect(draftHtml).not.toContain('Все копии проверены')
    expect(draftHtml).not.toContain('Подтвердить архивирование оригиналов')
    expect(draftHtml).toContain('Сохранено в Agents IDE:')
    expect(draftHtml).toContain('snap-draft-1')
    expect(draftHtml).toContain('ожидает нажатия «Отправить»')
  })
})

describe('Defect regressions: redaction lock, continue_in, capability probe, project session selection', () => {
  it('locks launch immediately when secret redaction is checked, recalculates with new preview_id, and preserves redactions cumulatively across recalculations', async () => {
    const finding1 = {
      finding_id: 'sec-1',
      kind: 'openai_api_key',
      masked_preview: 'sk-****...1111',
      message_ordinal: 0,
      part_index: 0,
      start: 5,
      end: 35,
    }
    const finding2 = {
      finding_id: 'sec-2',
      kind: 'github_token',
      masked_preview: 'ghp_****...2222',
      message_ordinal: 1,
      part_index: 0,
      start: 8,
      end: 38,
    }
    const preview1 = makeBasePreview({
      preview_id: 'prev-1',
      available_modes: ['full_import', 'context_handoff'],
      unavailable_modes: {},
      items: [
        {
          ...makeBasePreview().items![0],
          secret_findings: [finding1, finding2],
        },
      ],
    })

    // Step A: user checks finding1 -> pending diverges from applied -> launch MUST be disabled
    const draftsAfterFirstCheck = {
      'sess-1': {
        'sec-1': { enabled: true, replacementText: '[СКРЫТО]' },
      },
    }
    const pending1 = computePendingRedactions(
      {},
      {},
      draftsAfterFirstCheck,
      preview1,
    )
    expect(pending1.findingIds).toEqual({ 'sess-1': ['sec-1'] })
    expect(
      hasPendingRedactionChanges(
        {},
        {},
        pending1.findingIds,
        pending1.customRedactions,
      ),
    ).toBe(true)

    const lockedProps = makePreviewProps({
      preview: preview1,
      selectedMode: 'full_import',
      selectedRedactions: draftsAfterFirstCheck,
      hasUnappliedRedactions: true,
    })
    const lockedHtml = renderToStaticMarkup(
      <TransferPreviewStep {...lockedProps} />,
    )
    expect(lockedHtml).toContain(
      'Настройки маскировки секретов изменены. Нажмите «Пересчитать предпросмотр» перед запуском, чтобы не отправить исходный текст.',
    )
    const lockedTree = TransferPreviewStep(lockedProps)
    expect(
      findButton(lockedTree, 'Подтвердить и запустить').props.disabled,
    ).toBe(true)

    // Step B: user recalculates -> sends redact_finding_ids -> applied matches pending -> launch re-enabled with prev-2
    const preview2 = makeBasePreview({
      preview_id: 'prev-2',
      available_modes: ['full_import', 'context_handoff'],
      unavailable_modes: {},
      items: [
        {
          ...makeBasePreview().items![0],
          secret_findings: [finding2],
        },
      ],
    })
    const fetchMock = stubFetch(200, preview2)
    await transfersApi.preview(
      {
        operation: 'copy_chat',
        source_kind: 'opencode',
        source_profile_id: 'prof-oc',
        target_kind: 'codex',
        target_profile_id: 'prof-cx',
        session_ids: ['sess-1'],
        redact_finding_ids: pending1.findingIds,
      },
      'csrf-1',
    )
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toMatchObject({
      redact_finding_ids: { 'sess-1': ['sec-1'] },
    })

    const appliedFindingIds1 = pending1.findingIds
    const appliedCustom1 = pending1.customRedactions
    expect(
      hasPendingRedactionChanges(
        appliedFindingIds1,
        appliedCustom1,
        appliedFindingIds1,
        appliedCustom1,
      ),
    ).toBe(false)

    const unlockedTree = TransferPreviewStep(
      makePreviewProps({
        preview: preview2,
        selectedMode: 'full_import',
        hasUnappliedRedactions: false,
      }),
    )
    expect(
      findButton(unlockedTree, 'Подтвердить и запустить').props.disabled,
    ).toBe(false)

    // Step C: second recalculation checking finding2 MUST preserve finding1 cumulatively!
    const draftsAfterSecondCheck = {
      'sess-1': {
        'sec-2': { enabled: true, replacementText: '[СКРЫТО]' },
      },
    }
    const pending2 = computePendingRedactions(
      appliedFindingIds1,
      appliedCustom1,
      draftsAfterSecondCheck,
      preview2,
    )
    expect(pending2.findingIds).toEqual({ 'sess-1': ['sec-1', 'sec-2'] })
    expect(
      hasPendingRedactionChanges(
        appliedFindingIds1,
        appliedCustom1,
        pending2.findingIds,
        pending2.customRedactions,
      ),
    ).toBe(true)

    // Root mapping changes also lock launch until recalculated
    expect(
      hasPendingRootMappingChanges(
        { 'sess-1': 'C:/repo/a' },
        { 'sess-1': 'C:/repo/b' },
      ),
    ).toBe(true)
    const rootLockedTree = TransferPreviewStep(
      makePreviewProps({
        preview: preview2,
        selectedMode: 'full_import',
        hasUnappliedRootMappings: true,
      }),
    )
    expect(
      findButton(rootLockedTree, 'Подтвердить и запустить').props.disabled,
    ).toBe(true)
  })

  it('switches move_chat + context_handoff to continue_in and blocks launch until preview is continue_in', () => {
    const movePreview = makeBasePreview({
      operation: 'move_chat',
    })
    const staleMoveTree = TransferPreviewStep(
      makePreviewProps({
        operation: 'move_chat',
        preview: movePreview,
        selectedMode: 'context_handoff',
      }),
    )
    expect(
      findButton(staleMoveTree, 'Подтвердить и запустить').props.disabled,
    ).toBe(true)

    const continuePreview = makeBasePreview({
      operation: 'continue_in',
    })
    const continueProps = makePreviewProps({
      operation: 'continue_in',
      preview: continuePreview,
      selectedMode: 'context_handoff',
    })
    const continueHtml = renderToStaticMarkup(
      <TransferPreviewStep {...continueProps} />,
    )
    expect(continueHtml).toContain(
      'Режим «Продолжить в…»: исходный чат останется активным, архивирование недоступно.',
    )
    const continueTree = TransferPreviewStep(continueProps)
    expect(
      findButton(continueTree, 'Подтвердить и запустить').props.disabled,
    ).toBe(false)
  })

  it('shows Проверить возможности переноса when profile is unverified/blocked and invokes probe callback', async () => {
    const blockedPreview = makeBasePreview({
      blocked: true,
      available_modes: [],
      block_reasons: [
        'full_import:target_import_with_roles_not_verified:unverified',
      ],
    })
    expect(previewHasUnverifiedCapabilityIssue(blockedPreview)).toBe(true)

    const probeFetch = stubFetch(200, {
      status: 'ok',
      transport: 'codex_app_server',
      capabilities: {},
      transfer_capabilities: { context_handoff: 'verified' },
      transfer_verified_at: 1765600000,
    })
    const onProbeCapabilities = vi.fn(() => {
      void transfersApi.probeCapabilities('prof-cx', 'csrf-probe')
    })
    const props = makePreviewProps({
      preview: blockedPreview,
      selectedMode: null,
      onProbeCapabilities,
    })
    const html = renderToStaticMarkup(<TransferPreviewStep {...props} />)
    expect(html).toContain('Проверить возможности переноса')

    const tree = TransferPreviewStep(props)
    ;(
      findButton(tree, 'Проверить возможности переноса').props
        .onClick as () => void
    )()
    expect(onProbeCapabilities).toHaveBeenCalledTimes(1)
    expect(probeFetch).toHaveBeenCalledTimes(1)
    expect(probeFetch.mock.calls[0][0]).toBe(
      '/api/harness_profiles/prof-cx/capabilities/transfer_probe',
    )
  })

  it('fetches paginated active main sessions for copy_project / move_project and renders checkboxes without selectedSessionIds', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            items: [
              {
                external_session_id: 'nat-1',
                source_kind: 'codex',
                store_id: 's1',
                title: 'Основной чат 1',
                session_kind: 'main',
                archived: false,
              },
              {
                external_session_id: 'nat-branch',
                source_kind: 'codex',
                store_id: 's1',
                title: 'Ветка',
                session_kind: 'branch',
                archived: false,
              },
            ],
            has_more: true,
            next_cursor: 'cur-2',
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            items: [
              {
                external_session_id: 'nat-2',
                source_kind: 'codex',
                store_id: 's1',
                title: 'Основной чат 2',
                session_kind: 'main',
                archived: false,
              },
              {
                external_session_id: 'nat-arch',
                source_kind: 'codex',
                store_id: 's1',
                title: 'Архивный чат',
                session_kind: 'main',
                archived: true,
              },
            ],
            has_more: false,
            next_cursor: null,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      )
    vi.stubGlobal('fetch', fetchMock)

    const sessions = await fetchProjectSessions(
      'codex',
      'prof-cx',
      'proj-1',
      'C:/repo/app',
    )
    expect(sessions).toEqual([
      { id: 'nat-1', title: 'Основной чат 1' },
      { id: 'nat-2', title: 'Основной чат 2' },
    ])
    expect(fetchMock).toHaveBeenCalledTimes(2)

    const client = new QueryClient()
    client.setQueryData(
      ['transfer-project-sessions', 'ide', '', 'proj-ide-1', 'C:/repo/app'],
      [
        { id: 'chat-a', title: 'Диалог Альфа' },
        { id: 'chat-b', title: 'Диалог Бета' },
      ],
    )
    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <TransferWizardModal
          open
          onClose={vi.fn()}
          initialOperation="move_project"
          sourceKind="ide"
          sourceProjectId="proj-ide-1"
          sourceCwd="C:/repo/app"
          harnesses={[]}
        />
      </QueryClientProvider>,
    )
    expect(html).toContain('Выбрано чатов: 2 из 2')
    expect(html).toContain('Выбрать все')
    expect(html).toContain('Снять все')
    expect(html).toContain('Диалог Альфа')
    expect(html).toContain('Диалог Бета')
    expect(html).toContain('Перенести только привязку к папке (без чатов)')
  })

  it('Defect A: sequential redaction of 2 secrets (default + custom) sends cumulative payloads and locks launch if any requested finding stays unredacted', async () => {
    const finding1 = {
      finding_id: 'sec-1',
      kind: 'openai_api_key',
      masked_preview: 'sk-first****cdef',
      message_ordinal: 0,
      part_index: 0,
      start: 5,
      end: 37,
    }
    const finding2 = {
      finding_id: 'sec-2',
      kind: 'github_token',
      masked_preview: 'ghp_sec****3456',
      message_ordinal: 0,
      part_index: 0,
      start: 42,
      end: 82,
    }
    const preview1 = makeBasePreview({
      preview_id: 'prev-seq-1',
      available_modes: ['full_import', 'context_handoff'],
      unavailable_modes: {},
      items: [
        {
          ...makeBasePreview().items![0],
          secret_findings: [finding1, finding2],
        },
      ],
    })

    // Step 1: check secret #1 -> recalculate
    const pending1 = computePendingRedactions(
      {},
      {},
      { 'sess-1': { 'sec-1': { enabled: true, replacementText: '[СКРЫТО]' } } },
      preview1,
    )
    expect(pending1.findingIds).toEqual({ 'sess-1': ['sec-1'] })
    expect(pending1.customRedactions).toEqual({})

    // Preview after first redaction: only finding2 remains -> verification passes
    const preview2 = makeBasePreview({
      preview_id: 'prev-seq-2',
      available_modes: ['full_import', 'context_handoff'],
      unavailable_modes: {},
      items: [
        {
          ...makeBasePreview().items![0],
          secret_findings: [finding2],
        },
      ],
    })
    const checkAfter1 = findUnappliedRequestedRedactions(
      preview2,
      pending1.findingIds,
      pending1.customRedactions,
    )
    expect(checkAfter1.failed).toBe(false)

    // Step 2: click «Скрыть все секреты» for secret #2 -> MUST send BOTH finding IDs cumulatively!
    const redactAllPayload = computeRedactAllPayload(
      preview2,
      pending1.findingIds,
      pending1.customRedactions,
      pending1.findingIds,
      pending1.customRedactions,
    )
    expect(redactAllPayload.findingIds).toEqual({
      'sess-1': ['sec-1', 'sec-2'],
    })

    const preview3Clean = makeBasePreview({
      preview_id: 'prev-seq-3',
      available_modes: ['full_import', 'context_handoff'],
      unavailable_modes: {},
      items: [
        {
          ...makeBasePreview().items![0],
          secret_findings: [],
        },
      ],
    })
    const fetchMock = stubFetch(200, preview3Clean)
    await transfersApi.preview(
      {
        operation: 'copy_chat',
        source_kind: 'ide',
        source_profile_id: null,
        target_kind: 'ide',
        target_profile_id: null,
        session_ids: ['sess-1'],
        redact_finding_ids: redactAllPayload.findingIds,
      },
      'csrf-seq',
    )
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toMatchObject({
      redact_finding_ids: { 'sess-1': ['sec-1', 'sec-2'] },
    })
    expect(
      findUnappliedRequestedRedactions(
        preview3Clean,
        redactAllPayload.findingIds,
        redactAllPayload.customRedactions,
      ).failed,
    ).toBe(false)

    // Defense-in-depth #1: backend returns preview where requested finding2 is STILL unredacted!
    const staleBackendPreview = makeBasePreview({
      preview_id: 'prev-buggy',
      available_modes: ['full_import', 'context_handoff'],
      unavailable_modes: {},
      blocked: false,
      block_reasons: [],
      items: [
        {
          ...makeBasePreview().items![0],
          secret_findings: [finding2],
        },
      ],
    })
    const failedCheck = findUnappliedRequestedRedactions(
      staleBackendPreview,
      redactAllPayload.findingIds,
      redactAllPayload.customRedactions,
    )
    expect(failedCheck.failed).toBe(true)
    expect(failedCheck.unredactedBySession).toEqual({ 'sess-1': ['sec-2'] })

    const failedProps = makePreviewProps({
      preview: staleBackendPreview,
      selectedMode: 'full_import',
      redactionApplyFailed: failedCheck.failed,
      hasUnappliedRedactions: false,
    })
    const failedHtml = renderToStaticMarkup(
      <TransferPreviewStep {...failedProps} />,
    )
    expect(failedHtml).toContain(REDACTION_NOT_APPLIED_ERROR)
    const failedTree = TransferPreviewStep(failedProps)
    expect(
      findButton(failedTree, 'Подтвердить и запустить').props.disabled,
    ).toBe(true)

    // Defense-in-depth #2: backend returns redaction_not_applied:* in block_reasons
    const blockedRedactionPreview = makeBasePreview({
      preview_id: 'prev-blocked-redact',
      available_modes: ['full_import'],
      unavailable_modes: {},
      blocked: true,
      block_reasons: ['redaction_not_applied:sess-1:sec-2'],
      items: [
        {
          ...makeBasePreview().items![0],
          secret_findings: [],
        },
      ],
    })
    expect(previewHasRedactionNotApplied(blockedRedactionPreview)).toBe(true)
    expect(
      findUnappliedRequestedRedactions(blockedRedactionPreview, {}, {}).failed,
    ).toBe(true)
    const blockedProps = makePreviewProps({
      preview: blockedRedactionPreview,
      selectedMode: 'full_import',
    })
    expect(
      renderToStaticMarkup(<TransferPreviewStep {...blockedProps} />),
    ).toContain(REDACTION_NOT_APPLIED_ERROR)
    expect(
      findButton(TransferPreviewStep(blockedProps), 'Подтвердить и запустить')
        .props.disabled,
    ).toBe(true)

    // Custom replacement text of different length for secret #1 -> recalculate ->
    // check or «Скрыть все секреты» for secret #2 -> preserves BOTH cumulatively!
    const customPending1 = computePendingRedactions(
      {},
      {},
      {
        'sess-1': {
          'sec-1': {
            enabled: true,
            replacementText: 'CUSTOM_DIFFERENT_LENGTH_MASK_TOKEN',
          },
        },
      },
      preview1,
    )
    expect(customPending1.findingIds).toEqual({})
    expect(customPending1.customRedactions['sess-1']).toEqual([
      {
        finding_id: 'sec-1',
        message_ordinal: 0,
        part_index: 0,
        start: 5,
        end: 37,
        replacement_text: 'CUSTOM_DIFFERENT_LENGTH_MASK_TOKEN',
      },
    ])

    // Path A: checking «Скрыть» on secret #2 preserves custom redaction #1
    const customPlusCheck2 = computePendingRedactions(
      customPending1.findingIds,
      customPending1.customRedactions,
      {
        'sess-1': {
          'sec-2': { enabled: true, replacementText: '[СКРЫТО]' },
        },
      },
      preview2,
    )
    expect(customPlusCheck2.findingIds).toEqual({ 'sess-1': ['sec-2'] })
    expect(customPlusCheck2.customRedactions).toEqual(
      customPending1.customRedactions,
    )

    // Path B: clicking «Скрыть все секреты» for secret #2 preserves custom redaction #1
    const customPlusAll2 = computeRedactAllPayload(
      preview2,
      customPending1.findingIds,
      customPending1.customRedactions,
      customPending1.findingIds,
      customPending1.customRedactions,
    )
    expect(customPlusAll2.findingIds).toEqual({ 'sess-1': ['sec-2'] })
    expect(customPlusAll2.customRedactions).toEqual(
      customPending1.customRedactions,
    )
  })

  it('Defect E: move_project in Все mode uses OpenCode per-source projectId (never local IDE id) for sessions and preview with partial selection', async () => {
    const sharedFolder = 'C:/repo/shared-folder'
    const unifiedProject = {
      id: 'unified-shared',
      name: 'Shared Folder',
      canonical_path: sharedFolder,
      local_project_id: 'local-ide-1',
      roots: [sharedFolder],
      sources: [
        {
          source_kind: 'ide' as const,
          profile_id: null,
          profile_name: null,
          store_id: 'ide-local',
          binding_status: 'active' as const,
        },
        {
          source_kind: 'opencode' as const,
          profile_id: 'prof-oc',
          profile_name: 'OpenCode Local',
          store_id: 'store-oc',
          external_project_id: 'oc-proj-42',
          binding_id: 'bind-oc-42',
          binding_status: 'active' as const,
        },
      ],
      workspace: {
        entered_path: sharedFolder,
        canonical_path: sharedFolder,
        exists: true,
      },
    }

    // 1. ProjectsPanel request builder in «Все» mode passes sourceProjectId: null
    //    and attaches per-source projectId/bindingId/cwd on every availableSource
    const allRequest = buildUnifiedTransferRequest(
      unifiedProject,
      'move_project',
      'all',
      null,
    )
    expect(allRequest.sourceKind).toBe('all')
    expect(allRequest.sourceProjectId).toBeNull()
    expect(allRequest.availableSources).toEqual([
      {
        sourceKind: 'ide',
        profileId: null,
        label: 'Agents IDE',
        projectId: 'local-ide-1',
        bindingId: null,
        cwd: sharedFolder,
      },
      {
        sourceKind: 'opencode',
        profileId: 'prof-oc',
        label: 'OpenCode Local (OpenCode)',
        projectId: 'oc-proj-42',
        bindingId: 'bind-oc-42',
        cwd: sharedFolder,
      },
    ])

    // Single-source opencode filter must also NEVER leak local_project_id
    const ocRequest = buildUnifiedTransferRequest(
      unifiedProject,
      'move_project',
      'opencode',
      'prof-oc',
    )
    expect(ocRequest.sourceKind).toBe('opencode')
    expect(ocRequest.sourceProjectId).toBe('oc-proj-42')

    // 2. Selecting OpenCode in TransferWizardModal resolves projectId='oc-proj-42'
    //    even if a legacy caller passed sourceProjectId='local-ide-1'
    const resolvedOc = resolveEffectiveSource({
      sourceKind: 'all',
      sourceProfileId: null,
      sourceProjectId: 'local-ide-1',
      sourceCwd: sharedFolder,
      availableSources: allRequest.availableSources ?? [],
      selectedSourceKey: 'opencode:prof-oc',
    })
    expect(resolvedOc.kind).toBe('opencode')
    expect(resolvedOc.profileId).toBe('prof-oc')
    expect(resolvedOc.projectId).toBe('oc-proj-42')
    expect(resolvedOc.bindingId).toBe('bind-oc-42')

    // And if an external option has no projectId, it MUST NOT fall back to local IDE projectId
    const resolvedOcWithoutId = resolveEffectiveSource({
      sourceKind: 'all',
      sourceProfileId: null,
      sourceProjectId: 'local-ide-1',
      sourceCwd: sharedFolder,
      availableSources: [
        {
          sourceKind: 'opencode',
          profileId: 'prof-oc',
          label: 'OpenCode Local',
          projectId: null,
        },
      ],
      selectedSourceKey: 'opencode:prof-oc',
    })
    expect(resolvedOcWithoutId.projectId).toBeNull()

    // 3. fetchProjectSessions calls nativeChatsApi.listProfileSessions with projectId='oc-proj-42'
    const listSpy = vi.spyOn(nativeChatsApi, 'listProfileSessions')
    const fetchMock = vi.fn().mockImplementation((input: string) => {
      const url = new URL(input, 'http://localhost')
      if (url.pathname === '/api/harness_profiles/prof-oc/sessions') {
        const pid = url.searchParams.get('project_id')
        const items =
          pid === 'oc-proj-42'
            ? [
                {
                  external_session_id: 'oc-chat-1',
                  source_kind: 'opencode',
                  store_id: 'store-oc',
                  title: 'OpenCode чат 1',
                  session_kind: 'main',
                  archived: false,
                },
                {
                  external_session_id: 'oc-chat-2',
                  source_kind: 'opencode',
                  store_id: 'store-oc',
                  title: 'OpenCode чат 2',
                  session_kind: 'main',
                  archived: false,
                },
              ]
            : []
        return Promise.resolve(
          new Response(JSON.stringify({ items, has_more: false }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          }),
        )
      }
      return Promise.resolve(
        new Response(JSON.stringify(makeBasePreview()), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      )
    })
    vi.stubGlobal('fetch', fetchMock)

    const sessions = await fetchProjectSessions(
      resolvedOc.kind!,
      resolvedOc.profileId,
      resolvedOc.projectId,
      resolvedOc.cwd,
    )
    expect(listSpy).toHaveBeenCalledWith(
      'prof-oc',
      expect.objectContaining({
        projectId: 'oc-proj-42',
        cwd: sharedFolder,
      }),
      undefined,
    )
    expect(sessions).toEqual([
      { id: 'oc-chat-1', title: 'OpenCode чат 1' },
      { id: 'oc-chat-2', title: 'OpenCode чат 2' },
    ])

    // 4. Preview call sends source_project_id='oc-proj-42' (NEVER 'local-ide-1') and partial session_ids
    await transfersApi.preview(
      {
        operation: 'move_project',
        source_kind: resolvedOc.kind!,
        source_profile_id: resolvedOc.profileId,
        source_project_id: resolvedOc.projectId,
        source_cwd: resolvedOc.cwd,
        session_ids: ['oc-chat-1'],
        target_kind: 'ide',
        target_profile_id: null,
        target_workspace_path: sharedFolder,
      },
      'csrf-oc-move',
    )
    const previewCall = fetchMock.mock.calls.find(
      ([url]) => url === '/api/transfers/preview',
    )
    expect(previewCall).toBeDefined()
    expect(JSON.parse(previewCall![1].body as string)).toMatchObject({
      operation: 'move_project',
      source_kind: 'opencode',
      source_profile_id: 'prof-oc',
      source_project_id: 'oc-proj-42',
      session_ids: ['oc-chat-1'],
    })

    // 5. TransferWizardModal renders OpenCode chats under the per-source projectId query key
    const client = new QueryClient()
    client.setQueryData(
      [
        'transfer-project-sessions',
        'opencode',
        'prof-oc',
        'oc-proj-42',
        sharedFolder,
      ],
      sessions,
    )
    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <TransferWizardModal
          open
          onClose={vi.fn()}
          initialOperation="move_project"
          sourceKind="all"
          sourceProjectId={null}
          sourceCwd={sharedFolder}
          availableSources={[
            {
              sourceKind: 'opencode',
              profileId: 'prof-oc',
              label: 'OpenCode Local (OpenCode)',
              projectId: 'oc-proj-42',
              bindingId: 'bind-oc-42',
              cwd: sharedFolder,
            },
          ]}
          harnesses={[]}
        />
      </QueryClientProvider>,
    )
    expect(html).toContain('Выбрано чатов: 2 из 2')
    expect(html).toContain('OpenCode чат 1')
    expect(html).toContain('OpenCode чат 2')
  })
})

describe('TransferWizardModal and TransferJournalModal SSR rendering', () => {
  it('renders TransferWizardModal directly on Step 3 when existingJobId is supplied', () => {
    const client = new QueryClient()
    const job = makeBaseJob({ state: 'archived', archived_items: 1 })
    client.setQueryData(['transfer', job.id], job)

    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <TransferWizardModal
          open
          onClose={vi.fn()}
          initialOperation="move_chats"
          sourceKind="codex"
          sourceProfileId="prof-cx"
          harnesses={[]}
          existingJobId={job.id}
        />
      </QueryClientProvider>,
    )

    expect(html).toContain('Шаг 3 из 3')
    expect(html).toContain('Оригиналы архивированы')
    expect(html).toContain('Восстановить оригиналы')
  })

  it('renders TransferJournalModal with cached transfer summaries', () => {
    const client = new QueryClient()
    const summary: TransferJobSummary = {
      id: 'job-journal-1',
      operation: 'copy_project',
      mode: 'full_import',
      source_kind: 'codex',
      target_kind: 'opencode',
      source_store_id: 's1',
      target_store_id: 's2',
      state: 'completed',
      state_version: 2,
      total_items: 5,
      verified_items: 5,
      created_at: 1797193200,
      updated_at: 1797193260,
    }
    client.setQueryData(['transfers', 'list', ''], [summary])

    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <TransferJournalModal open onClose={vi.fn()} onSelectJob={vi.fn()} />
      </QueryClientProvider>,
    )

    expect(html).toContain('Журнал переносов')
    expect(html).toContain('Копировать проект')
    expect(html).toContain('Codex → OpenCode')
    expect(html).toContain('Проверено: 5/5')
    expect(html).toContain('Открыть в мастере')
  })
})

describe('Antigravity CLI and Antigravity App transfers', () => {
  it('IDE -> Antigravity CLI uses continue_in / first_message_draft without silent downgrade or archive UI, locks 2 sequential secret redactions, and opens Antigravity target', async () => {
    const finding1 = {
      finding_id: 'agy-sec-1',
      kind: 'openai_api_key',
      masked_preview: 'sk-agy****1111',
      message_ordinal: 0,
      part_index: 0,
      start: 4,
      end: 36,
    }
    const finding2 = {
      finding_id: 'agy-sec-2',
      kind: 'github_token',
      masked_preview: 'ghp_agy****2222',
      message_ordinal: 1,
      part_index: 0,
      start: 6,
      end: 44,
    }

    // 1. copy_chat targeting Antigravity CLI must NOT silently downgrade when full_import is unavailable
    const copyPreview = makeBasePreview({
      preview_id: 'prev-agy-copy-1',
      operation: 'copy_chat',
      source_kind: 'ide',
      source_profile_id: null,
      source_store_id: 'ide-local',
      target_kind: 'antigravity',
      target_profile_id: 'prof-agy-cli',
      target_store_id: 'antigravity:cli-1',
      available_modes: ['first_message_draft'],
      unavailable_modes: {
        full_import:
          'Antigravity CLI не поддерживает импорт полной истории с исходными ролями.',
        context_handoff:
          'Antigravity CLI поддерживает только явный черновик первого сообщения.',
      },
      recommended_mode: 'first_message_draft',
      selected_mode: null,
      archive_eligible: false,
      items: [
        {
          ...makeBasePreview().items![0],
          source_session_id: 'ide-chat-1',
          secret_findings: [finding1, finding2],
        },
      ],
    })
    const copyHtml = renderToStaticMarkup(
      <TransferPreviewStep
        {...makePreviewProps({
          operation: 'copy_chat',
          preview: copyPreview,
          selectedMode: null,
        })}
      />,
    )
    expect(copyHtml).toContain('Agents IDE → Antigravity')
    expect(copyHtml).toContain('Полный импорт с историей недоступен')
    expect(copyHtml).toContain('Переключиться на «Черновик первого сообщения»')
    expect(
      findButton(
        TransferPreviewStep(
          makePreviewProps({
            operation: 'copy_chat',
            preview: copyPreview,
            selectedMode: null,
          }),
        ),
        'Подтвердить и запустить',
      ).props.disabled,
    ).toBe(true)

    // 2. continue_in / first_message_draft clearly states IDE keeps full history while Antigravity gets draft
    const continuePreview1 = makeBasePreview({
      ...copyPreview,
      preview_id: 'prev-agy-cont-1',
      operation: 'continue_in',
      selected_mode: 'first_message_draft',
    })
    const continueHtml = renderToStaticMarkup(
      <TransferPreviewStep
        {...makePreviewProps({
          operation: 'continue_in',
          preview: continuePreview1,
          selectedMode: 'first_message_draft',
        })}
      />,
    )
    expect(continueHtml).toContain('Полная история остаётся в Agents IDE')
    expect(continueHtml).toContain('в Antigravity передаётся только')
    expect(continueHtml).toContain('черновик первого сообщения с контекстом')
    expect(continueHtml).toContain('Обнаружены потенциальные секреты (2)')

    // 3. Sequential redaction #1 locks launch until recalculated, then redaction #2 accumulates cumulatively
    const pending1 = computePendingRedactions(
      {},
      {},
      {
        'ide-chat-1': {
          'agy-sec-1': { enabled: true, replacementText: '[СКРЫТО]' },
        },
      },
      continuePreview1,
    )
    expect(pending1.findingIds).toEqual({ 'ide-chat-1': ['agy-sec-1'] })
    expect(
      hasPendingRedactionChanges(
        {},
        {},
        pending1.findingIds,
        pending1.customRedactions,
      ),
    ).toBe(true)
    expect(
      findButton(
        TransferPreviewStep(
          makePreviewProps({
            operation: 'continue_in',
            preview: continuePreview1,
            selectedMode: 'first_message_draft',
            hasUnappliedRedactions: true,
          }),
        ),
        'Подтвердить и запустить',
      ).props.disabled,
    ).toBe(true)

    const continuePreview2 = makeBasePreview({
      ...continuePreview1,
      preview_id: 'prev-agy-cont-2',
      items: [
        {
          ...continuePreview1.items![0],
          secret_findings: [finding2],
        },
      ],
    })
    expect(
      findUnappliedRequestedRedactions(
        continuePreview2,
        pending1.findingIds,
        pending1.customRedactions,
      ).failed,
    ).toBe(false)

    const pending2 = computeRedactAllPayload(
      continuePreview2,
      pending1.findingIds,
      pending1.customRedactions,
      pending1.findingIds,
      pending1.customRedactions,
    )
    expect(pending2.findingIds).toEqual({
      'ide-chat-1': ['agy-sec-1', 'agy-sec-2'],
    })

    const continuePreviewClean = makeBasePreview({
      ...continuePreview1,
      preview_id: 'prev-agy-cont-3',
      items: [
        {
          ...continuePreview1.items![0],
          secret_findings: [],
        },
      ],
    })
    expect(
      findUnappliedRequestedRedactions(
        continuePreviewClean,
        pending2.findingIds,
        pending2.customRedactions,
      ).failed,
    ).toBe(false)
    expect(
      findButton(
        TransferPreviewStep(
          makePreviewProps({
            operation: 'continue_in',
            preview: continuePreviewClean,
            selectedMode: 'first_message_draft',
            hasUnappliedRedactions: false,
          }),
        ),
        'Подтвердить и запустить',
      ).props.disabled,
    ).toBe(false)

    // 4. Step 3 execution: saved IDE history snapshot, NO archive UI, and Открыть в Antigravity works
    const onOpenTarget = vi.fn()
    const agyJob = makeBaseJob({
      operation: 'continue_in',
      mode: 'first_message_draft',
      source_kind: 'ide',
      source_profile_id: null,
      target_kind: 'antigravity',
      target_profile_id: 'prof-agy-cli',
      state: 'completed',
      total_items: 1,
      verified_items: 1,
      items: [
        {
          ...makeBaseJob().items![0],
          id: 'item-agy-1',
          mode: 'first_message_draft',
          target_kind: 'antigravity',
          target_profile_id: 'prof-agy-cli',
          target_session_id: 'agy_sess_0001',
          snapshot_id: 'snap-agy-ide-1',
          state: 'verified',
          open_target: {
            target_kind: 'antigravity',
            target_profile_id: 'prof-agy-cli',
            target_session_id: 'agy_sess_0001',
            target_cwd: 'C:/repo/app',
          },
        },
      ],
    })
    const execHtml = renderToStaticMarkup(
      <TransferExecutionStep
        job={agyJob}
        actionPending={false}
        draftTexts={{}}
        onChangeDraftText={vi.fn()}
        onAction={vi.fn()}
        onOpenTarget={onOpenTarget}
        onClose={vi.fn()}
      />,
    )
    expect(execHtml).toContain('Сохранено в Agents IDE:')
    expect(execHtml).toContain('snap-agy-ide-1')
    expect(execHtml).toContain('Открыть в Antigravity')
    expect(execHtml).not.toContain('Подтвердить архивирование оригиналов')
    expect(execHtml).not.toContain('Все копии проверены')

    const execTree = TransferExecutionStep({
      job: agyJob,
      actionPending: false,
      draftTexts: {},
      onChangeDraftText: vi.fn(),
      onAction: vi.fn(),
      onOpenTarget,
      onClose: vi.fn(),
    })
    ;(
      findButton(execTree, 'Открыть в Antigravity').props.onClick as () => void
    )()
    expect(onOpenTarget).toHaveBeenCalledWith({
      kind: 'antigravity',
      profileId: 'prof-agy-cli',
      sessionId: 'agy_sess_0001',
      cwd: 'C:/repo/app',
    })
  })

  it('Antigravity App -> IDE displays limited_export warning and blocks move_chat', () => {
    const appMovePreview = makeBasePreview({
      preview_id: 'prev-agy-app-1',
      operation: 'move_chat',
      source_kind: 'antigravity',
      source_profile_id: 'prof-agy-app',
      source_store_id: 'antigravity:app-1',
      target_kind: 'ide',
      target_profile_id: null,
      target_store_id: 'ide-local',
      available_modes: ['full_import', 'context_handoff'],
      unavailable_modes: {},
      recommended_mode: 'full_import',
      selected_mode: 'full_import',
      limited_export: true,
      warnings: [
        'limited_export: Antigravity App stores conversation steps in binary Protobuf; full transcript export is unavailable.',
      ],
      blocked: false,
      block_reasons: [],
      archive_eligible: false,
      archive_block_reasons: ['limited_export:app-conv-1'],
    })

    const props = makePreviewProps({
      operation: 'move_chat',
      preview: appMovePreview,
      selectedMode: 'full_import',
    })
    const html = renderToStaticMarkup(<TransferPreviewStep {...props} />)
    expect(html).toContain('Antigravity → Agents IDE')
    expect(html).toContain('Ограниченный экспорт истории (limited_export)')
    expect(html).toContain('Antigravity App stores conversation steps')
    expect(html).toContain('Архивирование оригиналов заблокировано')

    // Even if preview.blocked were false, move_chat MUST remain disabled when limited_export or archive_eligible === false
    const tree = TransferPreviewStep(props)
    expect(findButton(tree, 'Подтвердить и запустить').props.disabled).toBe(
      true,
    )

    // Also verify buildUnifiedTransferRequest preserves Antigravity per-source external_project_id & binding_id in Все mode
    const sharedDir = 'C:/repo/agy-shared'
    const allReq = buildUnifiedTransferRequest(
      {
        id: 'unified-agy',
        name: 'Agy Shared',
        canonical_path: sharedDir,
        local_project_id: 'ide-local-1',
        sources: [
          {
            source_kind: 'ide',
            profile_id: null,
            profile_name: null,
            store_id: 'ide-local',
            binding_status: 'active',
          },
          {
            source_kind: 'antigravity',
            profile_id: 'prof-agy-cli',
            profile_name: 'Antigravity CLI',
            store_id: 'antigravity:cli-1',
            external_project_id: 'agy-proj-9',
            binding_id: 'bind-agy-9',
            binding_status: 'ide_only_until_first_message',
          },
        ],
        workspace: {
          entered_path: sharedDir,
          canonical_path: sharedDir,
          exists: true,
        },
      },
      'copy_project',
      'all',
      null,
    )
    expect(allReq.sourceKind).toBe('all')
    expect(allReq.availableSources).toContainEqual({
      sourceKind: 'antigravity',
      profileId: 'prof-agy-cli',
      label: 'Antigravity CLI (Antigravity)',
      projectId: 'agy-proj-9',
      bindingId: 'bind-agy-9',
      cwd: sharedDir,
    })
  })
})
