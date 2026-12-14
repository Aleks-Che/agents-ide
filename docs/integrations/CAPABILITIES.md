# Проверка интеграций — этап 0

## Структурированный pipeline, 19.09.2026

Позднее, по указанию пользователя, тот же pipeline/single_agent прошёл с настоящей
бесплатной `opencode/ling-3.0-flash-fin-free` через штатный Zen provider: три AgentTask,
три разных native sessions, три валидных JSON-ответа, все процессы остановлены.
Обычный LLMRequest остался локальным: free Zen отклоняет прямой API вызов вне OpenCode.
[Результат](fixtures/2026-09-19-zen-runtime.json). Разрешённая запись и полный MVP
этой проверкой не подтверждены; ранний проход ниже был полностью синтетическим.

OpenCode 1.18.31 выполнил production pipeline с двумя AgentTask и LLMRequest,
а также отдельный single_agent Run. Проверены три разные native sessions,
валидный структурированный JSON, переключение агентной группы после недоступной
модели и LLM-группы после HTTP 401. Все процессы завершены. Provider локальный
синтетический, внешних модельных вызовов **0**; это подтверждение транспорта,
не качества/доступности внешних моделей или разрешённой записи.
[Отчёт](fixtures/2026-09-19-native-runtime.json),
[воспроизведение и открытые условия](../operations/ACCEPTANCE_2026_09_19.md).

Повторно прошли native provider auth OpenCode 1.18.31 и private sandbox Codex
0.153.4: чтение контекста разрешено, соседний synthetic `.env` и запись запрещены.
B-001/B-002 и полная межharness-приёмка сохраняются.

## Переключение провайдеров, 19.09.2026

Завершившаяся ошибка провайдера в OpenCode/Codex передаёт работу следующему
участнику группы независимо от HTTP-кода, имени native error и `isRetryable`.
Это включает HTTP 400 с `Connection prematurely closed BEFORE response`, ошибки
авторизации, квоты, обрыв транспорта и повреждённый ответ. Перед передачей runner
подтверждает остановку дерева процессов; файлы, последние действия и доступная
история сессии сохраняются. При неподтверждённой остановке новый агент не запускается.

В группах LLM завершившийся запрос с ошибкой также переключается вперёд, включая
HTTP 4xx/5xx, ошибку внутри HTTP 200, timeout и некорректный ответ. Возможные затраты
не объявляются нулевыми: разрешение переключиться сохраняется отдельно от `no_effect`.
Council использует тот же признак. Успешный ответ по-прежнему проверяется по схеме.
STOP/PAUSE и запрос разрешения на инструмент не вызывают переключение провайдера.
После перебора участников группа переходит в `model_group_exhausted`; повторного
обхода нет. Курсор следующего участника сохраняется вместе с результатом попытки.

Регрессии: `test_provider_fallback.py`, `test_stage6a_review.py`,
`test_stage6b_codex.py`, `test_stage7_real_llm_run.py`.

## Актуализация 17.09.2026

Нативный Council на Windows реализован с отдельными сессиями и одинаковым фиксированным
контекстом. Codex gpt-5.6-sol и OpenCode MiniMax-M3 вернули два принятых черновика;
локальный HTTP-merger создал итоговую ревизию. Полностью нативный merger пока не
проверен. Три разрешённых внешних вызова израсходованы, включая первый отказ Codex
invalid_json_schema; строгая схема исправлена перед успешным повтором.
[Отчёт](fixtures/2026-09-17-native-council.json).

Codex 0.153.4 command/exec с production private ACL подтвердил чтение разрешённого
контекста и отказ читать соседний synthetic .env или писать внутри/снаружи cwd.
Проверка не вызывает модель. Первый запуск требует однократного повтора безвредной
команды только при известной Windows 267. [Fixture](fixtures/2026-09-17-council-private-sandbox.json).
OpenCode использует --pure и запрет всех инструментов; автономная запись не разрешена.

Native provider 401 проверен через реальный OpenCode с локальным провайдером: отсутствие
вывода, пустые parts и нулевая usage дают безопасный provider_unauthorized; после
генерации ошибка не доказывает отсутствие эффектов. С 19.09 такой завершившийся
отказ разрешает передачу работы следующему агенту с сохранением изменений.
[Fixture](fixtures/2026-09-17-opencode-provider-auth.json).
Raw native envelopes теперь сохраняются после очистки. Per-model effort catalog
проверяется целиком; native auth/config fingerprint инвалидирует устаревшие сведения
и dispatch. Каталог не доказывает оплату, фактическую доступность модели или write capability.

B-001/B-002, полная capability-матрица и реальная матрица ошибок остаются открытыми.
Подробные результаты Windows/Linux/UI — в [журнале](../IMPLEMENTATION_LOG.md).
Прежние наблюдения ниже сохранены с их исходными границами.

Дата: 2026-09-14. Среда: Windows 10 22H2 x64, build 19045, Python 3.12.7, Node 22.20.0, npm 11.10.0, uv 0.9.15, Git 2.39.1.windows.1. Рабочая область — одноразовый локальный Git-репозиторий. Пользовательские проекты и настройки harness не изменялись.

Машиночитаемые наблюдения: [smoke](fixtures/2026-09-14-windows.json) и [permission/auth/recovery](fixtures/2026-09-14-controls.json). `supported` означает конкретное наблюдение указанной версии; `unverified` не означает отсутствия возможности. Synthetic fixtures не объявляются реальной интеграцией. Этап 0 завершён как проверка контрактов и решение go/no-go; неизвестные возможности не получают разрешение на исполнение.

| Возможность | Codex 0.153.4 | OpenCode 1.18.30 |
| --- | --- | --- |
| Транспорт | supported: stdio initialize/initialized | supported: HTTP, выделенный server с Basic auth |
| Каталог моделей | supported: model/list, 6 моделей | supported: /provider, выбранный ID присутствует |
| Выбранная модель | gpt-5.6-sol | minimax-coding-plan/MiniMax-M3 |
| Отдельная сессия | supported: thread/start | supported: POST /session |
| Реальный ответ модели | supported: turn/completed, без ошибки | supported: message, текст без ошибки |
| События | supported: lifecycle/item/delta | supported: SSE server.connected; полный поток model delta ещё не проверен |
| Продолжение по явному ID | supported: thread/resume, тот же ID и следующий turn | supported: после перезапуска server та же сессия и успешный второй ответ |
| Прерывание активной работы | supported в control probe: после первой delta interrupt → interrupted | supported: abort=true, затем idle |
| Ошибка авторизации | supported: отдельный пустой CODEX_HOME → auth_required | supported только для локального server: без credentials → 401; provider auth failure unverified |
| Permission/waiting_input | supported: commandExecution/requestApproval → decline, файл не создан | supported: bash permission → reject, ответ принят |
| Восстановление после закрытия транспорта и процесса | supported для завершённой сессии: ID и 1 turn восстановлены | supported для завершённой сессии: ID, 2 сообщения и новый ответ |
| Восстановление незавершённого внешнего действия | unverified | unverified |
| Изоляция агентной записи | unverified | unverified |

## Решение go/no-go

- **Этап 1: go.** Контракты зафиксированы, Windows-прототипы и приложение проходят локальные проверки.
- **Транспорт обоих адаптеров: go** для разработки интеграции. Положительный ответ модели проверен отдельно от CLI версии и наличия конфигурации.
- **Первый harness для 6A — OpenCode**, поскольку на этой машине подтверждены модель, HTTP/SSE, abort, permission/reject и продолжение после перезапуска, а server работает внутри проверенного Job. Codex выбран для 6B; его базовый протокол также прошёл проверки.
- **Автономные роли с записью: no-go для обоих**, пока не подтверждены границы разрешённых записей и восстановление незавершённого внешнего действия. Проверка отказа permission не доказывает изоляцию разрешённой записи. Эти capability gates должны быть закрыты до соответствующих ролей 6A/6B.

## Сверка протоколов

Для Codex извлечена JSON Schema именно установленной версии командой `codex app-server generate-json-schema --out <temp-dir>`. Проверены методы initialize, model/list, thread/start, thread/resume, turn/start и поля sandbox/approvalPolicy по [официальному App Server](https://learn.chatgpt.com/docs/app-server). Схема генерируется локально; большой полный bundle в репозиторий не включён.

Для OpenCode прочитана фактическая `/doc` OpenAPI запущенного server и сверены health, provider, session, message, event, abort с [OpenCode Server](https://opencode.ai/docs/server/). У установленной версии CLI default port=0, в документации приведён 4096: probe задаёт явный свободный порт, приложение не полагается на этот default. `--pure` отключает внешние плагины только в тестовом процессе.

## Отображение ошибок

Permission-запрос → `waiting_input(permission_required)` с external request ID и допустимыми действиями. Отсутствующая авторизация → `waiting_input(auth_required)`, потеря DPAPI → `secret_unavailable`. Разрыв после отправки без доказанного финала → `recovering`, затем при недостатке evidence `waiting_input(unknown_external_result)`. Повтор запроса автоматически не разрешается. Permission roundtrip подтверждён, но доменная машина ожидания реализуется в этапах 5/6. Восстановление завершённой истории не разрешает повтор незавершённой операции.

## Повторение probe

Команда делает реальные запросы к выбранным моделям и может расходовать их лимиты. Из корня репозитория после установки backend:

```powershell
backend/.venv/Scripts/python.exe scripts/probe_integrations.py `
  --opencode 'C:/path/to/opencode.exe' `
  --codex-model gpt-5.6-sol `
  --opencode-model minimax-coding-plan/MiniMax-M3 `
  --output docs/integrations/fixtures/new-observation.json
```

Нужен настоящий `opencode.exe`, а не PowerShell-обёртка. Существующий файл результата не перезаписывается. Output содержит только разрешённые метаданные; session IDs, пути пользователя, prompts, тексты ответов и credentials не сохраняются. Codex и OpenCode закрываются после probe. Ошибка/тайм-аут сохраняется как наблюдение, без автоматического повторного платного запроса.

Control probe повторяется командой `backend/.venv/Scripts/python.exe scripts/probe_controls.py --opencode 'C:/path/to/opencode.exe' --output <new-file.json>`. Он запрашивает разрешение только на синтетическое действие и всегда отказывает, проверяет завершённую историю после перезапуска, отдельно запускает Codex без сохранённой авторизации. Первый smoke получил тайм-аут Codex interrupt; после ожидания фактической delta и сохранения раннего terminal notification control probe подтвердил `interrupted`. Исходное наблюдение оставлено для воспроизводимости.

Оставшиеся gates 6A/6B: provider auth failure OpenCode, восстановление незавершённой операции, отрицательные проверки записи за пределами workspace. До их проверки соответствующие возможности остаются `unverified`; no-go автономной записи зафиксирован, а не заменён fake-проверкой.

## Ревью интеграции 6A — 2026-09-15

Установленный OpenCode 1.18.30 проверен через новый адаптер: session/message/SSE delta,
resume по native ID и directory с кириллицей. Модель заменена локальным HTTP-провайдером,
платных вызовов нет. [Наблюдение](fixtures/2026-09-15-stage6a.json) и
[границы реализации](../architecture/OPENCODE_RUNTIME.md). Предыдущий no-go разрешённой
автономной записи сохраняется; no_tools и успешный транспорт не закрывают этот gate.


## Ревью интеграции 6B — 2026-09-16

Codex App Server адаптер сверён с JSON Schema установленного **0.153.4**.
В отдельном временном CODEX_HOME и workspace реально проверены initialize,
пагинированный model/list (6 моделей), создание пустой read-only сессии и остановка
процесса. **Вызовов модели — 0**, пользовательский CODEX_HOME не подключался.
[Наблюдение](fixtures/2026-09-16-stage6b.json),
[контракт и ограничения](../architecture/CODEX_RUNTIME.md).

Strict fixture проверяет остальные transport/Runner сценарии: durable IDs,
разделение ролей, pause/resume, decline approvals, unknown после stop/обрыва и
cleanup принадлежащей группы. Эти проверки не подтверждают реальную модель,
изолированную запись или межharness fallback. Полная приёмка 6B остаётся открытой.

## Приёмка этапа 12 — 2026-09-16

Повторены реальные [smoke](fixtures/2026-09-16-stage12-smoke.json) и
[control probes](fixtures/2026-09-16-stage12-controls.json) на одноразовом Git-каталоге,
с `gpt-5.6-sol` и `minimax-coding-plan/MiniMax-M3`.
Оба harness вернули ответ модели. OpenCode подтвердил abort в smoke, permission/reject
и продолжение той же завершённой сессии после перезапуска в control probe.
Codex подтвердил read-only ответ, thread/resume, permission/decline без создания файла,
восстановление завершённой истории и interrupt после появления delta.

Быстрый Codex interrupt в smoke завершился `Empty`; исходная fixture сохранена.
Контрольный probe ожидал фактическую delta и получил `interrupted`. Отдельный Codex
auth probe снова завершился `Empty`: ошибка отсутствующей авторизации в этом проходе
остаётся unverified. Ошибка Basic auth локального OpenCode server не доказывает
отказ credentials его provider. Автономная запись, восстановление незавершённого
внешнего действия и реальный межharness fallback этими probes не подтверждены.

## Межharness перенос чатов — этап 0, 13.12.2026

Проверены установленные **codex-cli 0.177.4** и **opencode v2.3.0** на Windows 10 x64 (Python 3.12.7)
в полностью изолированных временных профилях (`CODEX_HOME`, `XDG_*`, одноразовые Git-каталоги,
отдельный SQLite `data_dir`) с локальным синтетическим OpenAI-compatible провайдером на `127.0.0.1`
(`/v1/responses` и `/v1/chat/completions`). Внешних вызовов модели — **0**; пользовательские каталоги
harness не читались и не изменялись; `git status` всех тестовых каталогов остался чистым.
Наблюдение: [2026-12-13-harness-transfer-stage0.json](fixtures/2026-12-13-harness-transfer-stage0.json),
воспроизведение: `backend/.venv/Scripts/python.exe scripts/probe_harness_transfer.py --output <new.json>`.

### Проверенные контракты и ограничения протоколов

- **Codex 0.177.4 (App Server JSON-RPC stdio):**
  - В обычной схеме (110 методов) подтверждены `thread/list`, `thread/read`, `thread/turns/list`,
    `thread/items/list`, `thread/start`, `thread/resume`, `thread/inject_items`, `thread/archive`,
    `thread/unarchive`, `thread/fork`, `thread/name/set`, `thread/delete`.
  - В `--experimental` (194 метода) находятся `project/list`, `project/create`, `project/import`;
    без `capabilities: {experimentalApi: true}` в `initialize` сервер возвращает `-32600`.
    Пустые проекты создаются (`recencyAt: null`) и сохраняются после перезапуска. `project/import`
    привязывает только существующие `thread.id` Codex (чужой/несуществующий ID даёт `-32602`) и не
    является импортом сторонней истории.
  - Постраничное чтение `thread/list` (`nextCursor`/`backwardsCursor`), `thread/turns/list`
    (`itemsView: "full"`, `sortDirection: "asc"`) и `thread/items/list` подтверждено; одинаковые
    названия через `thread/name/set` разрешены. Нюанс: потоки, созданные через `app-server`, имеют
    `source: "vscode"`, поэтому фильтр `sourceKinds: ["appServer"]` их не возвращает.
  - `thread/inject_items` принимает сырые Responses API `message`-элементы (0 вызовов модели),
    переживает перезапуск `app-server` и доставляет все реплики (роли `user`/`assistant`, код,
    Unicode) в модель на следующем `turn/start`. **Ограничение:** внедрённые элементы не возвращаются
    в `thread/read`, `thread/turns/list` и `thread/items/list` ни до, ни после перезапуска/хода,
    а поток без первого реального хода отсутствует в `thread/list` (появляется там только после
    первого завершённого `turn/start`, при этом `thread/read` и `thread/resume` по `threadId` работают).
  - `thread/archive` и `thread/unarchive` обратимы и сохраняются после перезапуска; последующие
    `thread/resume` и `turn/start` проходят. Обычный `thread/fork` (`forkedFromId`) и
    `attachToSource: true` (`attachedToThreadId`) при архивировании родителя не каскадировались;
    каскад для `subAgentThreadSpawn` в этом прогоне `unverified`.
- **OpenCode v2.3.0 (HTTP v2 `/api/*`, CLI, ACP):**
  - **Изменение относительно v1.18:** OpenAPI находится по `/openapi.json` (139 маршрутов),
    все REST-пути перенесены под `/api/*` (`/api/info`, `/api/project`, `/api/session`,
    `/api/session/{sessionID}/message`, `/prompt`, `/synthetic`, `/fork`, `/interrupt`,
    `/api/experimental/session/import`, `/api/experimental/session/{sessionID}/export`);
    прежние `/session`, `/global/health`, `/doc` отсутствуют, флаг `serve --pure` удалён.
    Basic auth на `/api/*` возвращает `401` без учётных данных.
  - `POST /api/experimental/session/import` (и CLI `opencode session import --server <url> --directory <dir>`)
    выполняет полноценный импорт с сохранением ролей `user`/`assistant`, порядка, блоков кода,
    Unicode и связи `parentID` (0 вызовов модели), переживает перезапуск сервера, виден в
    `opencode acp` (`session/list` и `session/load` с реплеем `user_message_chunk`/`agent_message_chunk`)
    и полностью доходит до модели на следующем `/prompt`.
  - **Нюансы OpenCode v2:**
    1. Импорт **сохраняет переданный `info.id`** (`^ses`), а не генерирует новый: вызывающая сторона
       обязана создавать свежий `ses_*` ID. При конфликте ID HTTP возвращает `409 ConflictError`,
       тогда как CLI `opencode session import` пишет `Session already exists` в stderr и выходит с кодом `0`.
    2. `PATCH /api/session/{id}` с `{"archived": true/false}` (`204`) обратим и переживает перезапуск,
       не каскадируется на `fork` и `parentID`-дочерние сессии; но `GET /api/session` без параметра
       `archived` возвращает **и активные, и архивные** сессии (нужен явный `archived=false` / `archived=true`).
    3. `GET /api/session/{id}/message` возвращает `400 InvalidCursorError`, если передавать `order`
       вместе с `cursor` (направление уже закодировано внутри курсора); список включает служебные
       маркеры `type: "idle"`.
    4. `POST /api/session/{id}/synthetic` с `resume: false` (0 вызовов модели) кладёт контекст в
       `/inbox` (до первого хода в `/message` его нет), переживает перезапуск и доставляется в модель
       (и попадает в `/message` как `type: "synthetic"`) при первом `/prompt`.
- **Agents IDE (локальный SQLite `Project`/`Chat`/`Message`):**
  - `archive_chat` поддерживает обратимое архивирование с оптимистичной проверкой `expected_version`
    (`version_conflict`) и защитой от активных Run.
  - Ограничение уникальности `uq_chats_project_title` отклоняет дублирующиеся заголовки внутри одного
    проекта (`conflict`) — при импорте требуется суффикс заголовка.
  - Быстрая пакетная вставка через `add_message()` на Windows может давать одинаковый `created_at`
    в пределах тика часов и перемешивать порядок по случайному UUIDv4 `id`; массовый импорт в SQLite
    обязан задавать строго монотонный `created_at` (или отдельный порядковый ключ).

### Матрица возможностей и go/no-go (codex-cli 0.177.4 ↔ opencode v2.3.0 ↔ Agents IDE)

| Направление | `full_import` | `context_handoff` | `first_message_draft` | `archive_and_restore` (источник) | Основание |
| --- | --- | --- | --- | --- | --- |
| Codex → OpenCode | **go** | **go** | **go** | **go** (с оговоркой) | `POST /api/experimental/session/import` со свежим `ses_*` ID; роли, порядок, перезапуск, ACP и вход модели подтверждены. У Codex `subAgentThreadSpawn`-каскад `unverified`. |
| OpenCode → Codex | **no-go** | **go** (с оговоркой) | **go** | **go** | `thread/inject_items` невидим в UI/API истории и `thread/list` до 1-го хода, но доставляет контекст модели после перезапуска; архив OpenCode обратим. |
| Agents IDE → OpenCode | **go** | **go** | **go** | **go** | Тот же `POST /api/experimental/session/import` / `/synthetic`; `archive_chat` с `expected_version` обратим. |
| OpenCode → Agents IDE | **go** | **go** | **go** | **go** | SQLite `Chat`/`Message` с монотонным `created_at` и суффиксом дублей заголовков; архив OpenCode обратим. |
| Agents IDE → Codex | **no-go** | **go** (с оговоркой) | **go** | **go** | Те же ограничения `thread/inject_items` (только контекст модели; полная история остаётся в IDE). |
| Codex → Agents IDE | **go** | **go** | **go** | **go** (с оговоркой) | Постраничное чтение Codex → SQLite с монотонным `created_at` и суффиксом дублей; у Codex `subAgentThreadSpawn`-каскад `unverified`. |

### Сквозная верификация реализации (этапы 1–5, 13.12.2026)

- **Production-адаптеры на реальных бинарниках (изолированные профили, 0 вызовов внешних LLM):**
  - `OpenCodeCatalogAdapter` против `opencode.exe v2.3.0` (`test_live_opencode_catalog_adapter_isolated`, `test_defect5_live_opencode_managed_turn_persists_user_and_assistant_reply`, `test_defect_c_live_opencode_long_turn_over_60s_completes_and_persists`, `test_defect_d_opencode_create_session_persists_marker_mock_and_live`): подтверждены `list_projects`, `create_session` (с персистентным `metadata.agents_ide_marker`), `import_transcript` (с полем `model` в `assistant`-сообщениях и свежими `ses_*`/`msg_*` ID), повторная проверка через отдельное HTTP-соединение (`verify_session`), `find_by_marker` между отдельными процессами, `inject_context` (`/api/session/{id}/synthetic`, `resume: false`), `archive_session`/`unarchive_session` (`PATCH archived`), фоновое удержание локального `opencode serve` для долгих ходов >60с (проверено на 63с задержке) и чистое завершение процесса. Так как `PATCH /api/session/{id}` не поддерживает атомарный `If-Match`/CAS, `probe_transfer_capabilities` помечает `concurrent_write_guard: unsupported` — для OpenCode-источников разрешено копирование, а перенос с архивированием блокируется.
  - `CodexCatalogAdapter` против `codex.exe 0.177.4` (`test_live_codex_catalog_adapter_isolated`, `test_defect2_live_opencode_to_codex_cannot_archive_original`): подтверждены `list_projects` с `experimentalApi: true`, `create_session`, явный отказ `import_transcript` (`CatalogUnsupportedError`), `inject_context` (`thread/inject_items`), повторная проверка через отдельный процесс `codex app-server` после освобождения writer-лока (`verify_session`), `archive_session`/`unarchive_session` и чистое завершение процесса. Так как `thread/archive` не поддерживает атомарный CAS и каскад `subAgentThreadSpawn` не подтверждён, `concurrent_write_guard: unsupported` блокирует перенос с архивированием из Codex (разрешено копирование).
  - `AgentsIdeCatalogAdapter` (SQLite): подтверждён атомарный контроль конкурентной записи (`archive_session_checked` внутри `BEGIN IMMEDIATE` с проверкой `expected_version`, количества сообщений и последнего `message_id`), `concurrent_write_guard: verified`.
- **UI и контракты:** `scripts/generate_contracts.py --check`, `ruff`, `mypy src`, Vitest (`185` тестов) и Playwright E2E (`frontend/tests/e2e/harness_transfer.spec.ts` + `projects.spec.ts`, **10/10**, 0 `pageerror`, вкл. реальный IDE → IDE тест без подмены `/api/transfers/*` с двумя последовательными секретами разной длины и E2E режима «Все» с внешним `project_id`).

## Интеграция Antigravity — этап 0, 14.12.2026

Проверены локально установленные **Antigravity CLI (`agy.exe` 1.5.16)** и **Antigravity App (`Antigravity.exe` 2.33.0 / `language_server.exe` 1.11.0)** на Windows 10 x64 (Python 3.12.7) без модификации реальных пользовательских каталогов и с **0** внешними вызовами LLM и сети.
Наблюдение: [2026-12-14-antigravity-stage0.json](fixtures/2026-12-14-antigravity-stage0.json), воспроизведение: `backend/.venv/Scripts/python.exe scripts/probe_antigravity.py --output <new.json>`.

### Обнаружение, изоляция и контракты протоколов

- **Antigravity CLI (`agy.exe` 1.5.16, ACP JSON-RPC stdio):**
  - Расположен в `<USERPROFILE>\.gemini\bin\agy.exe` (**отсутствует в системном `PATH`**; discovery проверяет стандартный каталог наряду с `PATH` и пользовательским путём).
  - Изоляция каталога данных подтверждена флагами `--gemini-dir <dir> --app-data-dir <subpath> --disable-telemetry --stdio` (по умолчанию `app_data_dir = antigravity-cli`).
  - **Нюанс авторизации:** `agy acp` читает учётные данные из Windows OS keyring даже при пустом `--gemini-dir` и очищенных переменных окружения; для полностью автономных offline-проверок требуется `--cloud_code_endpoint http://127.0.0.1:1`.
  - `initialize` (`protocolVersion: 1`) подтверждает `agentInfo` (`Antigravity ACP Server 1.5.16`), `loadSession: true`, `promptCapabilities` (`image: true`, `audio: false`, `embeddedContext: true`), `sessionCapabilities` (`resume`, `close`, `load`, `list`, `additionalDirectories`), `auth.logout` и `_meta.antigravity` (`tier`, `systemPrompt.append`).
  - Подтверждены без вызова LLM: `session/new` (режимы `default`, `accept-edits`, `plan`), `session/set_mode`, `session/set_config_option`, `session/close`, а также `session/load` и `session/resume` по явному `sessionId` после перезапуска процесса (отсутствующий ID возвращает `-32002`).
  - **Нюансы CLI:**
    1. `session/list` не возвращает пустые 0-turn сессии до первого хода, хотя строка в `conversation_summaries.db` уже создана (`session/load` / `session/resume` по ID работают).
    2. `session/fork`, `session/delete` и `session/archive` возвращают `-32601 Method not found` (`unsupported`).
    3. Возобновление в CLI выполняется флагом верхнего уровня `--resume` / `-r`, а не подкомандой `resume`.
- **Antigravity App (`Antigravity.exe` 2.33.0 / `language_server.exe` 1.11.0):**
  - Установлен в `<LOCALAPPDATA>\Programs\Antigravity\`, активное хранилище — `<USERPROFILE>\.gemini\antigravity`.
  - Мастер-индекс `conversation_summaries.db` (SQLite WAL, `user_version = 3`) содержит `conversation_summaries` (21 колонка: `conversation_id`, `title`, `preview`, `step_count`, `last_modified_time`, `workspace_uris`, `status`, `project_id`, `parent_conversation_id`, `nesting_depth`, `not_fully_idle`, `killed` и др.), `conversation_parents` и частичную FTS5-таблицу `conversations_fts` (колонка `archived` есть только в ней).
  - Полная история хранится в `conversations/<uuid>.db` (`user_version = 1`), где `steps.step_payload` (`step_format = 0`) — бинарный Protobuf BLOB. Прямое изменение БД/файлов App запрещено; поисковый индекс `conversations_fts` не считается полным экспортом.
  - `language_server.exe agentapi` поддерживает ровно 3 подкоманды (`get-conversation-metadata`, `new-conversation`, `send-message`) и требует работающий сервер (`ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN`). Команд `list`, `read`, `export`, `import`, `archive`, `delete`, `fork` нет.
  - CLI ACP и App используют идентичную схему SQLite под `<gemini_dir>/<app_data_dir>/`, поэтому `store_id` вычисляется из канонического корня хранилища (разные для `antigravity-cli` и `antigravity`, совпадающие при явном указании общего каталога).

### Матрица возможностей Antigravity (этап 0)

| Возможность | Antigravity CLI (`agy.exe` 1.5.16 ACP) | Antigravity App (`2.33.0` / `LS 1.11.0`) |
| --- | --- | --- |
| Обнаружение и версия | `verified` | `verified` |
| Транспорт / рукопожатие | `verified` (ACP stdio, v1) | `unsupported` (нет автономного ACP; `agentapi` требует `ANTIGRAVITY_LS_ADDRESS`) |
| Создание сессии | `verified` (`session/new`) | `advertised` (`agentapi new-conversation`) |
| Список сессий | `verified` (`session/list`, скрывает 0-turn) | `verified` (read-only SQLite `conversation_summaries`) |
| Загрузка / возобновление по ID | `verified` (`session/load`, `session/resume`) | `unsupported` через `agentapi` |
| Чтение полной истории | `advertised` (`loadSession: true`, проверено имитатором ACP; непустой живой ход CLI не выполнялся) | `unverified` (бинарный Protobuf `step_payload`; ограниченный экспорт) |
| Продолжение через черновик (`first_message_draft`) | `verified` (создание сессии + сохранённая история в IDE) | `advertised` (только при заданном `ANTIGRAVITY_LS_ADDRESS`) / `unsupported` без него |
| Внедрение контекста без модели (`context_handoff`) | `unsupported` | `unsupported` |
| Полный импорт истории (`full_import`) | `unsupported` | `unsupported` |
| Обратимое архивирование и `concurrent_write_guard` | `unsupported` (`-32601`) | `unsupported` |

### Верификация реализации Antigravity (этапы 1–6, 14.12.2026)

- **Реальные бинарники (изолированный offline-режим, 0 вызовов внешних LLM и сети):**
  - `agy.exe 1.5.16`: проверены `antigravity_runtime.probe_executable`, `AntigravityCliCatalogAdapter.create_session` + `verify_session` через два независимых процесса `agy acp`, `harness_capabilities.probe_transfer_capabilities` (подтверждены `create_session: verified`, `first_message_draft: verified`, `list_sessions: verified`, `import_with_roles: unsupported`, `context_handoff: unsupported`, `archive_session: unsupported`, `concurrent_write_guard: unsupported`), а также сквозной Playwright E2E (`frontend/tests/e2e/antigravity.spec.ts`) без подмены `/api/transfers/*`.
  - `Antigravity.exe 2.33.0` / `language_server.exe 1.11.0`: проверены `agentapi --help`, изолированный запуск `-headless -standalone`, read-only проверка схемы SQLite (`user_version=3`) и деградация при смене версии схемы (`user_version=99`).
- **Проверки с имитаторами (NDJSON ACP и изолированный SQLite WAL):**
  - Полный жизненный цикл выполнения задач (`Runner`, `AntigravityRuntime`, `AntigravityAdapter`): 2 последовательных хода с сохранением `external_session_id`, запрет подмены отсутствующей сессии при `resume_required=True`, интерактивные подтверждения `session/request_permission` с привязкой к `(session_id, req_id)`, отмена `session/cancel` без осиротевших процессов, обрыв транспорта → `unknown_external_result`, `auth_required` без утечки секретов, capability-gating в `planning_native`, `harness_watchdog` и `StreamEventBuffer`.
  - Каталог и переносы: >200 сессий/сообщений CLI и App без пропусков и дублей, фоновое удержание длинного хода `send_native_message`, `IDE → Antigravity CLI` (`continue_in` / `first_message_draft`, 2 последовательные маски секретов, две вкладки `send_draft`, сверка без создания 2-й сессии), `Antigravity CLI → IDE` (`copy_chat`), `Antigravity App → IDE` (`limited_export`, без использования FTS как полной истории) и строгий отказ `422` на `move_*` при `concurrent_write_guard != verified`.
- **Оставшиеся ограничения:**
  - Живые платные модельные ходы на реальном `agy.exe` (выбор модели, живые подтверждения инструментов, живой >60с ответ) не запускались (0 внешних LLM-вызовов).
  - `context_handoff`, `full_import`, `archive_session`/`restore_session` и `concurrent_write_guard` для Antigravity CLI и App остаются `unsupported`.
  - Чтение бинарного Protobuf `steps.step_payload` (`step_format=0`) в Antigravity App не подтверждено (`limited_export`); запись через `agentapi` требует явного `ANTIGRAVITY_LS_ADDRESS`, а создание пустого чата без prompt не поддерживается (`create_session: unsupported`).
