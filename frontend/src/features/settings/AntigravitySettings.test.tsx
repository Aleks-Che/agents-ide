import { isValidElement, type ReactElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { describe, expect, it, vi } from 'vitest'
import type {
  HarnessCapabilityReport,
  HarnessProfile,
  ModelGroup,
} from '../../api/settings'
import { CouncilMemberEditor } from '../planning/CouncilMemberEditor'
import { HarnessCapabilitiesView } from './HarnessCapabilitiesPanel'
import {
  HarnessExecutionSettings,
  NodeHarnessSettings,
  type HarnessExecutionOptions,
} from './HarnessExecutionSettings'
import {
  HarnessProfilesPanel,
  HarnessSettingsForm,
} from './HarnessProfilesPanel'
import { ModelGroupsPanel } from './ModelGroupsPanel'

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

function makeHarnessProfile(
  overrides: Partial<HarnessProfile> = {},
): HarnessProfile {
  return {
    id: 'profile-1',
    name: 'Antigravity CLI',
    harness_kind: 'antigravity',
    executable_path: 'C:/Users/dev/.gemini/bin/agy.exe',
    settings: {
      client_variant: 'cli',
      permission_mode: 'default',
      auto_approve: false,
      sandbox: false,
      default_model: 'gemini-2.5-pro',
    },
    catalog_models: ['gemini-2.5-pro', 'gemini-2.5-flash'],
    catalog_fetched_at: '2026-12-14T06:00:00Z',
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

describe('HarnessCapabilitiesView (Antigravity CLI & App)', () => {
  it('renders antigravity_acp transport, unsupported badge, and CLI notes', () => {
    const report: HarnessCapabilityReport = {
      status: 'ok',
      transport: 'antigravity_acp',
      protocol_version: 1,
      version: '1.5.16',
      tested_at: '2026-12-14T06:00:00Z',
      auth_methods: ['google_oauth'],
      capabilities: {
        prompt: 'verified',
        load_session: 'advertised',
        structured_output: 'unsupported',
        image_prompts: 'unverified',
      },
      notes: [
        'CLI ACP stdio verified against agy.exe 1.5.16',
        'Structured JSON output requires prompt-level validation',
      ],
      transfer_capabilities: {
        list_sessions: 'verified',
        import_with_roles: 'unsupported',
      },
      transfer_notes: ['Direct role import is not supported by CLI'],
      transfer_verified_at: 1765692000,
    }

    const html = renderToStaticMarkup(
      <HarnessCapabilitiesView report={report} />,
    )

    expect(html).toContain('Antigravity CLI (ACP v1)')
    expect(html).not.toContain('Codex App Server')
    expect(html).toContain('1.5.16')
    expect(html).toContain('Проверено')
    expect(html).toContain('Заявлено')
    expect(html).toContain('Не поддерживается')
    expect(html).toContain('Не проверено')
    expect(html).toContain('data-capability-status="unsupported"')
    expect(html).toContain('CLI ACP stdio verified against agy.exe 1.5.16')
    expect(html).toContain(
      'Structured JSON output requires prompt-level validation',
    )
  })

  it('renders antigravity_app transport, unsupported execution states, and schema/experimental notes', () => {
    const report: HarnessCapabilityReport = {
      status: 'ok',
      transport: 'antigravity_app',
      protocol_version: null,
      version: 'app-db-v3',
      tested_at: '2026-12-14T06:00:00Z',
      auth_methods: [],
      capabilities: {
        list_sessions: 'verified',
        read_full_history: 'unverified',
        create_session: 'unsupported',
        send_turn: 'unsupported',
      },
      notes: [
        'Экспериментальный режим Antigravity App: обнаружена схема SQLite user_version=3 (только чтение).',
        'Переменная ANTIGRAVITY_LS_ADDRESS не задана: доступен только read-only каталог сессий.',
      ],
      transfer_capabilities: {
        list_sessions: 'verified',
        create_session: 'unsupported',
        archive_session: 'unsupported',
      },
      transfer_notes: [],
      transfer_verified_at: 1765692000,
    }

    const html = renderToStaticMarkup(
      <HarnessCapabilitiesView report={report} />,
    )

    expect(html).toContain('Antigravity App (экспериментальный)')
    expect(html).not.toContain('Codex App Server')
    expect(html).toContain('Не поддерживается')
    expect(html).toContain('user_version=3')
    expect(html).toContain('ANTIGRAVITY_LS_ADDRESS')
    expect(html).toContain('Экспериментальный режим Antigravity App')
  })

  it('keeps acp and codex_app_server transports accurate', () => {
    const acpHtml = renderToStaticMarkup(
      <HarnessCapabilitiesView
        report={{
          status: 'ok',
          transport: 'acp',
          protocol_version: 2,
          capabilities: { initialize: 'verified' },
        }}
      />,
    )
    const codexHtml = renderToStaticMarkup(
      <HarnessCapabilitiesView
        report={{
          status: 'ok',
          transport: 'codex_app_server',
          capabilities: { initialize: 'verified' },
        }}
      />,
    )

    expect(acpHtml).toContain('ACP v2')
    expect(codexHtml).toContain('Codex App Server')
  })
})

describe('HarnessExecutionSettings & NodeHarnessSettings (Antigravity)', () => {
  it('renders Antigravity permission modes, sandbox toggle, and bypass warning without mislabeling as OpenCode', () => {
    const html = renderToStaticMarkup(
      <HarnessExecutionSettings
        kind="antigravity"
        value={{
          permission_mode: 'bypass',
          auto_approve: true,
          sandbox: true,
        }}
        onChange={vi.fn()}
      />,
    )

    expect(html).toContain('Antigravity · запуск агента')
    expect(html).not.toContain('OpenCode')
    expect(html).toContain('По умолчанию (подтверждение инструментов)')
    expect(html).toContain('Принимать правки автоматически')
    expect(html).toContain('Только планирование (read-only)')
    expect(html).toContain('Полный доступ (--dangerously-skip-permissions)')
    expect(html).toContain('Изолированный терминальный sandbox (--sandbox)')
    expect(html).toContain('role="alert"')
    expect(html).toContain('--dangerously-skip-permissions')
  })

  it('omits bypass warning in default mode and updates sandbox toggle via onChange', () => {
    const onChange = vi.fn<(next: HarnessExecutionOptions) => void>()
    const tree = HarnessExecutionSettings({
      kind: 'antigravity',
      value: {
        permission_mode: 'default',
        auto_approve: false,
        sandbox: false,
      },
      onChange,
    })

    const html = renderToStaticMarkup(tree)
    expect(html).not.toContain('role="alert"')

    const checkboxes = collectElements(
      tree,
      (el) => el.type === 'input' && el.props.type === 'checkbox',
    )
    expect(checkboxes).toHaveLength(2)

    const sandboxCheckbox = checkboxes[1]
    const handleChange = sandboxCheckbox.props.onChange as (event: {
      target: { checked: boolean }
    }) => void
    handleChange({ target: { checked: true } })

    expect(onChange).toHaveBeenCalledWith({
      permission_mode: 'default',
      auto_approve: false,
      sandbox: true,
    })
  })

  it('NodeHarnessSettings exposes Antigravity alongside Codex and OpenCode with default permission_mode', () => {
    const onChange =
      vi.fn<(next: Record<string, HarnessExecutionOptions>) => void>()
    const tree = NodeHarnessSettings({
      value: {
        antigravity: {
          permission_mode: 'plan',
          auto_approve: false,
          sandbox: true,
        },
      },
      onChange,
    })

    const html = renderToStaticMarkup(tree)
    expect(html).toContain('Свои настройки Codex')
    expect(html).toContain('Свои настройки OpenCode')
    expect(html).toContain('Свои настройки Antigravity')
    expect(html).toContain('Antigravity · запуск агента')
    expect(html).toContain('Изолированный терминальный sandbox (--sandbox)')

    const emptyTree = NodeHarnessSettings({ value: {}, onChange })
    const labels = collectElements(emptyTree, (el) => el.type === 'label')
    const agyLabel = labels.find((label) =>
      extractText(label).includes('Свои настройки Antigravity'),
    )
    expect(agyLabel).toBeDefined()
    const agyCheckbox = collectElements(
      agyLabel,
      (el) => el.type === 'input' && el.props.type === 'checkbox',
    )[0]
    const toggle = agyCheckbox.props.onChange as (event: {
      target: { checked: boolean }
    }) => void
    toggle({ target: { checked: true } })

    expect(onChange).toHaveBeenCalledWith({
      antigravity: {
        permission_mode: 'default',
        auto_approve: true,
        sandbox: false,
      },
    })
  })
})

describe('HarnessProfilesPanel & HarnessSettingsForm (Antigravity CLI vs App)', () => {
  it('displays Antigravity CLI and Antigravity App (experimental) distinctly without mislabeling as OpenCode', () => {
    const client = createTestQueryClient()
    const cliProfile = makeHarnessProfile({
      id: 'agy-cli',
      name: 'Antigravity CLI',
      executable_path: 'C:/tools/agy.exe',
      settings: {
        client_variant: 'cli',
        permission_mode: 'default',
        default_model: 'gemini-2.5-pro',
      },
    })
    const appProfile = makeHarnessProfile({
      id: 'agy-app',
      name: 'Antigravity App (экспериментальный)',
      executable_path: 'C:/tools/language_server.exe',
      settings: {
        client_variant: 'app',
        permission_mode: 'default',
      },
    })
    const codexProfile = makeHarnessProfile({
      id: 'codex-1',
      name: 'Codex',
      harness_kind: 'codex',
      executable_path: 'C:/tools/codex.exe',
      settings: { default_model: 'gpt-5-codex' },
    })

    client.setQueryData(
      ['installed_harnesses'],
      [codexProfile, cliProfile, appProfile],
    )

    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <HarnessProfilesPanel />
      </QueryClientProvider>,
    )

    expect(html).toContain('aria-label="Codex"')
    expect(html).toContain('aria-label="Antigravity CLI"')
    expect(html).toContain('aria-label="Antigravity App (экспериментальный)"')
    expect(html).toContain('CLI · ACP')
    expect(html).toContain('App · Экспериментальный')
    expect(html).toContain('Модель по умолчанию · gemini-2.5-pro')
    expect(html).toContain('Режим каталога (только чтение · экспериментально)')
    expect(html).not.toContain('aria-label="OpenCode"')
  })

  it('renders Antigravity CLI settings form with client_variant, dirs, and execution settings', () => {
    const client = createTestQueryClient()
    const cliProfile = makeHarnessProfile({
      id: 'agy-cli',
      settings: {
        client_variant: 'cli',
        permission_mode: 'accept-edits',
        auto_approve: true,
        sandbox: true,
        gemini_dir: 'D:/custom-gemini',
        app_data_dir: 'antigravity-cli',
        default_model: 'gemini-2.5-pro',
      },
    })

    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <HarnessSettingsForm
          initial={cliProfile}
          catalogError={null}
          onClose={vi.fn()}
          onReload={vi.fn()}
        />
      </QueryClientProvider>,
    )

    expect(html).toContain('Antigravity CLI · настройки')
    expect(html).toContain('CLI (ACP)')
    expect(html).toContain('App (экспериментальный)')
    expect(html).toContain('D:/custom-gemini')
    expect(html).toContain('placeholder="antigravity-cli"')
    expect(html).toContain('Antigravity · запуск агента')
    expect(html).toContain('Изолированный терминальный sandbox (--sandbox)')
    expect(html).not.toContain('ANTIGRAVITY_LS_ADDRESS')
    expect(html).not.toContain('Прямое изменение базы данных Antigravity App')
  })

  it('renders Antigravity App settings form with ls_address hint, DB mutation notice, and no ACP execution settings', () => {
    const client = createTestQueryClient()
    const appProfile = makeHarnessProfile({
      id: 'agy-app',
      name: 'Antigravity App (экспериментальный)',
      executable_path: null,
      settings: {
        client_variant: 'app',
        ls_address: 'http://127.0.0.1:41900',
      },
      catalog_models: [],
    })

    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <HarnessSettingsForm
          initial={appProfile}
          catalogError={null}
          onClose={vi.fn()}
          onReload={vi.fn()}
        />
      </QueryClientProvider>,
    )

    expect(html).toContain('Antigravity App (экспериментальный) · настройки')
    expect(html).toContain('placeholder="antigravity"')
    expect(html).toContain('ANTIGRAVITY_LS_ADDRESS')
    expect(html).toContain('http://127.0.0.1:41900')
    expect(html).toContain('режиме каталога только для чтения')
    expect(html).toContain(
      'Прямое изменение базы данных Antigravity App отключено',
    )
    expect(html).not.toContain('Antigravity · запуск агента')
    expect(html).not.toContain('OpenCode · настройки')
  })
})

describe('ModelGroupsPanel & Council copy (Antigravity)', () => {
  it('renders Antigravity profile names in ModelGroupsPanel without mislabeling as OpenCode', () => {
    const client = createTestQueryClient()
    const cliProfile = makeHarnessProfile({ id: 'agy-cli' })
    const group: ModelGroup = {
      id: 'grp-1',
      name: 'Antigravity Group',
      kind: 'agent',
      description: 'Test group',
      revision: 1,
      version: 1,
      archived: false,
      created_at: '2026-12-14T06:00:00Z',
      updated_at: '2026-12-14T06:00:00Z',
      members: [
        {
          id: 'mem-1',
          member_index: 0,
          enabled: true,
          harness_profile_id: 'agy-cli',
          provider_connection_id: null,
          model_id: 'gemini-2.5-pro',
          params: {},
          schedule: null,
          revision: 1,
          updated_at: '2026-12-14T06:00:00Z',
        },
      ],
    }

    client.setQueryData(
      ['model_groups', { kind: 'agent', includeArchived: false }],
      [group],
    )
    client.setQueryData(
      ['harness_profiles', { includeArchived: true }],
      [cliProfile],
    )

    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <ModelGroupsPanel />
      </QueryClientProvider>,
    )

    expect(html).toContain('Antigravity CLI')
    expect(html).not.toContain('OpenCode')
  })

  it('mentions Antigravity in CouncilMemberEditor agent options and hint', () => {
    const html = renderToStaticMarkup(
      <CouncilMemberEditor
        spec={{
          role: 'participant',
          selection: {
            kind: 'direct',
            model_id: 'gemini-2.5-pro',
            harness_profile_id: 'agy-cli',
          },
        }}
        title="Участник 1"
        onChange={vi.fn()}
        resources={{
          providers: [],
          harnesses: [makeHarnessProfile({ id: 'agy-cli' })],
          groups: [],
        }}
      />,
    )

    expect(html).toContain('Агент (Codex / OpenCode / Antigravity)')
    expect(html).toContain('Antigravity CLI в режиме планирования (plan)')
  })
})
