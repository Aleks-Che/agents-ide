import { execFileSync } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { existsSync, mkdirSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { api, expect, pair, test, workspace } from './support'

function pythonExecutable(): string {
  return path.resolve(
    '../backend/.venv',
    process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python',
  )
}

function seedAntigravityAppStore(
  geminiDir: string,
  workspaceDir: string,
  conversationId: string,
  title: string,
): void {
  const storeRoot = path.join(geminiDir, 'antigravity')
  mkdirSync(storeRoot, { recursive: true })
  const script = [
    'import json, sqlite3, sys, time',
    'from pathlib import Path',
    'from urllib.parse import quote',
    'store_root = Path(sys.argv[1])',
    'workspace_path = Path(sys.argv[2]).resolve()',
    'conv_id = sys.argv[3]',
    'title = sys.argv[4]',
    'posix = workspace_path.as_posix()',
    'uri = ("file:///" if not posix.startswith("/") else "file://") + quote(posix, safe="/:")',
    'db_path = store_root / "conversation_summaries.db"',
    'conn = sqlite3.connect(str(db_path))',
    'try:',
    '    conn.execute("PRAGMA user_version = 3")',
    '    conn.execute("PRAGMA journal_mode = WAL")',
    '    conn.execute("""CREATE TABLE conversation_summaries (',
    '        conversation_id TEXT PRIMARY KEY,',
    '        title TEXT,',
    '        preview TEXT,',
    '        step_count INTEGER,',
    '        last_modified_time REAL,',
    '        workspace_uris TEXT,',
    '        status TEXT,',
    '        source TEXT,',
    '        project_id TEXT,',
    '        agent_name TEXT,',
    '        parent_conversation_id TEXT,',
    '        nesting_depth INTEGER DEFAULT 0,',
    '        not_fully_idle INTEGER DEFAULT 0,',
    '        killed INTEGER DEFAULT 0,',
    '        last_user_input_time REAL,',
    '        group_id TEXT',
    '    )""")',
    '    conn.execute("CREATE TABLE conversations_fts (conversation_id TEXT, content TEXT, archived INTEGER DEFAULT 0)")',
    '    conn.execute(',
    '        "INSERT INTO conversation_summaries (conversation_id, title, preview, step_count, last_modified_time, workspace_uris, status, project_id, nesting_depth, not_fully_idle, killed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0)",',
    '        (conv_id, title, "Краткий фрагмент из Protobuf-базы App", 5, time.time(), json.dumps([uri]), "CASCADE_RUN_STATUS_IDLE", "app-proj-1"),',
    '    )',
    '    conn.execute("INSERT INTO conversations_fts (conversation_id, content, archived) VALUES (?, ?, 0)", (conv_id, "FTS snippet only"))',
    '    conn.commit()',
    'finally:',
    '    conn.close()',
    'conv_dir = store_root / "conversations"',
    'conv_dir.mkdir(parents=True, exist_ok=True)',
    'cconn = sqlite3.connect(str(conv_dir / f"{conv_id}.db"))',
    'try:',
    '    cconn.execute("PRAGMA user_version = 1")',
    '    cconn.execute("CREATE TABLE steps (id INTEGER PRIMARY KEY, step_format INTEGER, step_payload BLOB)")',
    '    cconn.execute("INSERT INTO steps (step_format, step_payload) VALUES (0, ?)", (b"\\x08\\x01\\x12\\x05proto",))',
    '    cconn.commit()',
    'finally:',
    '    cconn.close()',
  ].join('\n')
  execFileSync(
    pythonExecutable(),
    ['-c', script, storeRoot, workspaceDir, conversationId, title],
    { encoding: 'utf-8', windowsHide: true },
  )
}

function findRealAgyExecutable(): string | null {
  const candidates = [
    path.join(
      os.homedir(),
      '.gemini',
      'bin',
      process.platform === 'win32' ? 'agy.exe' : 'agy',
    ),
  ]
  for (const candidate of candidates) {
    if (existsSync(candidate)) {
      return candidate
    }
  }
  return null
}

test('real backend Antigravity filter, App read-only limited_export warnings, Все deduplication, and real transfer capability gating (zero transfer mocks)', async ({
  page,
}) => {
  await pair(page)
  const sharedDir = workspace()
  const baseTemp = path.resolve(
    `${process.env.AGENTS_IDE_E2E_DATA_DIR}-antigravity`,
    randomUUID(),
  )
  const appGeminiDir = path.join(baseTemp, 'gemini-app')
  const cliGeminiDir = path.join(baseTemp, 'gemini-cli')
  mkdirSync(cliGeminiDir, { recursive: true })

  seedAntigravityAppStore(
    appGeminiDir,
    sharedDir,
    'app-conv-e2e-1',
    'Antigravity App диалог E2E',
  )

  // Create real IDE project + chat in the shared workspace folder
  const ideProject = await api(page, 'POST', '/projects', {
    name: 'Antigravity Shared Project',
    workspace_path: sharedDir,
  })
  const ideChat = await api(page, 'POST', `/projects/${ideProject.id}/chats`, {
    title: 'Локальный IDE чат для Antigravity',
  })
  await api(page, 'POST', `/chats/${ideChat.id}/messages`, {
    role: 'user',
    content: 'Проверь сборку и подготовь перенос контекста в Antigravity CLI.',
  })

  const realAgyExe = findRealAgyExecutable()

  // Create real Antigravity CLI and experimental Antigravity App profiles in the live FastAPI backend
  const agyCliProfile = await api(page, 'POST', '/harness_profiles', {
    name: 'Antigravity CLI E2E',
    harness_kind: 'antigravity',
    ...(realAgyExe ? { executable_path: realAgyExe } : {}),
    settings: {
      client_variant: 'cli',
      gemini_dir: cliGeminiDir,
      cloud_code_endpoint: 'http://127.0.0.1:1',
    },
  })
  const agyAppProfile = await api(page, 'POST', '/harness_profiles', {
    name: 'Antigravity App E2E',
    harness_kind: 'antigravity',
    settings: {
      client_variant: 'app',
      gemini_dir: appGeminiDir,
    },
  })

  // Run the real transfer capability probes on both Antigravity CLI (when installed, offline zero-LLM) and App (0 LLM calls)
  if (realAgyExe) {
    const cliCapReport = await api(
      page,
      'POST',
      `/harness_profiles/${agyCliProfile.id}/capabilities/transfer_probe`,
    )
    expect(cliCapReport.transport).toBe('antigravity_acp')
    expect(cliCapReport.transfer_capabilities?.first_message_draft).toBe(
      'verified',
    )
    expect(cliCapReport.transfer_capabilities?.import_with_roles).toBe(
      'unsupported',
    )
  }

  const appCapReport = await api(
    page,
    'POST',
    `/harness_profiles/${agyAppProfile.id}/capabilities/transfer_probe`,
  )
  expect(appCapReport.transport).toBe('antigravity_app')
  expect(appCapReport.transfer_capabilities?.list_sessions).toBe('verified')

  await page.reload()

  // 1. Verify Antigravity filter button appears alongside Agents IDE / Codex / OpenCode / Все
  const switcher = page.getByRole('group', { name: 'Источник проектов' })
  await expect(
    switcher.getByRole('button', { name: 'Agents IDE' }),
  ).toBeVisible()
  await expect(switcher.getByRole('button', { name: 'Codex' })).toBeVisible()
  await expect(switcher.getByRole('button', { name: 'OpenCode' })).toBeVisible()
  await expect(
    switcher.getByRole('button', { name: 'Antigravity' }),
  ).toBeVisible()
  await expect(switcher.getByRole('button', { name: 'Все' })).toBeVisible()

  // 2. Switch to Antigravity filter -> verify profile selector lists both CLI and App profiles
  await switcher.getByRole('button', { name: 'Antigravity' }).click()
  const profileSelect = page.getByLabel('Профиль источника')
  await expect(profileSelect).toBeVisible()
  await expect(profileSelect).toContainText('Antigravity CLI E2E')
  await expect(profileSelect).toContainText('Antigravity App E2E')

  // Select the real Antigravity App profile and inspect its real SQLite project & session
  await profileSelect.selectOption(agyAppProfile.id)
  const agyProjectOption = page.getByRole('option', {
    name: /Проект с пробелами|Antigravity Shared Project/,
  })
  await expect(agyProjectOption).toBeVisible({ timeout: 10_000 })
  await agyProjectOption.click()

  const chatsList = page.getByRole('listbox', { name: 'Диалоги' })
  const appSessionOption = chatsList.getByRole('option', {
    name: /Antigravity App диалог E2E/,
  })
  await expect(appSessionOption).toBeVisible({ timeout: 10_000 })
  await expect(appSessionOption).toContainText('Antigravity App (эксп.)')

  // Open the Antigravity App session -> real backend returns limited_export warning -> ChatView shows warning banner
  await appSessionOption.click()
  await expect(
    page.getByRole('heading', { name: 'Antigravity App диалог E2E' }),
  ).toBeVisible()
  const warningBanner = page.getByRole('status', {
    name: 'Ограничения чтения истории',
  })
  await expect(warningBanner).toBeVisible({ timeout: 10_000 })
  await expect(warningBanner).toContainText('limited_export')

  // 3. Real backend Transfer Wizard: Antigravity App -> Agents IDE (move_chat) MUST show limited_export and block move_chat
  await page.getByRole('button', { name: 'Перенести в…' }).click()
  const appMoveWizard = page.getByRole('dialog')
  await expect(appMoveWizard).toContainText('Перенести чат · Шаг 1 из 3')
  await appMoveWizard.getByLabel('Профиль назначения').selectOption('ide:')

  const appMovePreviewRespPromise = page.waitForResponse(
    (resp) =>
      resp.url().endsWith('/api/transfers/preview') &&
      resp.request().method() === 'POST',
  )
  await appMoveWizard
    .getByRole('button', { name: 'Показать предпросмотр' })
    .click()
  const appMovePreviewResp = await appMovePreviewRespPromise
  expect(appMovePreviewResp.ok()).toBeTruthy()
  const appMovePreviewData = (await appMovePreviewResp.json()) as {
    limited_export?: boolean
    archive_eligible?: boolean
    blocked?: boolean
  }
  expect(appMovePreviewData.archive_eligible).toBe(false)

  await expect(
    appMoveWizard.getByRole('button', { name: 'Подтвердить и запустить' }),
  ).toBeDisabled()
  await appMoveWizard.getByRole('button', { name: 'Закрыть' }).first().click()
  await expect(appMoveWizard).toHaveCount(0)

  // 4. Switch to «Все» mode -> shared folder deduplicated with IDE and Antigravity badges;
  //    creating a new dialog skips Antigravity App profiles with clear hint
  await switcher.getByRole('button', { name: 'Все' }).click()
  const unifiedSharedOption = page.getByRole('option', {
    name: /Antigravity Shared Project/,
  })
  await expect(unifiedSharedOption).toHaveCount(1)
  await expect(unifiedSharedOption).toContainText('IDE')
  await expect(unifiedSharedOption).toContainText('Antigravity')
  await unifiedSharedOption.click()

  await page.getByRole('button', { name: 'Новый диалог' }).click()
  const newChatDialog = page.getByRole('dialog')
  await expect(newChatDialog).toContainText(
    'Профили Antigravity App не поддерживают создание пустых диалогов',
  )
  await expect(newChatDialog).toContainText('Antigravity App E2E')
  await expect(newChatDialog.getByLabel('Профиль')).toContainText(
    'Antigravity CLI E2E (Antigravity)',
  )
  await newChatDialog.getByRole('button', { name: 'Отмена' }).click()

  // 5. Real backend Transfer Wizard: IDE -> Antigravity CLI (move_chat) reflects real capability gating
  //    (blocks move_chat / full_import with zero silent downgrade and zero mocked /api/transfers/* responses)
  await switcher.getByRole('button', { name: 'Agents IDE' }).click()
  await page.getByRole('option', { name: /Antigravity Shared Project/ }).click()
  await expect(
    page.getByRole('heading', { name: 'Локальный IDE чат для Antigravity' }),
  ).toBeVisible()

  await page.getByRole('button', { name: 'Перенести в…' }).click()
  const cliMoveWizard = page.getByRole('dialog')
  await expect(cliMoveWizard).toContainText('Перенести чат · Шаг 1 из 3')
  await cliMoveWizard
    .getByLabel('Профиль назначения')
    .selectOption(`antigravity:${agyCliProfile.id}`)

  const cliPreviewPromise = page.waitForResponse(
    (resp) =>
      resp.url().endsWith('/api/transfers/preview') &&
      resp.request().method() === 'POST',
  )
  await cliMoveWizard
    .getByRole('button', { name: 'Показать предпросмотр' })
    .click()
  const cliPreviewResp = await cliPreviewPromise
  expect(cliPreviewResp.ok()).toBeTruthy()
  const cliPreviewData = (await cliPreviewResp.json()) as {
    available_modes: string[]
    archive_eligible?: boolean
    blocked: boolean
  }
  expect(cliPreviewData.available_modes).not.toContain('full_import')
  expect(cliPreviewData.archive_eligible).toBe(false)

  await expect(cliMoveWizard).toContainText('Agents IDE → Antigravity')
  await expect(cliMoveWizard).toContainText(
    'Полный импорт с историей недоступен',
  )
  await expect(
    cliMoveWizard.getByRole('button', { name: 'Подтвердить и запустить' }),
  ).toBeDisabled()
  await cliMoveWizard.getByRole('button', { name: 'Закрыть' }).first().click()

  // 6. Verify Settings -> Агенты displays discovered Antigravity CLI and App profiles cleanly
  await page.getByRole('button', { name: 'Настройки' }).click()
  await page.getByRole('button', { name: 'Агенты' }).click()
  const harnessList = page.getByRole('list', { name: 'Установленные harness' })
  await expect(harnessList).toBeVisible()
  if (realAgyExe) {
    await expect(harnessList.getByText('CLI · ACP').first()).toBeVisible()
  }
})

test('native chat pending tool permission survives reload, session switch without leak, and resolves cleanly', async ({
  page,
}) => {
  await pair(page)
  const cwd = workspace()
  const baseTemp = path.resolve(
    `${process.env.AGENTS_IDE_E2E_DATA_DIR}-antigravity-perm`,
    randomUUID(),
  )
  const cliGeminiDir = path.join(baseTemp, 'gemini-cli')
  mkdirSync(cliGeminiDir, { recursive: true })

  const realAgyExe = findRealAgyExecutable()
  const project = await api(page, 'POST', '/projects', {
    name: 'Permission Recovery Project',
    workspace_path: cwd,
  })
  const profile = await api(page, 'POST', '/harness_profiles', {
    name: 'Antigravity CLI Recovery',
    harness_kind: 'antigravity',
    ...(realAgyExe ? { executable_path: realAgyExe } : {}),
    settings: {
      client_variant: 'cli',
      gemini_dir: cliGeminiDir,
      cloud_code_endpoint: 'http://127.0.0.1:1',
    },
  })

  const storeId = 'store-agy-recovery'
  const externalProjectId = 'ext-proj-recovery'
  const sessionAId = 'sess-recovery-a'
  const sessionBId = 'sess-recovery-b'
  const nowSec = Math.floor(Date.now() / 1000)

  const sessionA = {
    source_kind: 'antigravity',
    store_id: storeId,
    profile_id: profile.id,
    profile_name: profile.name,
    external_project_id: externalProjectId,
    external_session_id: sessionAId,
    title: 'Recovery Chat A',
    cwd,
    archived: false,
    session_kind: 'main',
    message_count: 1,
    created_at: nowSec,
    updated_at: nowSec,
    metadata: { client_variant: 'cli' },
    provenance: null,
  }
  const sessionB = {
    source_kind: 'antigravity',
    store_id: storeId,
    profile_id: profile.id,
    profile_name: profile.name,
    external_project_id: externalProjectId,
    external_session_id: sessionBId,
    title: 'Recovery Chat B',
    cwd,
    archived: false,
    session_kind: 'main',
    message_count: 0,
    created_at: nowSec - 60,
    updated_at: nowSec - 60,
    metadata: { client_variant: 'cli' },
    provenance: null,
  }

  let turnResolved = false
  const makePendingTurn = () => ({
    turn_id: 'turn-recovery-1',
    profile_id: profile.id,
    session_id: sessionAId,
    store_id: storeId,
    source_kind: 'antigravity',
    status: turnResolved ? 'completed' : 'waiting_permission',
    assistant_text: turnResolved ? 'Инструмент одобрен и выполнен.' : null,
    created_at: nowSec,
    updated_at: nowSec + (turnResolved ? 5 : 1),
    events: [],
    pending_permissions: turnResolved
      ? []
      : [
          {
            request_id: 'req-recovery-1',
            turn_id: 'turn-recovery-1',
            session_id: sessionAId,
            tool_call: {
              toolCallId: 'tool-edit-1',
              title: 'Edit recovery-target.ts',
              description: 'Применить исправление в recovery-target.ts',
            },
            options: [
              {
                optionId: 'allow-once',
                kind: 'allow_once',
                name: 'Разрешить один раз',
              },
              {
                optionId: 'reject-once',
                kind: 'reject_once',
                name: 'Отклонить',
              },
            ],
          },
        ],
  })

  const catalog = await api(page, 'GET', '/catalog/projects?source_filter=ide')
  const projectItem = catalog.items.find(
    (item: { id: string; name: string }) =>
      item.id === project.id || item.name === 'Permission Recovery Project',
  )
  expect(projectItem).toBeTruthy()
  projectItem.sources = [
    {
      source_kind: 'antigravity',
      profile_id: profile.id,
      profile_name: profile.name,
      store_id: storeId,
      external_project_id: externalProjectId,
      binding_status: 'active',
    },
  ]

  await page.route('**/api/catalog/projects?**', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ items: [projectItem], warnings: [] }),
    }),
  )
  await page.route(
    `**/api/harness_profiles/${profile.id}/sessions?**`,
    (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: [sessionA, sessionB],
          has_more: false,
          next_cursor: null,
          warnings: [],
        }),
      }),
  )
  await page.route('**/api/catalog/sessions?**', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        items: [sessionA, sessionB],
        has_more: false,
        next_cursor: null,
        warnings: [],
      }),
    }),
  )

  const sessionABase = `/api/harness_profiles/${profile.id}/sessions/${sessionAId}`
  const sessionBBase = `/api/harness_profiles/${profile.id}/sessions/${sessionBId}`

  await page.route(`**${sessionABase}/messages**`, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        source_kind: 'antigravity',
        store_id: storeId,
        profile_id: profile.id,
        session_id: sessionAId,
        items: turnResolved
          ? [
              {
                ordinal: 0,
                role: 'user',
                text: 'Отредактируй файл',
                created_at: nowSec,
              },
              {
                ordinal: 1,
                role: 'assistant',
                text: 'Инструмент одобрен и выполнен.',
                created_at: nowSec + 5,
              },
            ]
          : [],
        has_more: false,
        next_cursor: null,
        warnings: [],
      }),
    }),
  )
  await page.route(`**${sessionBBase}/messages**`, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        source_kind: 'antigravity',
        store_id: storeId,
        profile_id: profile.id,
        session_id: sessionBId,
        items: [],
        has_more: false,
        next_cursor: null,
        warnings: [],
      }),
    }),
  )
  await page.route(`**${sessionBBase}/turns**`, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify([]),
    }),
  )
  await page.route(`**${sessionABase}/turns**`, async (route) => {
    const req = route.request()
    const url = new URL(req.url())
    if (
      req.method() === 'POST' &&
      url.pathname.includes('/permissions/req-recovery-1')
    ) {
      turnResolved = true
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(makePendingTurn()),
      })
      return
    }
    const body =
      req.method() === 'GET' && url.pathname === `${sessionABase}/turns`
        ? [makePendingTurn()]
        : makePendingTurn()
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(body),
    })
  })

  async function openChat(chatTitle: string) {
    await page
      .getByRole('group', { name: 'Источник проектов' })
      .getByRole('button', { name: 'Antigravity', exact: true })
      .click()
    if (await page.getByLabel('Профиль источника').count()) {
      await page.getByLabel('Профиль источника').selectOption(profile.id)
    }
    await page
      .getByRole('option', {
        name: /Permission Recovery Project|Проект с пробелами/,
      })
      .first()
      .click()
    await page
      .getByRole('listbox', { name: 'Диалоги' })
      .getByRole('option', { name: new RegExp(chatTitle) })
      .click()
  }

  await page.reload()
  await openChat('Recovery Chat A')
  await page
    .getByLabel('Новое сообщение', { exact: true })
    .fill('Отредактируй файл')
  await page.getByRole('button', { name: 'Отправить', exact: true }).click()

  const card = page.getByRole('region', {
    name: 'Запрос разрешения инструмента',
    exact: true,
  })
  await expect(card).toBeVisible()
  await expect(card).toContainText('Edit recovery-target.ts')

  // Reload page -> reopen chat A -> card must be restored immediately from listNativeTurns
  await page.reload()
  await openChat('Recovery Chat A')
  await expect(card).toBeVisible({ timeout: 5000 })
  await expect(card).toContainText('Edit recovery-target.ts')

  // Switch to chat B -> recovered permission from chat A must NOT leak into chat B
  await page
    .getByRole('listbox', { name: 'Диалоги' })
    .getByRole('option', { name: /Recovery Chat B/ })
    .click()
  await expect(
    page.getByRole('heading', { name: 'Recovery Chat B' }),
  ).toBeVisible()
  await expect(card).toHaveCount(0)

  // Switch back to chat A -> card reappears -> approve -> resolves and refreshes messages
  await page
    .getByRole('listbox', { name: 'Диалоги' })
    .getByRole('option', { name: /Recovery Chat A/ })
    .click()
  await expect(card).toBeVisible({ timeout: 5000 })
  await card.getByRole('button', { name: 'Разрешить один раз' }).click()
  await expect(card).toHaveCount(0)
  await expect(
    page.getByText('Инструмент одобрен и выполнен.').first(),
  ).toBeVisible({ timeout: 5000 })
})
