import { HARNESS_KIND_LABELS, type HarnessKind } from '../../api/native_chats'

export type HarnessExecutionOptions = {
  permission_mode?: string
  auto_approve?: boolean
  approval_policy?: string
  sandbox?: boolean
}

const HARNESS_MODES: Record<
  HarnessKind,
  ReadonlyArray<readonly [string, string]>
> = {
  codex: [
    ['read_only', 'Только чтение'],
    ['workspace_write', 'Изменение файлов проекта'],
    ['full_access', 'Полный доступ к компьютеру'],
  ],
  opencode: [
    ['native', 'Как в OpenCode — инструменты и разрешения'],
    ['no_tools', 'Без инструментов — только переданный контекст'],
  ],
  antigravity: [
    ['default', 'По умолчанию (подтверждение инструментов)'],
    ['accept-edits', 'Принимать правки автоматически'],
    ['plan', 'Только планирование (read-only)'],
    ['bypass', 'Полный доступ (--dangerously-skip-permissions)'],
  ],
}

const HARNESS_HINTS: Record<HarnessKind, string> = {
  codex:
    'При автоодобрении агент работает без запросов подтверждения в выбранном режиме доступа. В режиме проекта запись ограничена проектом, сеть отключена.',
  opencode:
    'Автоодобрение подтверждает запросы OpenCode. Явные запреты из его настроек сохраняются.',
  antigravity:
    'Режим доступа передаётся в Antigravity CLI (ACP). При автоодобрении запросы разрешений подтверждаются автоматически в рамках выбранного режима.',
}

const DEFAULT_NODE_PERMISSION_MODE: Record<HarnessKind, string> = {
  codex: 'workspace_write',
  opencode: 'native',
  antigravity: 'default',
}

export function HarnessExecutionSettings({
  kind,
  value,
  onChange,
  disabled = false,
}: {
  kind: HarnessKind
  value: HarnessExecutionOptions
  onChange: (value: HarnessExecutionOptions) => void
  disabled?: boolean
}) {
  const modes = HARNESS_MODES[kind]
  const currentMode = value.permission_mode ?? modes[0][0]
  const auto =
    value.auto_approve ??
    (kind === 'codex' && (value.approval_policy ?? 'never') === 'never')
  return (
    <fieldset className="harness-execution-settings" disabled={disabled}>
      <legend>{HARNESS_KIND_LABELS[kind]} · запуск агента</legend>
      <label>
        Режим доступа
        <select
          value={currentMode}
          onChange={(event) =>
            onChange({ ...value, permission_mode: event.target.value })
          }
        >
          {modes.map(([id, label]) => (
            <option key={id} value={id}>
              {label}
            </option>
          ))}
        </select>
      </label>
      <label className="checkbox-row">
        <input
          type="checkbox"
          checked={auto}
          disabled={kind === 'opencode' && currentMode === 'no_tools'}
          onChange={(event) =>
            onChange({ ...value, auto_approve: event.target.checked })
          }
        />
        Автоматически одобрять действия
      </label>
      {kind === 'antigravity' ? (
        <label className="checkbox-row">
          <input
            type="checkbox"
            checked={Boolean(value.sandbox)}
            onChange={(event) =>
              onChange({ ...value, sandbox: event.target.checked })
            }
          />
          Изолированный терминальный sandbox (--sandbox)
        </label>
      ) : null}
      <p className="hint">{HARNESS_HINTS[kind]}</p>
      {kind === 'codex' && currentMode === 'full_access' ? (
        <p className="hint">
          Агент сможет выполнять команды, обращаться к сети и изменять файлы за
          пределами проекта.
        </p>
      ) : null}
      {kind === 'antigravity' && currentMode === 'bypass' ? (
        <div className="panel-warning" role="alert">
          <p>
            Внимание: режим полного доступа (--dangerously-skip-permissions)
            разрешает Antigravity CLI выполнять команды и изменять файлы без
            подтверждения.
          </p>
        </div>
      ) : null}
    </fieldset>
  )
}

export function NodeHarnessSettings({
  value,
  onChange,
}: {
  value: Record<string, HarnessExecutionOptions>
  onChange: (value: Record<string, HarnessExecutionOptions>) => void
}) {
  return (
    <section>
      <strong>Настройки harness для этого узла</strong>
      <p className="hint">
        По умолчанию используются общие настройки. Для группы каждый тип harness
        настраивается отдельно.
      </p>
      {(['codex', 'opencode', 'antigravity'] as const).map((kind) => (
        <div key={kind}>
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={!!value[kind]}
              onChange={(event) => {
                const next = { ...value }
                if (event.target.checked)
                  next[kind] = {
                    permission_mode: DEFAULT_NODE_PERMISSION_MODE[kind],
                    auto_approve: true,
                    ...(kind === 'antigravity' ? { sandbox: false } : {}),
                  }
                else delete next[kind]
                onChange(next)
              }}
            />
            Свои настройки {HARNESS_KIND_LABELS[kind]}
          </label>
          {value[kind] ? (
            <HarnessExecutionSettings
              kind={kind}
              value={value[kind]}
              onChange={(options) => onChange({ ...value, [kind]: options })}
            />
          ) : null}
        </div>
      ))}
    </section>
  )
}
