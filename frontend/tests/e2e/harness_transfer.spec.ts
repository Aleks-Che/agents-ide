import { execFileSync } from 'node:child_process'
import path from 'node:path'
import { test, expect, pair, workspace, api } from './support'

const CODEX_PROFILE = {
  id: 'prof-codex-1',
  name: 'Codex Work',
  harness_kind: 'codex',
  executable_path: 'codex',
  args: [],
  env: {},
  default_model: 'gpt-5-codex',
  archived: false,
  version: 1,
  created_at: '2026-12-13T10:00:00Z',
  updated_at: '2026-12-13T10:00:00Z',
}

const OPENCODE_PROFILE = {
  id: 'prof-opencode-1',
  name: 'OpenCode Local',
  harness_kind: 'opencode',
  executable_path: 'opencode',
  args: [],
  env: {},
  default_model: 'claude-sonnet-4',
  archived: false,
  version: 1,
  created_at: '2026-12-13T10:00:00Z',
  updated_at: '2026-12-13T10:00:00Z',
}

test('source switcher deduplicates folders in Все mode, shows badges, multi-select, and opens native chat with provenance', async ({
  page,
}) => {
  await pair(page)
  const sharedDir = workspace()
  const localProject = await api(page, 'POST', '/projects', {
    name: 'Shared Workspace',
    workspace_path: sharedDir,
  })
  const localChat = await api(
    page,
    'POST',
    `/projects/${localProject.id}/chats`,
    {
      title: 'Локальный IDE чат',
    },
  )

  await page.route('**/api/harness_profiles*', async (route) => {
    const url = new URL(route.request().url())
    if (
      url.pathname === '/api/harness_profiles' &&
      route.request().method() === 'GET'
    ) {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify([CODEX_PROFILE, OPENCODE_PROFILE]),
      })
    }
    return route.fallback()
  })

  await page.route('**/api/catalog/projects*', async (route) => {
    const url = new URL(route.request().url())
    const filter = url.searchParams.get('source_filter') ?? 'all'
    if (filter === 'all') {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'unified-shared-1',
              name: 'Shared Workspace',
              canonical_path: sharedDir,
              local_project_id: localProject.id,
              roots: [sharedDir],
              sources: [
                {
                  source_kind: 'ide',
                  profile_id: null,
                  profile_name: null,
                  store_id: 'ide-local',
                  binding_status: 'active',
                },
                {
                  source_kind: 'codex',
                  profile_id: CODEX_PROFILE.id,
                  profile_name: CODEX_PROFILE.name,
                  store_id: 'store-codex-1',
                  binding_status: 'active',
                },
                {
                  source_kind: 'opencode',
                  profile_id: OPENCODE_PROFILE.id,
                  profile_name: OPENCODE_PROFILE.name,
                  store_id: 'store-opencode-1',
                  binding_status: 'active',
                },
              ],
              workspace: {
                entered_path: sharedDir,
                canonical_path: sharedDir,
                exists: true,
                git_branch: 'main',
                git_dirty: false,
              },
            },
            {
              id: 'unified-pending-2',
              name: 'Pending Folder',
              canonical_path: `${sharedDir}\\nested`,
              local_project_id: null,
              roots: [`${sharedDir}\\nested`],
              sources: [
                {
                  source_kind: 'codex',
                  profile_id: CODEX_PROFILE.id,
                  profile_name: CODEX_PROFILE.name,
                  store_id: 'store-codex-1',
                  binding_status: 'ide_only_until_first_message',
                },
              ],
              workspace: {
                entered_path: `${sharedDir}\\nested`,
                canonical_path: `${sharedDir}\\nested`,
                exists: true,
              },
            },
          ],
          warnings: [
            {
              profile_name: 'Codex Offline',
              message:
                'Профиль временно недоступен, показаны кэшированные данные.',
            },
          ],
        }),
      })
    }
    if (filter === 'codex') {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'codex-proj-1',
              name: 'Shared Workspace',
              canonical_path: sharedDir,
              local_project_id: localProject.id,
              sources: [
                {
                  source_kind: 'codex',
                  profile_id: CODEX_PROFILE.id,
                  profile_name: CODEX_PROFILE.name,
                  store_id: 'store-codex-1',
                  external_project_id: 'cx-proj-1',
                  binding_status: 'active',
                },
              ],
              workspace: {
                entered_path: sharedDir,
                canonical_path: sharedDir,
                exists: true,
              },
            },
          ],
          warnings: [],
        }),
      })
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ items: [], warnings: [] }),
    })
  })

  await page.route('**/api/catalog/sessions*', async (route) => {
    const url = new URL(route.request().url())
    const sessionKind = url.searchParams.get('session_kind')
    const archived = url.searchParams.get('archived') === 'true'
    if (archived) {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              external_session_id: 'oc-arch-1',
              source_kind: 'opencode',
              profile_id: OPENCODE_PROFILE.id,
              profile_name: OPENCODE_PROFILE.name,
              store_id: 'store-opencode-1',
              title: 'Архивный диалог OpenCode',
              cwd: sharedDir,
              session_kind: 'main',
              archived: true,
              updated_at: 1765600000,
            },
          ],
          has_more: false,
          warnings: [],
        }),
      })
    }
    if (sessionKind === 'branch') {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              external_session_id: 'oc-branch-1',
              source_kind: 'opencode',
              profile_id: OPENCODE_PROFILE.id,
              profile_name: OPENCODE_PROFILE.name,
              store_id: 'store-opencode-1',
              title: 'Дочерняя ветка OpenCode',
              cwd: sharedDir,
              session_kind: 'branch',
              archived: false,
              updated_at: 1765600100,
            },
          ],
          has_more: false,
          warnings: [],
        }),
      })
    }
    if (sessionKind === 'service') {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ items: [], has_more: false, warnings: [] }),
      })
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        items: [
          {
            external_session_id: localChat.id,
            source_kind: 'ide',
            profile_id: null,
            profile_name: null,
            store_id: 'ide-local',
            external_project_id: localProject.id,
            title: localChat.title,
            cwd: sharedDir,
            session_kind: 'main',
            archived: false,
            updated_at: 1765600300,
          },
          {
            external_session_id: 'cx-sess-1',
            source_kind: 'codex',
            profile_id: CODEX_PROFILE.id,
            profile_name: CODEX_PROFILE.name,
            store_id: 'store-codex-1',
            title: 'Codex handoff диалог',
            cwd: sharedDir,
            session_kind: 'main',
            archived: false,
            updated_at: 1765600200,
          },
          {
            external_session_id: 'oc-sess-1',
            source_kind: 'opencode',
            profile_id: OPENCODE_PROFILE.id,
            profile_name: OPENCODE_PROFILE.name,
            store_id: 'store-opencode-1',
            title: 'OpenCode рабочий чат',
            cwd: sharedDir,
            session_kind: 'main',
            archived: false,
            updated_at: 1765600150,
          },
        ],
        has_more: false,
        warnings: [],
      }),
    })
  })

  const codexMessages: Array<{
    ordinal: number
    external_id: string
    role: string
    text: string
    created_at: number
  }> = [
    {
      ordinal: 0,
      external_id: 'cx-msg-1',
      role: 'user',
      text: 'Продолжаем работу по переданному контексту.',
      created_at: 1765600200,
    },
    {
      ordinal: 1,
      external_id: 'cx-msg-2',
      role: 'assistant',
      text: 'Контекст принят, готов продолжить.',
      created_at: 1765600205,
    },
  ]

  await page.route(
    `**/api/harness_profiles/${CODEX_PROFILE.id}/sessions/cx-sess-1/messages*`,
    async (route) => {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          profile_id: CODEX_PROFILE.id,
          session_id: 'cx-sess-1',
          source_kind: 'codex',
          store_id: 'store-codex-1',
          items: codexMessages,
          has_more: false,
          provenance: {
            mode: 'context_handoff',
            source_kind: 'ide',
            source_title: 'Исходный чат IDE',
          },
          saved_history_messages: [
            {
              ordinal: 0,
              external_id: 'hist-1',
              role: 'user',
              text: 'Исходная переписка в Agents IDE',
              created_at: 1765599000,
            },
          ],
        }),
      })
    },
  )

  await page.route(
    `**/api/harness_profiles/${CODEX_PROFILE.id}/sessions/cx-sess-1/turns`,
    async (route) => {
      if (route.request().method() === 'GET') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify([]),
        })
      }
      const body = route.request().postDataJSON() as { text: string }
      codexMessages.push(
        {
          ordinal: codexMessages.length,
          external_id: `cx-msg-user-${codexMessages.length}`,
          role: 'user',
          text: body.text,
          created_at: 1765600400,
        },
        {
          ordinal: codexMessages.length + 1,
          external_id: `cx-msg-asst-${codexMessages.length + 1}`,
          role: 'assistant',
          text: `Ответ Codex на: ${body.text}`,
          created_at: 1765600402,
        },
      )
      return route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify({
          turn_id: 'turn-1',
          profile_id: CODEX_PROFILE.id,
          session_id: 'cx-sess-1',
          source_kind: 'codex',
          store_id: 'store-codex-1',
          status: 'completed',
          assistant_text: `Ответ Codex на: ${body.text}`,
          created_at: 1765600400,
          updated_at: 1765600402,
        }),
      })
    },
  )

  await page.reload()

  // Default filter must be Agents IDE and show the local project identically
  const switcher = page.getByRole('group', { name: 'Источник проектов' })
  await expect(
    switcher.getByRole('button', { name: 'Agents IDE' }),
  ).toHaveAttribute('aria-pressed', 'true')
  await expect(
    page.getByRole('option', { name: /Shared Workspace/ }),
  ).toBeVisible()

  // Switch to Все mode: verify deduplicated folder appears ONCE with IDE, Codex, OpenCode badges
  await switcher.getByRole('button', { name: 'Все' }).click()
  const sharedOption = page.getByRole('option', { name: /Shared Workspace/ })
  await expect(sharedOption).toHaveCount(1)
  await expect(sharedOption).toContainText('IDE')
  await expect(sharedOption).toContainText('Codex')
  await expect(sharedOption).toContainText('OpenCode')

  // Verify binding_status badge and warning banner
  await expect(
    page.getByRole('option', { name: /Pending Folder/ }),
  ).toContainText('Только в IDE до первого сообщения')
  await expect(page.getByText(/Codex Offline/)).toBeVisible()

  // Open the deduplicated folder and verify source badges in ChatsPanel
  await sharedOption.click()
  const chatsList = page.getByRole('listbox', { name: 'Диалоги' })
  await expect(
    chatsList.getByRole('option', { name: /Локальный IDE чат/ }),
  ).toContainText('Agents IDE')
  await expect(
    chatsList.getByRole('option', { name: /Codex handoff диалог/ }),
  ).toContainText('Codex · Codex Work')
  await expect(
    chatsList.getByRole('option', { name: /OpenCode рабочий чат/ }),
  ).toContainText('OpenCode · OpenCode Local')

  // Toggle Ветки and Архив sections
  await page.getByRole('button', { name: 'Ветки', exact: true }).click()
  await expect(
    page.getByRole('option', { name: /Дочерняя ветка OpenCode/ }),
  ).toBeVisible()
  await page.getByRole('button', { name: 'Архив', exact: true }).click()
  await expect(
    page.getByRole('option', { name: /Архивный диалог OpenCode/ }),
  ).toBeVisible()

  // Multi-select mode: select two chats and verify count & reset
  await page.getByRole('button', { name: 'Выбрать чаты' }).click()
  await page.getByLabel('Выбрать чат «Codex handoff диалог»').check()
  await expect(page.getByText('Выбрано: 1')).toBeVisible()
  await page.getByRole('button', { name: 'Снять выбор' }).click()
  await expect(page.getByText('Выбрано: 0')).toBeVisible()
  await page.getByRole('button', { name: 'Готово' }).click()

  // Open Codex native session and verify provenance banner + expandable saved IDE history + turn sending
  await chatsList.getByRole('option', { name: /Codex handoff диалог/ }).click()
  await expect(
    page.getByRole('heading', { name: 'Codex handoff диалог' }),
  ).toBeVisible()
  const provenance = page.getByRole('region', {
    name: 'Происхождение диалога',
  })
  await expect(provenance).toContainText('Переданный контекст')
  await provenance.getByText('Сохранённая в IDE история (1)').click()
  await expect(provenance).toContainText('Исходная переписка в Agents IDE')

  // Send a native turn and verify assistant reply appears
  await page.getByLabel('Новое сообщение').fill('Проверь тесты')
  await page.getByRole('button', { name: 'Отправить', exact: true }).click()
  await expect(
    page.getByRole('list', { name: 'Сообщения диалога' }),
  ).toContainText('Ответ Codex на: Проверь тесты')
})

test('transfer wizard locks launch on secret redaction until recalculated and switches move with unavailable full_import to continue_in without archive confirmation', async ({
  page,
}) => {
  await pair(page)
  const dir = workspace()
  const project = await api(page, 'POST', '/projects', {
    name: 'Transfer Project',
    workspace_path: dir,
  })
  const chat = await api(page, 'POST', `/projects/${project.id}/chats`, {
    title: 'Диалог с секретом',
  })
  await api(page, 'POST', `/chats/${chat.id}/messages`, {
    role: 'user',
    content: 'Используй ключ sk-test-secret-123456 для отладки',
  })

  const previewRequests: Array<{
    operation: string
    redact_finding_ids?: Record<string, string[]>
  }> = []
  let createdPayload: { preview_id: string; mode: string } | null = null
  let jobCreated = false

  const buildContinueJobDetail = () => ({
    id: 'job-continue-1',
    operation: 'continue_in',
    mode: 'context_handoff',
    state: 'completed',
    state_version: 2,
    source_kind: 'ide',
    source_profile_id: null,
    source_store_id: 'ide-local',
    source_workspace_path: dir,
    target_kind: 'codex',
    target_profile_id: CODEX_PROFILE.id,
    target_store_id: 'store-codex-1',
    target_workspace_path: dir,
    total_items: 1,
    verified_items: 1,
    draft_ready_items: 0,
    failed_items: 0,
    reconciliation_items: 0,
    archived_items: 0,
    cancel_requested: false,
    created_at: 1765601000,
    updated_at: 1765601005,
    items: [
      {
        id: 'item-1',
        source_session_id: chat.id,
        source_title: chat.title,
        target_kind: 'codex',
        target_profile_id: CODEX_PROFILE.id,
        target_session_id: 'cx-transferred-99',
        target_title: 'Диалог с секретом (продолжение)',
        target_cwd: dir,
        snapshot_id: 'snap-1',
        mode: 'context_handoff',
        state: 'verified',
        verification_state: 'verified',
        verification: {
          checked_via_separate_connection: true,
          expected_messages: 1,
          verified_messages: 1,
        },
        archive_state: 'none',
        attempt_count: 1,
        conflict_resolution: 'suffix',
        created_at: 1765601000,
        open_target: {
          target_kind: 'codex',
          target_profile_id: CODEX_PROFILE.id,
          target_session_id: 'cx-transferred-99',
          target_cwd: dir,
        },
      },
    ],
  })

  await page.route(/\/api\/harness_profiles(\/.*|\?.*)?$/, async (route) => {
    const url = new URL(route.request().url())
    if (
      url.pathname === '/api/harness_profiles' &&
      route.request().method() === 'GET'
    ) {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify([CODEX_PROFILE, OPENCODE_PROFILE]),
      })
    }
    if (
      url.pathname ===
        `/api/harness_profiles/${CODEX_PROFILE.id}/capabilities` &&
      route.request().method() === 'GET'
    ) {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          status: 'ok',
          transport: 'codex_app_server',
          capabilities: { initialize: 'verified' },
          transfer_capabilities: {
            list_sessions: 'verified',
            read_history: 'verified',
            create_session: 'verified',
            import_with_roles: 'unsupported',
            context_handoff: 'verified',
            first_message_draft: 'verified',
          },
          transfer_verified_at: 1765600000,
        }),
      })
    }
    if (
      url.pathname === `/api/harness_profiles/${CODEX_PROFILE.id}/sessions` &&
      route.request().method() === 'GET'
    ) {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              external_session_id: 'cx-transferred-99',
              source_kind: 'codex',
              profile_id: CODEX_PROFILE.id,
              profile_name: CODEX_PROFILE.name,
              store_id: 'store-codex-1',
              title: 'Диалог с секретом (продолжение)',
              cwd: dir,
              session_kind: 'main',
              archived: false,
              updated_at: 1765601010,
            },
          ],
          has_more: false,
          warnings: [],
        }),
      })
    }
    if (
      url.pathname ===
        `/api/harness_profiles/${CODEX_PROFILE.id}/sessions/cx-transferred-99/messages` &&
      route.request().method() === 'GET'
    ) {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          profile_id: CODEX_PROFILE.id,
          session_id: 'cx-transferred-99',
          source_kind: 'codex',
          store_id: 'store-codex-1',
          has_more: false,
          items: [
            {
              ordinal: 0,
              external_id: 'cx-tmsg-1',
              role: 'user',
              text: 'Используй ключ [СКРЫТО] для отладки',
              created_at: 1765601010,
            },
          ],
          provenance: {
            mode: 'context_handoff',
            source_kind: 'ide',
            source_title: chat.title,
          },
          saved_history_messages: [
            {
              ordinal: 0,
              external_id: 'saved-1',
              role: 'user',
              text: 'Используй ключ [СКРЫТО] для отладки',
              created_at: 1765601000,
            },
          ],
        }),
      })
    }
    return route.fallback()
  })

  await page.route('**/api/catalog/projects*', async (route) => {
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        items: [
          {
            id: 'codex-transfer-proj',
            name: 'Transfer Project',
            canonical_path: dir,
            local_project_id: project.id,
            sources: [
              {
                source_kind: 'codex',
                profile_id: CODEX_PROFILE.id,
                profile_name: CODEX_PROFILE.name,
                store_id: 'store-codex-1',
                binding_status: 'active',
              },
            ],
            workspace: {
              entered_path: dir,
              canonical_path: dir,
              exists: true,
            },
          },
        ],
        warnings: [],
      }),
    })
  })

  await page.route('**/api/catalog/inspect_workspace', async (route) => {
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        inspection: {
          entered_path: dir,
          canonical_path: dir,
          exists: true,
          git_branch: 'main',
          git_head_sha: '1234567890abcdef',
          git_dirty: false,
          matched_local_project_name: 'Transfer Project',
        },
        comparison: {
          same_directory: true,
          root_differs: false,
          branch_differs: false,
          head_differs: false,
        },
      }),
    })
  })

  await page.route('**/api/transfers/preview', async (route) => {
    const body = route.request().postDataJSON() as {
      operation: string
      redact_finding_ids?: Record<string, string[]>
    }
    previewRequests.push(body)
    const redacted = Boolean(body.redact_finding_ids?.[chat.id]?.length)
    const isContinue = body.operation === 'continue_in'
    const previewId =
      redacted && isContinue
        ? 'prev-redacted-continue-3'
        : isContinue
          ? 'prev-continue-unredacted-2'
          : redacted
            ? 'prev-redacted-2'
            : 'prev-initial-1'
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        preview_id: previewId,
        checksum: `checksum-${previewId}`,
        expires_at: Math.floor(Date.now() / 1000) + 600,
        operation: body.operation,
        source_kind: 'ide',
        source_profile_id: null,
        source_store_id: 'ide-local',
        target_kind: 'codex',
        target_profile_id: CODEX_PROFILE.id,
        target_store_id: 'store-codex-1',
        available_modes: ['context_handoff', 'first_message_draft'],
        unavailable_modes: {
          full_import:
            'Codex не подтверждает отображение импортированной истории с исходными ролями.',
        },
        recommended_mode: 'context_handoff',
        selected_mode: isContinue ? 'context_handoff' : null,
        mode_warnings: [
          'Полный импорт недоступен — выберите явный режим продолжения.',
        ],
        blocked: false,
        block_reasons: [],
        same_store: false,
        same_store_copy: false,
        requires_root_mapping: false,
        ambiguous_session_ids: [],
        distinct_source_roots: [dir],
        empty_binding_only: false,
        archive_eligible: false,
        archive_block_reasons: isContinue
          ? []
          : ['full_import_unavailable_for_move'],
        workspace_diff: {
          same_folder: true,
          different_root: false,
          different_revision: false,
          warnings: [],
          source: { canonical_path: dir, path: dir, git_branch: 'main' },
          target: { canonical_path: dir, path: dir, git_branch: 'main' },
        },
        items: [
          {
            source_session_id: chat.id,
            title: chat.title,
            target_title: 'Диалог с секретом (продолжение)',
            source_cwd: dir,
            target_cwd: dir,
            message_count: 1,
            total_chars: redacted ? 38 : 49,
            estimated_context_chars: redacted ? 38 : 49,
            snapshot_id: 'snap-1',
            source_fingerprint: 'fp-1',
            activity: { active: false, has_open_approval: false, known: true },
            context_preview_text: redacted
              ? 'Используй ключ [СКРЫТО] для отладки'
              : 'Используй ключ sk-test-secret-123456 для отладки',
            secret_findings: redacted
              ? []
              : [
                  {
                    finding_id: 'sec-1',
                    kind: 'api_key',
                    message_ordinal: 0,
                    part_index: 0,
                    start: 15,
                    end: 36,
                    masked_preview: 'sk-test-****3456',
                  },
                ],
          },
        ],
      }),
    })
  })

  await page.route(/\/api\/transfers(\?.*)?$/, async (route) => {
    if (route.request().method() === 'POST') {
      createdPayload = route.request().postDataJSON() as {
        preview_id: string
        mode: string
      }
      jobCreated = true
      return route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify(buildContinueJobDetail()),
      })
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(jobCreated ? [buildContinueJobDetail()] : []),
    })
  })

  await page.route(
    /\/api\/transfers\/job-continue-1(\?.*)?$/,
    async (route) => {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(buildContinueJobDetail()),
      })
    },
  )

  await page.reload()
  await page.getByRole('option', { name: /Transfer Project/ }).click()
  await expect(
    page.getByRole('heading', { name: 'Диалог с секретом' }),
  ).toBeVisible()

  // Trigger move_chat from ChatView header
  await page.getByRole('button', { name: 'Перенести в…' }).click()
  const wizard = page.getByRole('dialog')
  await expect(wizard).toContainText('Перенести чат · Шаг 1 из 3')

  // Select Codex profile and request preview
  await wizard
    .getByLabel('Профиль назначения')
    .selectOption(`codex:${CODEX_PROFILE.id}`)
  await wizard.getByRole('button', { name: 'Показать предпросмотр' }).click()

  // Step 2: verify unavailable full_import warning & confirm disabled (never silently downgraded!)
  await expect(wizard).toContainText('Полный импорт с историей недоступен')
  const confirmButton = wizard.getByRole('button', {
    name: 'Подтвердить и запустить',
  })
  await expect(confirmButton).toBeDisabled()

  // Switch to context_handoff -> switches effective operation to continue_in!
  await wizard
    .getByRole('button', {
      name: 'Переключиться на «Продолжить с контекстом»',
    })
    .click()
  await expect(wizard).toContainText('prev-continue-unredacted-2')
  await expect(wizard).toContainText(
    'Режим «Продолжить в…»: исходный чат останется активным, архивирование недоступно.',
  )
  await expect(confirmButton).toBeEnabled()

  // Defect #1 check: checking individual «Скрыть» checkbox IMMEDIATELY disables launch until recalculated!
  await wizard.getByRole('checkbox', { name: /Скрыть.*api_key/ }).check()
  await expect(wizard).toContainText(
    'Настройки маскировки секретов изменены. Нажмите «Пересчитать предпросмотр» перед запуском, чтобы не отправить исходный текст.',
  )
  await expect(confirmButton).toBeDisabled()

  // Click Пересчитать предпросмотр -> sends redact_finding_ids and re-enables with NEW preview_id!
  await wizard
    .getByRole('button', { name: 'Пересчитать предпросмотр' })
    .first()
    .click()
  await expect(wizard).toContainText('prev-redacted-continue-3')
  await expect(wizard).toContainText('[СКРЫТО]')
  await expect(wizard).not.toContainText('Обнаружены потенциальные секреты')
  await expect(confirmButton).toBeEnabled()
  await confirmButton.click()

  // Assert POST /api/transfers received the recalculated continue_in preview_id (NEVER prev-initial-1!)
  expect(createdPayload).not.toBeNull()
  expect(createdPayload!.preview_id).toBe('prev-redacted-continue-3')
  expect(createdPayload!.preview_id).not.toBe('prev-initial-1')
  expect(previewRequests.at(-1)?.operation).toBe('continue_in')
  expect(previewRequests.at(-1)?.redact_finding_ids).toEqual({
    [chat.id]: ['sec-1'],
  })

  // Step 3: NO archive confirmation or "Все копии проверены" for context_handoff!
  await expect(wizard).toContainText('Завершено')
  await expect(wizard).toContainText('Сохранено в Agents IDE:')
  await expect(wizard).toContainText('Доступно модели:')
  await expect(wizard).not.toContainText('Все копии проверены')
  await expect(
    wizard.getByRole('button', {
      name: 'Подтвердить архивирование оригиналов',
    }),
  ).toHaveCount(0)

  // Click Открыть в Codex -> opens the resulting Codex session directly in ChatView!
  await wizard.getByRole('button', { name: 'Открыть в Codex' }).click()
  await expect(wizard).toHaveCount(0)
  await expect(
    page.getByRole('heading', { name: 'Диалог с секретом (продолжение)' }),
  ).toBeVisible()
  await expect(
    page.getByRole('list', { name: 'Сообщения диалога' }),
  ).toContainText('Используй ключ [СКРЫТО] для отладки')
  await expect(
    page.getByRole('region', { name: 'Происхождение диалога' }),
  ).toContainText('Переданный контекст')
})

test('full_import move flow verifies archive confirmation and restore originals from transfer journal', async ({
  page,
}) => {
  await pair(page)
  const dir = workspace()
  const project = await api(page, 'POST', '/projects', {
    name: 'Full Move Project',
    workspace_path: dir,
  })
  const chat = await api(page, 'POST', `/projects/${project.id}/chats`, {
    title: 'Диалог для полного переноса',
  })
  await api(page, 'POST', `/chats/${chat.id}/messages`, {
    role: 'user',
    content: 'Обычное сообщение без секретов',
  })

  let jobState: 'awaiting_archive_confirmation' | 'archived' | 'restored' =
    'awaiting_archive_confirmation'
  let jobVersion = 1
  let archivedItems = 0
  let itemArchiveState: 'none' | 'archived' | 'restored' = 'none'
  let jobCreated = false

  const buildFullMoveJob = () => ({
    id: 'job-full-move-1',
    operation: 'move_chat',
    mode: 'full_import',
    state: jobState,
    state_version: jobVersion,
    source_kind: 'ide',
    source_profile_id: null,
    source_store_id: 'ide-local',
    source_workspace_path: dir,
    target_kind: 'opencode',
    target_profile_id: OPENCODE_PROFILE.id,
    target_store_id: 'store-opencode-1',
    target_workspace_path: dir,
    total_items: 1,
    verified_items: 1,
    draft_ready_items: 0,
    failed_items: 0,
    reconciliation_items: 0,
    archived_items: archivedItems,
    cancel_requested: false,
    created_at: 1765601000,
    updated_at: 1765601005,
    items: [
      {
        id: 'item-full-1',
        source_session_id: chat.id,
        source_title: chat.title,
        target_kind: 'opencode',
        target_profile_id: OPENCODE_PROFILE.id,
        target_session_id: 'oc-moved-77',
        target_title: chat.title,
        target_cwd: dir,
        mode: 'full_import',
        state: 'verified',
        verification_state: 'verified',
        verification: {
          checked_via_separate_connection: true,
          expected_messages: 1,
          verified_messages: 1,
        },
        archive_state: itemArchiveState,
        attempt_count: 1,
        conflict_resolution: 'suffix',
        created_at: 1765601000,
        open_target: {
          target_kind: 'opencode',
          target_profile_id: OPENCODE_PROFILE.id,
          target_session_id: 'oc-moved-77',
          target_cwd: dir,
        },
      },
    ],
  })

  await page.route(/\/api\/harness_profiles(\/.*|\?.*)?$/, async (route) => {
    const url = new URL(route.request().url())
    if (
      url.pathname === '/api/harness_profiles' &&
      route.request().method() === 'GET'
    ) {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify([CODEX_PROFILE, OPENCODE_PROFILE]),
      })
    }
    if (
      url.pathname ===
        `/api/harness_profiles/${OPENCODE_PROFILE.id}/capabilities` &&
      route.request().method() === 'GET'
    ) {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          status: 'ok',
          transport: 'acp',
          capabilities: { initialize: 'verified' },
          transfer_capabilities: {
            list_sessions: 'verified',
            read_history: 'verified',
            create_session: 'verified',
            import_with_roles: 'verified',
            context_handoff: 'verified',
            archive_session: 'verified',
            restore_session: 'verified',
          },
          transfer_verified_at: 1765600000,
        }),
      })
    }
    return route.fallback()
  })

  await page.route('**/api/catalog/inspect_workspace', async (route) => {
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        inspection: {
          entered_path: dir,
          canonical_path: dir,
          exists: true,
          git_branch: 'main',
          git_head_sha: '1234567890abcdef',
          git_dirty: false,
          matched_local_project_name: 'Full Move Project',
        },
        comparison: {
          same_directory: true,
          root_differs: false,
          branch_differs: false,
          head_differs: false,
        },
      }),
    })
  })

  await page.route('**/api/transfers/preview', async (route) => {
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        preview_id: 'prev-full-move-1',
        checksum: 'checksum-full-move-1',
        expires_at: Math.floor(Date.now() / 1000) + 600,
        operation: 'move_chat',
        source_kind: 'ide',
        source_profile_id: null,
        source_store_id: 'ide-local',
        target_kind: 'opencode',
        target_profile_id: OPENCODE_PROFILE.id,
        target_store_id: 'store-opencode-1',
        available_modes: ['full_import', 'context_handoff'],
        unavailable_modes: {},
        recommended_mode: 'full_import',
        selected_mode: 'full_import',
        mode_warnings: [],
        blocked: false,
        block_reasons: [],
        same_store: false,
        same_store_copy: false,
        requires_root_mapping: false,
        ambiguous_session_ids: [],
        distinct_source_roots: [dir],
        empty_binding_only: false,
        archive_eligible: true,
        archive_block_reasons: [],
        workspace_diff: {
          same_folder: true,
          different_root: false,
          different_revision: false,
          warnings: [],
          source: { canonical_path: dir, path: dir, git_branch: 'main' },
          target: { canonical_path: dir, path: dir, git_branch: 'main' },
        },
        items: [
          {
            source_session_id: chat.id,
            title: chat.title,
            target_title: chat.title,
            source_cwd: dir,
            target_cwd: dir,
            message_count: 1,
            total_chars: 30,
            snapshot_id: 'snap-full-1',
            source_fingerprint: 'fp-full-1',
            activity: { active: false, has_open_approval: false, known: true },
            secret_findings: [],
          },
        ],
      }),
    })
  })

  await page.route(/\/api\/transfers(\?.*)?$/, async (route) => {
    if (route.request().method() === 'POST') {
      jobCreated = true
      return route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify(buildFullMoveJob()),
      })
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(jobCreated ? [buildFullMoveJob()] : []),
    })
  })

  await page.route(
    /\/api\/transfers\/job-full-move-1(\/actions)?(\?.*)?$/,
    async (route) => {
      const url = new URL(route.request().url())
      if (
        url.pathname === '/api/transfers/job-full-move-1/actions' &&
        route.request().method() === 'POST'
      ) {
        const body = route.request().postDataJSON() as { action: string }
        if (body.action === 'confirm_archive') {
          jobState = 'archived'
          jobVersion += 1
          archivedItems = 1
          itemArchiveState = 'archived'
        } else if (body.action === 'restore_originals') {
          jobState = 'restored'
          jobVersion += 1
          archivedItems = 0
          itemArchiveState = 'restored'
        }
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(buildFullMoveJob()),
        })
      }
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(buildFullMoveJob()),
      })
    },
  )

  await page.reload()
  await page.getByRole('option', { name: /Full Move Project/ }).click()
  await expect(
    page.getByRole('heading', { name: 'Диалог для полного переноса' }),
  ).toBeVisible()

  await page.getByRole('button', { name: 'Перенести в…' }).click()
  const wizard = page.getByRole('dialog')
  await wizard
    .getByLabel('Профиль назначения')
    .selectOption(`opencode:${OPENCODE_PROFILE.id}`)
  await wizard.getByRole('button', { name: 'Показать предпросмотр' }).click()
  await wizard.getByRole('button', { name: 'Подтвердить и запустить' }).click()

  // Step 3: full_import move shows archive confirmation
  await expect(wizard).toContainText('Ожидает подтверждения архива')
  await expect(wizard).toContainText('Все копии проверены')
  await wizard
    .getByRole('button', { name: 'Подтвердить архивирование оригиналов' })
    .click()
  await expect(wizard).toContainText('Оригиналы архивированы')
  await wizard.getByRole('button', { name: 'Закрыть' }).first().click()
  await expect(wizard).toHaveCount(0)

  // Open Журнал переносов and restore originals
  await page.getByRole('button', { name: 'Журнал переносов' }).click()
  const journal = page.getByRole('dialog', { name: 'Журнал переносов' })
  await expect(journal).toContainText('Перенести чат')
  await journal.getByRole('button', { name: 'Действия и строки' }).click()
  await journal.getByRole('button', { name: 'Восстановить оригиналы' }).click()
  await expect(journal).toContainText('Оригиналы восстановлены')
})

test('real backend IDE-to-IDE transfer scans 2 sequential secrets, enforces redaction lock, executes real worker, and opens fully redacted copy', async ({
  page,
}) => {
  await pair(page)
  const sourceDir = workspace()
  const targetDir = workspace()
  const firstSecret = 'sk-firstKeyAlpha1234567890abcdef'
  const secondSecret = 'ghp_secondKeyBeta0987654321zyxwvu123456'

  const sourceProject = await api(page, 'POST', '/projects', {
    name: 'Real Source IDE Project',
    workspace_path: sourceDir,
  })
  const sourceChat = await api(
    page,
    'POST',
    `/projects/${sourceProject.id}/chats`,
    {
      title: 'Реальный чат с двумя секретами',
    },
  )
  await api(page, 'POST', `/chats/${sourceChat.id}/messages`, {
    role: 'user',
    content: `Не передавай ключи ${firstSecret} и ${secondSecret} в целевой диалог`,
  })
  await api(page, 'POST', `/chats/${sourceChat.id}/messages`, {
    role: 'assistant',
    content: 'Принято, сохраним контекст без утечки ключей.',
  })

  await page.reload()
  await page.getByRole('option', { name: /Real Source IDE Project/ }).click()
  await expect(
    page.getByRole('heading', { name: 'Реальный чат с двумя секретами' }),
  ).toBeVisible()

  // Open Копировать в… (ZERO mocks on /api/transfers/*, /api/projects, /api/chats!)
  await page.getByRole('button', { name: 'Копировать в…' }).click()
  const wizard = page.getByRole('dialog')
  await expect(wizard).toContainText('Копировать чат · Шаг 1 из 3')

  // Select Agents IDE target and target workspace folder
  await wizard.getByLabel('Профиль назначения').selectOption('ide:')
  await wizard.getByLabel('Целевая рабочая папка').fill(targetDir)

  const initialPreviewPromise = page.waitForResponse(
    (resp) =>
      resp.url().endsWith('/api/transfers/preview') &&
      resp.request().method() === 'POST',
  )
  await wizard.getByRole('button', { name: 'Показать предпросмотр' }).click()
  const initialPreviewResp = await initialPreviewPromise
  expect(initialPreviewResp.ok()).toBeTruthy()
  const initialPreviewData = (await initialPreviewResp.json()) as {
    preview_id: string
    items: Array<{ secret_findings: Array<{ finding_id: string }> }>
  }
  expect(initialPreviewData.items[0]?.secret_findings).toHaveLength(2)

  // Real backend secret scanner must detect BOTH distinct secrets!
  await expect(wizard).toContainText('Обнаружены потенциальные секреты (2)')
  await expect(wizard).toContainText('openai_api_key')
  await expect(wizard).toContainText('github_token')

  const confirmButton = wizard.getByRole('button', {
    name: 'Подтвердить и запустить',
  })
  await expect(confirmButton).toBeEnabled()

  // Step 1: check «Скрыть» on the FIRST finding -> MUST IMMEDIATELY disable launch!
  await wizard.getByRole('checkbox', { name: /Скрыть.*openai_api_key/ }).check()
  await expect(wizard).toContainText(
    'Настройки маскировки секретов изменены. Нажмите «Пересчитать предпросмотр» перед запуском, чтобы не отправить исходный текст.',
  )
  await expect(confirmButton).toBeDisabled()

  // Recalculate preview against real backend -> 1 finding remains!
  const firstRecalcPromise = page.waitForResponse(
    (resp) =>
      resp.url().endsWith('/api/transfers/preview') &&
      resp.request().method() === 'POST',
  )
  await wizard
    .getByRole('button', { name: 'Пересчитать предпросмотр' })
    .first()
    .click()
  const firstRecalcResp = await firstRecalcPromise
  expect(firstRecalcResp.ok()).toBeTruthy()
  const firstRecalcData = (await firstRecalcResp.json()) as {
    preview_id: string
    items: Array<{ secret_findings: Array<{ finding_id: string }> }>
  }
  expect(firstRecalcData.preview_id).not.toBe(initialPreviewData.preview_id)
  expect(firstRecalcData.items[0]?.secret_findings).toHaveLength(1)

  await expect(wizard).toContainText('Обнаружены потенциальные секреты (1)')
  await expect(wizard).toContainText('github_token')
  await expect(confirmButton).toBeEnabled()

  // Step 2: click «Скрыть все секреты» for the remaining finding -> 0 findings remain!
  const secondRecalcPromise = page.waitForResponse(
    (resp) =>
      resp.url().endsWith('/api/transfers/preview') &&
      resp.request().method() === 'POST',
  )
  await wizard.getByRole('button', { name: 'Скрыть все секреты' }).click()
  const secondRecalcResp = await secondRecalcPromise
  expect(secondRecalcResp.ok()).toBeTruthy()
  const secondRecalcBody = secondRecalcResp.request().postDataJSON() as {
    redact_finding_ids?: Record<string, string[]>
  }
  expect(secondRecalcBody.redact_finding_ids?.[sourceChat.id]).toHaveLength(2)

  const secondRecalcData = (await secondRecalcResp.json()) as {
    preview_id: string
    items: Array<{ secret_findings: Array<{ finding_id: string }> }>
  }
  expect(secondRecalcData.preview_id).not.toBe(firstRecalcData.preview_id)
  expect(secondRecalcData.items[0]?.secret_findings).toHaveLength(0)

  await expect(wizard).not.toContainText('Обнаружены потенциальные секреты')
  await expect(confirmButton).toBeEnabled()

  // Confirm launch against real POST /api/transfers
  const createPromise = page.waitForResponse(
    (resp) =>
      resp.url().endsWith('/api/transfers') &&
      resp.request().method() === 'POST',
  )
  await confirmButton.click()
  const createResp = await createPromise
  expect(createResp.status()).toBe(201)
  const createdJob = (await createResp.json()) as {
    id: string
    preview_id: string
  }
  expect(createdJob.preview_id).toBe(secondRecalcData.preview_id)

  // Dispatch the real Python transfer worker against the live E2E database
  const python = path.resolve(
    '../backend/.venv',
    process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python',
  )
  const dataDir = process.env.AGENTS_IDE_E2E_DATA_DIR!
  const workerScript = [
    'from pathlib import Path',
    'import sys',
    'from sqlalchemy.orm import sessionmaker',
    'from agents_ide.config import Settings',
    'from agents_ide.persistence.database import create_database',
    'from agents_ide.engine.transfer_worker import claim_transfer_job, dispatch_transfer_once',
    'settings = Settings(data_dir=Path(sys.argv[1]))',
    'engine = create_database(settings)',
    'factory = sessionmaker(engine, expire_on_commit=False)',
    'try:',
    '    claim = claim_transfer_job(factory, "e2e-transfer-worker", job_id=sys.argv[2])',
    '    assert claim is not None, f"Failed to claim transfer job {sys.argv[2]}"',
    '    dispatch_transfer_once(factory, settings.data_dir, claim)',
    'finally:',
    '    engine.dispose()',
  ].join('\n')
  execFileSync(python, ['-c', workerScript, dataDir, createdJob.id], {
    encoding: 'utf-8',
    windowsHide: true,
  })

  // UI polls real GET /api/transfers/{id} -> shows completed + Открыть в Agents IDE
  await expect(wizard).toContainText('Завершено', { timeout: 15_000 })
  await wizard.getByRole('button', { name: 'Открыть в Agents IDE' }).click()
  await expect(wizard).toHaveCount(0)

  // Verify the opened copied chat has BOTH secrets replaced with [REDACTED] and NEITHER raw key!
  const messagesList = page.getByRole('list', { name: 'Сообщения диалога' })
  await expect(messagesList).toContainText(
    'Не передавай ключи [REDACTED] и [REDACTED] в целевой диалог',
    { timeout: 10_000 },
  )
  await expect(messagesList).toContainText(
    'Принято, сохраним контекст без утечки ключей.',
  )
  await expect(messagesList).not.toContainText(firstSecret)
  await expect(messagesList).not.toContainText(secondSecret)
})

test('Все mode move_project uses OpenCode external project_id (never local IDE id) and supports partial chat selection', async ({
  page,
}) => {
  await pair(page)
  const sharedDir = workspace()

  const queriedProjectIds: Array<string | null> = []
  let previewPayload: {
    operation?: string
    source_kind?: string
    source_profile_id?: string | null
    source_project_id?: string | null
    session_ids?: string[] | null
  } | null = null

  await page.route(/\/api\/harness_profiles(\/.*|\?.*)?$/, async (route) => {
    const url = new URL(route.request().url())
    if (
      url.pathname === '/api/harness_profiles' &&
      route.request().method() === 'GET'
    ) {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify([CODEX_PROFILE, OPENCODE_PROFILE]),
      })
    }
    if (
      url.pathname ===
        `/api/harness_profiles/${OPENCODE_PROFILE.id}/capabilities` &&
      route.request().method() === 'GET'
    ) {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          status: 'ok',
          transport: 'acp',
          capabilities: { initialize: 'verified' },
          transfer_capabilities: {
            list_sessions: 'verified',
            read_history: 'verified',
            create_session: 'verified',
            import_with_roles: 'verified',
            context_handoff: 'verified',
            archive_session: 'verified',
            restore_session: 'verified',
          },
          transfer_verified_at: 1765600000,
        }),
      })
    }
    if (
      url.pathname ===
        `/api/harness_profiles/${OPENCODE_PROFILE.id}/sessions` &&
      route.request().method() === 'GET'
    ) {
      const pid = url.searchParams.get('project_id')
      queriedProjectIds.push(pid)
      const items =
        pid === 'oc-ext-777'
          ? [
              {
                external_session_id: 'oc-chat-1',
                source_kind: 'opencode',
                profile_id: OPENCODE_PROFILE.id,
                profile_name: OPENCODE_PROFILE.name,
                store_id: 'store-opencode-1',
                external_project_id: 'oc-ext-777',
                title: 'OpenCode чат первый',
                cwd: sharedDir,
                session_kind: 'main',
                archived: false,
                updated_at: 1765602000,
              },
              {
                external_session_id: 'oc-chat-2',
                source_kind: 'opencode',
                profile_id: OPENCODE_PROFILE.id,
                profile_name: OPENCODE_PROFILE.name,
                store_id: 'store-opencode-1',
                external_project_id: 'oc-ext-777',
                title: 'OpenCode чат второй',
                cwd: sharedDir,
                session_kind: 'main',
                archived: false,
                updated_at: 1765601900,
              },
            ]
          : []
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ items, has_more: false, warnings: [] }),
      })
    }
    return route.fallback()
  })

  await page.route('**/api/catalog/projects*', async (route) => {
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        items: [
          {
            id: 'unified-defect-e',
            name: 'Shared Multi-Source Folder',
            canonical_path: sharedDir,
            local_project_id: 'ide-local-99',
            roots: [sharedDir],
            sources: [
              {
                source_kind: 'ide',
                profile_id: null,
                profile_name: null,
                store_id: 'ide-local',
                binding_status: 'active',
              },
              {
                source_kind: 'opencode',
                profile_id: OPENCODE_PROFILE.id,
                profile_name: OPENCODE_PROFILE.name,
                store_id: 'store-opencode-1',
                external_project_id: 'oc-ext-777',
                binding_id: 'bind-oc-777',
                binding_status: 'active',
              },
            ],
            workspace: {
              entered_path: sharedDir,
              canonical_path: sharedDir,
              exists: true,
              git_branch: 'main',
              git_dirty: false,
            },
          },
        ],
        warnings: [],
      }),
    })
  })

  await page.route('**/api/catalog/inspect_workspace', async (route) => {
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        inspection: {
          entered_path: sharedDir,
          canonical_path: sharedDir,
          exists: true,
          git_branch: 'main',
          git_head_sha: '1234567890abcdef',
          git_dirty: false,
          matched_local_project_name: 'Shared Multi-Source Folder',
        },
        comparison: {
          same_directory: true,
          root_differs: false,
          branch_differs: false,
          head_differs: false,
        },
      }),
    })
  })

  await page.route('**/api/transfers/preview', async (route) => {
    previewPayload = route.request().postDataJSON() as {
      operation?: string
      source_kind?: string
      source_profile_id?: string | null
      source_project_id?: string | null
      session_ids?: string[] | null
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        preview_id: 'prev-defect-e-1',
        checksum: 'checksum-defect-e-1',
        expires_at: Math.floor(Date.now() / 1000) + 600,
        operation: 'move_project',
        source_kind: 'opencode',
        source_profile_id: OPENCODE_PROFILE.id,
        source_store_id: 'store-opencode-1',
        target_kind: 'ide',
        target_profile_id: null,
        target_store_id: 'ide-local',
        available_modes: ['full_import'],
        unavailable_modes: {},
        recommended_mode: 'full_import',
        selected_mode: 'full_import',
        mode_warnings: [],
        blocked: false,
        block_reasons: [],
        same_store: false,
        same_store_copy: false,
        requires_root_mapping: false,
        ambiguous_session_ids: [],
        distinct_source_roots: [sharedDir],
        empty_binding_only: false,
        archive_eligible: true,
        archive_block_reasons: [],
        workspace_diff: {
          same_folder: true,
          different_root: false,
          different_revision: false,
          warnings: [],
          source: { canonical_path: sharedDir, path: sharedDir },
          target: { canonical_path: sharedDir, path: sharedDir },
        },
        items: [
          {
            source_session_id: 'oc-chat-1',
            title: 'OpenCode чат первый',
            target_title: 'OpenCode чат первый',
            source_cwd: sharedDir,
            target_cwd: sharedDir,
            message_count: 2,
            total_chars: 120,
            snapshot_id: 'snap-oc-1',
            source_fingerprint: 'fp-oc-1',
            activity: { active: false, has_open_approval: false, known: true },
            secret_findings: [],
          },
        ],
      }),
    })
  })

  await page.reload()

  // Switch to «Все» mode and open project context menu -> «Перенести проект в…»
  const switcher = page.getByRole('group', { name: 'Источник проектов' })
  await switcher.getByRole('button', { name: 'Все' }).click()
  const sharedOption = page.getByRole('option', {
    name: /Shared Multi-Source Folder/,
  })
  await expect(sharedOption).toBeVisible()
  await sharedOption.click({ button: 'right' })
  await page.getByRole('menuitem', { name: 'Перенести проект в…' }).click()

  const wizard = page.getByRole('dialog')
  await expect(wizard).toContainText('Перенести проект · Шаг 1 из 3')

  // Select OpenCode as source -> MUST query with project_id='oc-ext-777' and show BOTH chats!
  await wizard
    .getByLabel('Источник операции (режим «Все»)')
    .selectOption(`opencode:${OPENCODE_PROFILE.id}`)

  await expect(wizard).toContainText('Выбрано чатов: 2 из 2')
  await expect(wizard).toContainText('OpenCode чат первый')
  await expect(wizard).toContainText('OpenCode чат второй')
  expect(queriedProjectIds).toContain('oc-ext-777')
  expect(queriedProjectIds).not.toContain('ide-local-99')

  // Uncheck 1 of 2 chats (partial project move)
  await wizard.getByRole('checkbox', { name: /OpenCode чат второй/ }).uncheck()
  await expect(wizard).toContainText('Выбрано чатов: 1 из 2')
  await expect(wizard).toContainText(
    'При частичном переносе привязка исходного проекта останется видимой для оставшихся активных чатов.',
  )

  // Trigger preview -> MUST send source_project_id='oc-ext-777' and session_ids=['oc-chat-1']!
  await wizard.getByRole('button', { name: 'Показать предпросмотр' }).click()
  await expect(wizard).toContainText('prev-defect-e-1')
  expect(previewPayload).not.toBeNull()
  expect(previewPayload!.operation).toBe('move_project')
  expect(previewPayload!.source_kind).toBe('opencode')
  expect(previewPayload!.source_profile_id).toBe(OPENCODE_PROFILE.id)
  expect(previewPayload!.source_project_id).toBe('oc-ext-777')
  expect(previewPayload!.session_ids).toEqual(['oc-chat-1'])
})
