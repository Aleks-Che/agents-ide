import { isValidElement, type ReactElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import {
  QueryClient,
  QueryClientProvider,
  QueryObserver,
} from '@tanstack/react-query'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  listNativeTurns,
  nativeChatsApi,
  nativeTurnPollQueryOptions,
  nativeTurnsQueryOptions,
  resolveNativeTurnPermission,
  selectEffectiveNativeTurn,
  selectRecoveredNativeTurn,
  upsertNativeTurn,
  type NativeTurnRecord,
  type ResolveNativePermissionRequest,
  type UnifiedProjectItem,
} from '../../api/native_chats'
import type { HarnessProfile } from '../../api/settings'
import {
  NativeChatView,
  NativeTurnStatus,
  type NativeTurnStatusProps,
} from './ChatView'
import {
  CreateUnifiedChatDialog,
  type NativeSelectedSession,
} from './ChatsPanel'

type AnyElement = ReactElement<Record<string, unknown>>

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

function createTestQueryClient(): QueryClient {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  })
  client.setQueryData(['session'], { csrf_token: 'test-csrf' })
  return client
}

function makeTurnRecord(
  overrides: Partial<NativeTurnRecord> = {},
): NativeTurnRecord {
  return {
    turn_id: 'turn-42',
    profile_id: 'prof-agy-cli',
    store_id: 'store-agy',
    source_kind: 'antigravity',
    session_id: 'sess-77',
    status: 'waiting_permission',
    assistant_text: null,
    events: [],
    pending_permissions: [
      {
        request_id: 'req-perm-1',
        session_id: 'sess-77',
        turn_id: 'turn-42',
        tool_call: {
          title: 'Run command: npm test',
          description: 'Выполнить модульные тесты проекта',
        },
        options: [
          {
            optionId: 'opt-allow-once',
            name: 'Разрешить один раз',
            kind: 'allow_once',
          },
          {
            optionId: 'opt-reject-once',
            name: 'Отклонить',
            kind: 'reject_once',
          },
        ],
        created_at: 1765692000,
      },
    ],
    created_at: 1765692000,
    updated_at: 1765692005,
    ...overrides,
  }
}

function makeHarnessProfile(
  overrides: Partial<HarnessProfile> = {},
): HarnessProfile {
  return {
    id: 'prof-1',
    name: 'Antigravity Profile',
    harness_kind: 'antigravity',
    executable_path: 'C:/tools/agy.exe',
    settings: { client_variant: 'cli' },
    catalog_models: [],
    catalog_fetched_at: null,
    catalog_ttl_seconds: 3600,
    last_test_at: null,
    last_test_status: null,
    archived: false,
    version: 1,
    created_at: '2026-12-14T06:00:00Z',
    updated_at: '2026-12-14T06:00:00Z',
    ...overrides,
  }
}

function makeNativeSession(
  overrides: Partial<NativeSelectedSession> = {},
): NativeSelectedSession {
  return {
    sourceKind: 'antigravity',
    profileId: 'prof-agy-cli',
    profileName: 'Antigravity CLI',
    sessionId: 'sess-77',
    externalProjectId: 'proj-ext-1',
    title: 'Native CLI Chat',
    cwd: 'C:/repo/shared',
    archived: false,
    sessionKind: 'main',
    metadata: { client_variant: 'cli' },
    provenance: null,
    ...overrides,
  }
}

describe('listNativeTurns API wrapper', () => {
  it('fetches GET /api/harness_profiles/{profile_id}/sessions/{session_id}/turns with AbortSignal', async () => {
    const turns = [makeTurnRecord()]
    const fetchMock = stubFetch(200, turns)
    const controller = new AbortController()

    const result = await listNativeTurns('prof/1', 'sess 2', controller.signal)

    expect(result).toEqual(turns)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/harness_profiles/prof%2F1/sessions/sess%202/turns')
    expect(init.method).toBeUndefined()
    expect(init.signal).toBe(controller.signal)
  })
})

describe('resolveNativeTurnPermission API wrapper', () => {
  it('posts to /api/harness_profiles/.../permissions/{request_id} with CSRF token and AbortSignal', async () => {
    const updated = makeTurnRecord({
      status: 'running',
      pending_permissions: [],
    })
    const fetchMock = stubFetch(200, updated)
    const controller = new AbortController()

    const result = await resolveNativeTurnPermission(
      'prof/1',
      'sess 2',
      'turn:3',
      'req#4',
      { option_id: 'opt-allow-once' },
      'csrf-perm-token',
      controller.signal,
    )

    expect(result).toEqual(updated)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe(
      '/api/harness_profiles/prof%2F1/sessions/sess%202/turns/turn%3A3/permissions/req%234',
    )
    expect(init.method).toBe('POST')
    expect(init.signal).toBe(controller.signal)
    expect(init.headers.get('X-CSRF-Token')).toBe('csrf-perm-token')
    expect(JSON.parse(init.body)).toEqual({ option_id: 'opt-allow-once' })
  })
})

describe('NativeTurnStatus interactive permission approval & permission_denied', () => {
  it('keeps polling controls active for waiting_permission and stops for completed/permission_denied', () => {
    const waitingHtml = renderToStaticMarkup(
      <NativeTurnStatus
        turn={makeTurnRecord({ status: 'waiting_permission' })}
        sessionId="sess-77"
        csrf="csrf-123"
        onCheckStatus={vi.fn()}
        onResolvePermission={vi.fn()}
      />,
    )
    expect(waitingHtml).toContain('Проверить статус')
    expect(waitingHtml).toContain(
      'Ожидает подтверждения разрешения инструмента',
    )

    const completedHtml = renderToStaticMarkup(
      <NativeTurnStatus
        turn={makeTurnRecord({
          status: 'completed',
          pending_permissions: [],
        })}
        sessionId="sess-77"
        csrf="csrf-123"
        onCheckStatus={vi.fn()}
        onResolvePermission={vi.fn()}
      />,
    )
    expect(completedHtml).not.toContain('Проверить статус')
    expect(completedHtml).toContain('Ответ получен')
  })

  it('renders pending permission card and invokes resolveNativeTurnPermission with exact args on approve/reject', async () => {
    const turn = makeTurnRecord()
    const resolveSpy = vi
      .spyOn(nativeChatsApi, 'resolveNativeTurnPermission')
      .mockResolvedValue(
        makeTurnRecord({ status: 'running', pending_permissions: [] }),
      )

    const props: NativeTurnStatusProps = {
      turn,
      sessionId: 'sess-77',
      csrf: 'csrf-123',
      onResolvePermission: (
        requestId: string,
        body: ResolveNativePermissionRequest,
      ) => {
        void nativeChatsApi.resolveNativeTurnPermission(
          turn.profile_id,
          turn.session_id,
          turn.turn_id,
          requestId,
          body,
          'csrf-123',
        )
      },
    }

    const html = renderToStaticMarkup(<NativeTurnStatus {...props} />)
    expect(html).toContain('role="region"')
    expect(html).toContain('aria-label="Запрос разрешения инструмента"')
    expect(html).toContain('Run command: npm test')
    expect(html).toContain('Выполнить модульные тесты проекта')
    expect(html).toContain('sess-77')
    expect(html).toContain('req-perm-1')
    expect(html).toContain('Разрешить один раз')
    expect(html).toContain('Отклонить')

    const tree = NativeTurnStatus(props)
    const allowBtn = findButton(tree, 'Разрешить один раз')
    expect(allowBtn.props.disabled).toBe(false)
    ;(allowBtn.props.onClick as () => void)()

    expect(resolveSpy).toHaveBeenCalledWith(
      'prof-agy-cli',
      'sess-77',
      'turn-42',
      'req-perm-1',
      { option_id: 'opt-allow-once' },
      'csrf-123',
    )

    const rejectBtn = findButton(tree, 'Отклонить')
    ;(rejectBtn.props.onClick as () => void)()

    expect(resolveSpy).toHaveBeenLastCalledWith(
      'prof-agy-cli',
      'sess-77',
      'turn-42',
      'req-perm-1',
      { option_id: 'opt-reject-once' },
      'csrf-123',
    )
  })

  it('renders fallback Разрешить / Отклонить buttons when options are omitted, disables during submit, and preserves prompt on error', () => {
    const turn = makeTurnRecord({
      pending_permissions: [
        {
          request_id: 'req-fallback-1',
          session_id: 'sess-77',
          turn_id: 'turn-42',
          tool_call: { title: 'Edit README.md' },
          options: [],
        },
      ],
    })
    const onResolve = vi.fn()

    const tree = NativeTurnStatus({
      turn,
      sessionId: 'sess-77',
      csrf: 'csrf-123',
      onResolvePermission: onResolve,
    })
    ;(findButton(tree, 'Разрешить').props.onClick as () => void)()
    expect(onResolve).toHaveBeenCalledWith('req-fallback-1', {
      decision: 'allow',
    })
    ;(findButton(tree, 'Отклонить').props.onClick as () => void)()
    expect(onResolve).toHaveBeenLastCalledWith('req-fallback-1', {
      decision: 'deny',
    })

    const submittingTree = NativeTurnStatus({
      turn,
      sessionId: 'sess-77',
      csrf: 'csrf-123',
      submittingRequestId: 'req-fallback-1',
      onResolvePermission: onResolve,
    })
    const disabledButtons = collectElements(
      submittingTree,
      (el) => el.type === 'button',
    )
    expect(disabledButtons.length).toBe(2)
    expect(disabledButtons.every((btn) => btn.props.disabled === true)).toBe(
      true,
    )

    const errorHtml = renderToStaticMarkup(
      <NativeTurnStatus
        turn={turn}
        sessionId="sess-77"
        csrf="csrf-123"
        permissionError={{
          requestId: 'req-fallback-1',
          message: 'Сетевая ошибка при отправке решения',
        }}
        onResolvePermission={onResolve}
      />,
    )
    expect(errorHtml).toContain('role="alert"')
    expect(errorHtml).toContain('Сетевая ошибка при отправке решения')
    expect(errorHtml).toContain('Edit README.md')
    expect(errorHtml).toContain('req-fallback-1')
  })

  it('renders a role="alert" banner (not normal completion) when turn status is permission_denied', () => {
    const deniedTurn = makeTurnRecord({
      status: 'permission_denied',
      pending_permissions: [],
      events: [
        {
          type: 'permission.denied',
          turn_id: 'turn-42',
          session_id: 'sess-77',
          request_id: 'req-denied-9',
          tool_call: { title: 'Delete build folder' },
          reason: 'interactive_permission_unavailable',
          option_id: 'opt-reject-once',
        },
      ],
    })

    const html = renderToStaticMarkup(
      <NativeTurnStatus
        turn={deniedTurn}
        sessionId="sess-77"
        csrf="csrf-123"
        onResolvePermission={vi.fn()}
      />,
    )

    expect(html).toContain('role="alert"')
    expect(html).toContain('Запрос разрешения инструмента отклонён')
    expect(html).toContain('интерактивное подтверждение было недоступно')
    expect(html).toContain('Delete build folder')
    expect(html).toContain('req-denied-9')
    expect(html).toContain('interactive_permission_unavailable')
    expect(html).not.toContain('Ответ получен')
    expect(html).not.toContain('role="status"')
  })
})

describe('CreateUnifiedChatDialog (Defect #6: skip all Antigravity App profiles)', () => {
  it('skips Antigravity App profiles even when ls_address is configured while keeping Antigravity CLI selectable', () => {
    const client = createTestQueryClient()
    const appWithLs = makeHarnessProfile({
      id: 'agy-app-ls',
      name: 'Antigravity App with LS',
      executable_path: null,
      settings: {
        client_variant: 'app',
        ls_address: 'http://127.0.0.1:41900',
      },
    })
    const appReadOnly = makeHarnessProfile({
      id: 'agy-app-ro',
      name: 'Antigravity App ReadOnly',
      executable_path: null,
      settings: {
        client_variant: 'app',
      },
    })
    const cliProfile = makeHarnessProfile({
      id: 'agy-cli-1',
      name: 'Antigravity CLI Main',
      settings: {
        client_variant: 'cli',
      },
    })
    const unifiedProject: UnifiedProjectItem = {
      id: 'uproj-1',
      name: 'Shared Repo',
      canonical_path: 'C:/repo/shared',
      local_project_id: 'local-1',
      workspace: {
        entered_path: 'C:/repo/shared',
        canonical_path: 'C:/repo/shared',
        exists: true,
      },
      sources: [
        {
          source_kind: 'antigravity',
          store_id: 'store-agy-app',
          profile_id: 'agy-app-ls',
          profile_name: 'Antigravity App with LS',
          external_project_id: 'ext-app-1',
        },
        {
          source_kind: 'antigravity',
          store_id: 'store-agy-cli',
          profile_id: 'agy-cli-1',
          profile_name: 'Antigravity CLI Main',
          external_project_id: 'ext-cli-1',
        },
      ],
    }

    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <CreateUnifiedChatDialog
          sourceFilter="antigravity"
          selectedProfileId="agy-app-ls"
          unifiedProject={unifiedProject}
          harnesses={[appWithLs, appReadOnly, cliProfile]}
          onClose={vi.fn()}
          onCreatedIde={vi.fn()}
          onCreatedNative={vi.fn()}
        />
      </QueryClientProvider>,
    )

    expect(html).toContain(
      '<option value="antigravity:agy-cli-1" selected="">Antigravity CLI Main (Antigravity)</option>',
    )
    expect(html).not.toContain('value="antigravity:agy-app-ls"')
    expect(html).not.toContain('value="antigravity:agy-app-ro"')
    expect(html).toContain(
      'Профили Antigravity App не поддерживают создание пустых диалогов',
    )
    expect(html).toContain('Antigravity App with LS')
    expect(html).toContain('Antigravity App ReadOnly')
  })
})

describe('NativeChatView turn recovery across reload, reopen, and session switching', () => {
  it('recovers active or pending-permission turns and ignores old completed turns or foreign sessions', () => {
    const oldCompleted = makeTurnRecord({
      turn_id: 'turn-old',
      status: 'completed',
      pending_permissions: [],
    })
    const foreignWaiting = makeTurnRecord({
      turn_id: 'turn-foreign',
      profile_id: 'prof-other',
      session_id: 'sess-other',
      status: 'waiting_permission',
    })
    const activeWaiting = makeTurnRecord({
      turn_id: 'turn-active',
      status: 'waiting_permission',
    })

    expect(
      selectRecoveredNativeTurn([oldCompleted], 'prof-agy-cli', 'sess-77'),
    ).toBeNull()
    expect(
      selectRecoveredNativeTurn([foreignWaiting], 'prof-agy-cli', 'sess-77'),
    ).toBeNull()
    expect(
      selectRecoveredNativeTurn(
        [foreignWaiting, activeWaiting, oldCompleted],
        'prof-agy-cli',
        'sess-77',
      ),
    ).toEqual(activeWaiting)

    // When local state already resolved the same turn to completed, do not revert to stale waiting_permission
    const resolvedLocal = makeTurnRecord({
      turn_id: 'turn-active',
      status: 'completed',
      pending_permissions: [],
    })
    expect(selectEffectiveNativeTurn(resolvedLocal, activeWaiting)).toEqual(
      resolvedLocal,
    )
    // After reload (no local state), recovered turn becomes effective immediately
    expect(selectEffectiveNativeTurn(null, activeWaiting)).toEqual(
      activeWaiting,
    )
  })

  it('restores waiting_permission card on mount and remount (reload/reopen), resumes polling, and resolves permission', async () => {
    const sessionA = makeNativeSession()
    const waitingTurn = makeTurnRecord()
    const runningTurn = makeTurnRecord({
      status: 'running',
      pending_permissions: [],
    })
    const completedTurn = makeTurnRecord({
      status: 'completed',
      assistant_text: 'Тесты успешно пройдены.',
      pending_permissions: [],
    })

    const listSpy = vi
      .spyOn(nativeChatsApi, 'listNativeTurns')
      .mockResolvedValue([waitingTurn])
    const getTurnSpy = vi
      .spyOn(nativeChatsApi, 'getTurn')
      .mockResolvedValue(waitingTurn)
    const resolveSpy = vi
      .spyOn(nativeChatsApi, 'resolveNativeTurnPermission')
      .mockResolvedValue(runningTurn)

    // 1. Initial mount & fetch via the exact query options used by NativeChatView
    const firstClient = createTestQueryClient()
    const turnsOpts = nativeTurnsQueryOptions(
      sessionA.profileId,
      sessionA.sessionId,
    )
    expect(turnsOpts.queryKey).toEqual([
      'native_turns',
      sessionA.profileId,
      sessionA.sessionId,
    ])
    expect(turnsOpts.staleTime).toBe(0)
    expect(turnsOpts.refetchOnMount).toBe('always')

    const firstTurnsObserver = new QueryObserver(firstClient, turnsOpts)
    const firstUnsubscribe = firstTurnsObserver.subscribe(() => {})
    await firstTurnsObserver.refetch()
    expect(listSpy).toHaveBeenCalledTimes(1)
    expect(listSpy.mock.calls[0]?.[0]).toBe(sessionA.profileId)
    expect(listSpy.mock.calls[0]?.[1]).toBe(sessionA.sessionId)
    expect(listSpy.mock.calls[0]?.[2]).toBeInstanceOf(AbortSignal)

    const htmlFirstMount = renderToStaticMarkup(
      <QueryClientProvider client={firstClient}>
        <NativeChatView
          session={sessionA}
          draftText=""
          onDraftChange={vi.fn()}
        />
      </QueryClientProvider>,
    )
    expect(htmlFirstMount).toContain(
      'aria-label="Запрос разрешения инструмента"',
    )
    expect(htmlFirstMount).toContain('Run command: npm test')
    expect(htmlFirstMount).toContain('Разрешить один раз')
    expect(htmlFirstMount).toContain('Отклонить')

    // Simulate unmount / page reload with a brand-new QueryClient (no local React state)
    firstUnsubscribe()
    firstClient.clear()

    // 2. Remount / reopen chat: listNativeTurns is fetched again and restores the card + resumes polling
    const reloadedClient = createTestQueryClient()
    const remountTurnsObserver = new QueryObserver(reloadedClient, turnsOpts)
    const remountUnsub = remountTurnsObserver.subscribe(() => {})
    await remountTurnsObserver.refetch()
    expect(listSpy).toHaveBeenCalledTimes(2)

    const recovered = selectRecoveredNativeTurn(
      reloadedClient.getQueryData<NativeTurnRecord[]>([
        'native_turns',
        sessionA.profileId,
        sessionA.sessionId,
      ]),
      sessionA.profileId,
      sessionA.sessionId,
    )
    expect(recovered).toEqual(waitingTurn)

    const pollOpts = nativeTurnPollQueryOptions(
      sessionA.profileId,
      sessionA.sessionId,
      recovered,
    )
    expect(pollOpts.enabled).toBe(true)
    const pollObserver = new QueryObserver(reloadedClient, pollOpts)
    const pollUnsub = pollObserver.subscribe(() => {})
    await pollObserver.refetch()
    expect(getTurnSpy).toHaveBeenCalledWith(
      sessionA.profileId,
      sessionA.sessionId,
      waitingTurn.turn_id,
      expect.any(AbortSignal),
    )

    const htmlAfterReload = renderToStaticMarkup(
      <QueryClientProvider client={reloadedClient}>
        <NativeChatView
          session={sessionA}
          draftText=""
          onDraftChange={vi.fn()}
        />
      </QueryClientProvider>,
    )
    expect(htmlAfterReload).toContain(
      'aria-label="Запрос разрешения инструмента"',
    )
    expect(htmlAfterReload).toContain('Run command: npm test')
    expect(htmlAfterReload).toContain('Проверить статус')

    // 3. Approve the recovered permission request -> caches update and subsequent poll completes
    const resolved = await nativeChatsApi.resolveNativeTurnPermission(
      sessionA.profileId,
      sessionA.sessionId,
      waitingTurn.turn_id,
      'req-perm-1',
      { option_id: 'opt-allow-once' },
      'test-csrf',
    )
    expect(resolveSpy).toHaveBeenCalledTimes(1)
    reloadedClient.setQueryData(
      ['native-turn', sessionA.profileId, sessionA.sessionId, resolved.turn_id],
      resolved,
    )
    reloadedClient.setQueryData<NativeTurnRecord[]>(
      ['native_turns', sessionA.profileId, sessionA.sessionId],
      (prev) => upsertNativeTurn(prev, resolved),
    )

    const htmlAfterApprove = renderToStaticMarkup(
      <QueryClientProvider client={reloadedClient}>
        <NativeChatView
          session={sessionA}
          draftText=""
          onDraftChange={vi.fn()}
        />
      </QueryClientProvider>,
    )
    expect(htmlAfterApprove).not.toContain(
      'aria-label="Запрос разрешения инструмента"',
    )
    expect(htmlAfterApprove).toContain('Агент формирует ответ…')

    // Subsequent poll transitions to completed -> polling stops
    getTurnSpy.mockResolvedValueOnce(completedTurn)
    await pollObserver.refetch()
    const pollQuery = reloadedClient
      .getQueryCache()
      .find({ queryKey: pollOpts.queryKey })
    expect(pollQuery).toBeDefined()
    const nextInterval =
      typeof pollOpts.refetchInterval === 'function'
        ? pollOpts.refetchInterval(pollQuery as never)
        : pollOpts.refetchInterval
    expect(nextInterval).toBe(false)

    pollUnsub()
    remountUnsub()
    reloadedClient.clear()
  })

  it('does not leak a recovered turn from session A into session B when switching sessions and aborts cancelled fetches', async () => {
    const sessionA = makeNativeSession({
      profileId: 'prof-a',
      sessionId: 'sess-a',
      title: 'Session A',
    })
    const sessionB = makeNativeSession({
      profileId: 'prof-b',
      sessionId: 'sess-b',
      title: 'Session B',
    })
    const waitingTurnA = makeTurnRecord({
      turn_id: 'turn-a',
      profile_id: 'prof-a',
      session_id: 'sess-a',
      status: 'waiting_permission',
    })
    const completedTurnB = makeTurnRecord({
      turn_id: 'turn-b',
      profile_id: 'prof-b',
      session_id: 'sess-b',
      status: 'completed',
      pending_permissions: [],
    })

    const client = createTestQueryClient()
    client.setQueryData(
      ['native_turns', sessionA.profileId, sessionA.sessionId],
      [waitingTurnA],
    )
    client.setQueryData(
      [
        'native-turn',
        sessionA.profileId,
        sessionA.sessionId,
        waitingTurnA.turn_id,
      ],
      waitingTurnA,
    )
    client.setQueryData(
      ['native_turns', sessionB.profileId, sessionB.sessionId],
      [completedTurnB],
    )

    const htmlA = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <NativeChatView
          session={sessionA}
          draftText=""
          onDraftChange={vi.fn()}
        />
      </QueryClientProvider>,
    )
    expect(htmlA).toContain('aria-label="Запрос разрешения инструмента"')
    expect(htmlA).toContain('Run command: npm test')

    const htmlB = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <NativeChatView
          session={sessionB}
          draftText=""
          onDraftChange={vi.fn()}
        />
      </QueryClientProvider>,
    )
    expect(htmlB).not.toContain('aria-label="Запрос разрешения инструмента"')
    expect(htmlB).not.toContain('Run command: npm test')
    expect(htmlB).not.toContain('Ответ получен')

    // Verify AbortSignal is wired through QueryClient cancellation when switching sessions
    let capturedSignal: AbortSignal | undefined
    vi.spyOn(nativeChatsApi, 'listNativeTurns').mockImplementation(
      (_profileId, _sessionId, signal) =>
        new Promise((_resolve, reject) => {
          capturedSignal = signal
          signal?.addEventListener('abort', () =>
            reject(new DOMException('Aborted', 'AbortError')),
          )
        }),
    )

    const inFlight = client
      .fetchQuery(
        nativeTurnsQueryOptions(sessionA.profileId, sessionA.sessionId),
      )
      .catch(() => null)
    await client.cancelQueries({
      queryKey: ['native_turns', sessionA.profileId, sessionA.sessionId],
    })
    await inFlight
    expect(capturedSignal?.aborted).toBe(true)
    client.clear()
  })
})
