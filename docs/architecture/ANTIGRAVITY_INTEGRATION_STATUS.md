# Статус реализации: интеграция Antigravity в Agents IDE

- **План:** [ANTIGRAVITY_INTEGRATION.md](ANTIGRAVITY_INTEGRATION.md)
- **Связанный документ:** [HARNESS_TRANSFER.md](HARNESS_TRANSFER.md) · [HARNESS_TRANSFER_STATUS.md](HARNESS_TRANSFER_STATUS.md)
- **Матрица интеграций:** [CAPABILITIES.md](../integrations/CAPABILITIES.md)
- **Fixture этапа 0:** [2026-12-14-antigravity-stage0.json](../integrations/fixtures/2026-12-14-antigravity-stage0.json)
- **Probe-скрипт:** [probe_antigravity.py](../../scripts/probe_antigravity.py)
- **Базовый коммит:** `932a13f` (`feature/ai-chat`)
- **Дата старта:** 2026-12-14
- **Последнее обновление:** 2026-12-14 11:30

## Повторная проверка (2026-12-14, R1–R3, пакетный R1 и takeover после сбоя API исправлены и проверены)

- Отчёты: `.local/reviews/antigravity-2026-12-14-recheck.md`, `antigravity-2026-12-14-recheck2.md` и `antigravity-2026-12-14-recheck3.md`

| # | Приоритет | Дефект | Статус | Исправление и проверка |
|---|---|---|---|---|
| R1 | P1 / P2 | Worker повторно захватывает фоновый черновик (одиночный, пакетный, takeover после смерти API) | ✅ Исправлен | Единый process-scoped `lease_owner` (`_api_draft_lease_owner()`, `409 transfer_lease_busy` при чужом активном lease), heartbeat каждые 15с, item-aware освобождение `_release_draft_lease_if_idle()` (не снимает lease и сохраняет `job.state = "running"`, пока в задании есть хотя бы один `sending_draft`), приоритет `sending_draft` в `compute_job_state()`, атомарный перевод осиротевших `sending_draft`/`writing → needs_reconciliation` при захвате мёртвого/истёкшего lease новым API-процессом в `_action_send_draft` и в `claim_transfer_job`. Проверено `.local/reviews/test_antigravity_recheck.py`, `test_antigravity_recheck2.py`, `test_antigravity_recheck3.py`, `test_recheck_r1_*`, `test_recheck2_p1_*` и `test_recheck3_p2_*`. |
| R2 | P2 | Проект с единственным новым пустым CLI-чатом исчезает из каталога Antigravity после обновления | ✅ Исправлен | Сохранение `ide_only_until_first_message` до первого хода для `hidden_until_first_turn` сессий, удержание индексированных привязок в `_sync_profile_project_bindings`, подмешивание `metadata.hidden_until_first_turn` в `_merge_hidden_until_first_turn_sessions` и перевод в `active` после первого завершённого хода. Проверено `.local/reviews/test_antigravity_recheck.py` и `test_recheck_r2_*`. |
| R3 | P2 | Запрос разрешения инструмента теряется в UI после перезагрузки страницы | ✅ Исправлен | Новый `GET /api/harness_profiles/{profile_id}/sessions/{session_id}/turns` с живыми `pending_permissions` и сортировкой по новизне; восстановление активного хода и автовозобновление polling в `ChatView.tsx` при монтировании/перезагрузке/повторном открытии без утечки между чатами. Проверено `.local/reviews/antigravity-permission-reload.spec.ts` (1/1), `antigravity.spec.ts` (2/2) и `NativeChatPermissions.test.tsx` (10/10). |

## Исправления по ревью (2026-12-14, 6/6 дефектов исправлены и проверены)

- Отчёт ревью: `.local/reviews/antigravity-2026-12-14.md`

| # | Приоритет | Дефект | Статус | Исправление и проверка |
|---|---|---|---|---|
| 1 | P1 | Новый пустой CLI-чат загружается с папкой сервера вместо папки проекта | ✅ Исправлен | Read-only поиск `cwd` в `conversation_summaries.db` / `conversations/<id>.db` (`?mode=ro`) + передача `HarnessSessionIndex.cwd` из `native_chats.py` и `transfers.py`; запрет fallback на `Path.cwd()`. Подтверждено на реальном `agy.exe` (`check_antigravity_empty_cwd.py`: `created_cwd == reconnected_cwd == requests[0].cwd`). |
| 2 | P1 | Режим `plan` не применяется при продолжении существующего CLI-чата | ✅ Исправлен | Строгий `_apply_permission_mode()` в `create_session()` и `start_turn()` перед каждым `session/prompt`; отказ в ограничивающем режиме (`plan`/`accept-edits`) прерывает отправку. |
| 3 | P1 | Отправка черновика переноса прерывает исправный ход через 60 секунд | ✅ Исправлен | Снят 60-секундный предел в `send_turn` / `wait_for_turn_completion`; `_action_send_draft` передаёт долгие ходы в фоновый daemon-поток `_drive_transfer_draft_turn_in_background()` с сохранением `draft_turn_id` и закрытием процесса только после завершения/отмены. Подтверждено на 61с имитаторе. |
| 4 | P2 | Подтверждения инструментов в нативных чатах автоматически отклоняются как `completed` | ✅ Исправлен | Интерактивный канал разрешений в `AntigravityCliCatalogAdapter` + `POST /api/harness_profiles/{id}/sessions/{sid}/turns/{tid}/permissions/{req_id}` + карточка одобрения и алерт `permission_denied` в `ChatView.tsx`; без UI отказ возвращает `status="permission_denied"` (никогда `completed`). |
| 5 | P2 | Ошибка выбора модели подавляется и запрос уходит другой модели | ✅ Исправлен | Строгий `_apply_requested_model()` различает `-32601` и отказ значения; при ошибке/недоступности выбора модели `session/prompt` не отправляется. |
| 6 | P2 | Создание чата App отправляет его название как первый prompt модели | ✅ Исправлен | `AntigravityAppCatalogAdapter.create_session()` сразу отклоняет запрос (`CatalogUnsupportedError`, 0 вызовов `agentapi`); в `harness_capabilities.py` `create_session`/`first_message_draft = unsupported`; в `ChatsPanel.tsx` App-профили исключены из создания пустого диалога даже при заданном `ls_address`. |

## Сводка по этапам

| Этап | Название | Статус | Субагенты | Итог |
|---|---|---|---|---|
| 0 | Проверка протоколов и изоляции (CLI ACP + App) | ✅ Выполнен (0 LLM-вызовов) | `agy-protocol-verifier` | Подтверждены `agy.exe 1.5.16` (ACP v1) и `Antigravity.exe 2.33.0` / `language_server.exe 1.11.0` (`user_version=3`); fixture и `CAPABILITIES.md` обновлены |
| 1 | Профили, миграция, discovery, модели и контракты | ✅ Выполнен | `research`, B2, B4, B5, F1 | Миграция `0031_antigravity_harness`, раздельные профили CLI/App, discovery, устранены все 12 backend- и 11 frontend-ветвлений `codex/opencode`, контракты синхронизированы |
| 2 | Выполнение задач через ACP (`AntigravityAdapter`) | ✅ Выполнен (проверен на ACP-имитаторе) | B1, B4 | `adapters/acp.py`, `engine/antigravity_runtime.py`, `adapters/antigravity.py`, `runner.py`, `planning_native.py` (capability gate), `graph_preflight.py`, `stream_buffer.py`, `agent_recovery.py`, `harness_watchdog.py` |
| 3 | Проекты и нативные CLI-чаты (`AntigravityCatalogAdapter`) | ✅ Выполнен | B3, B5, F2 | `AntigravityCliCatalogAdapter` (>200 сессий/сообщений, фоновые длинные ходы, `agy --resume <id>`), фильтр `Antigravity`, дедупликация в «Все», `ide_only_until_first_message` |
| 4 | Продолжение и копирование между harness | ✅ Выполнен в рамках подтверждённых режимов | B5, F2 | `first_message_draft` (`continue_in`), сохранённая история IDE, маскировка секретов, сверка без 2-й сессии, `limited_export`; `context_handoff` и `full_import` честно закрыты как `unsupported` |
| 5 | Экспериментальное подключение Antigravity App | ✅ Выполнен (read-only + гейтированный `agentapi`) | B3, B5, F1, F2 | `AntigravityAppCatalogAdapter` (`?mode=ro` + `PRAGMA query_only=ON`, проверка `user_version=3`, деградация при смене схемы, FTS не используется как полный экспорт, `limited_export`, запись через `agentapi` только при `ANTIGRAVITY_LS_ADDRESS`) |
| 6 | Перенос с архивированием на подтверждённых направлениях | ✅ Выполнен (строгие гейты) | B5, F2 | Для Antigravity CLI и App `concurrent_write_guard = unsupported`, `move_*` строго отклоняется (`422`) без тихого понижения режима; защищённые проверки IDE-источников сохранены |
| Проверка | Контракты, линтеры, mypy, pytest, Vitest, Playwright | ✅ Все проверки пройдены | Главный агент | См. таблицу верификации ниже |

## Журнал субагентов

| Субагент | Роль | Этапы | Статус | Ключевой результат |
|---|---|---|---|---|
| `agy-protocol-verifier` | Stage 0 Antigravity Protocol Verifier | 0 | ✅ Завершён | `scripts/probe_antigravity.py`, `docs/integrations/fixtures/2026-12-14-antigravity-stage0.json`, матрица CLI/App |
| `research` | Antigravity Codebase Impact Auditor | 1–6 | ✅ Завершён | Инвентаризация 12 backend- и 11 frontend-ветвлений `codex/opencode` и 3 CHECK-ограничений БД |
| `agy-backend-engineer` (B1) | Stage 2 ACP Transport, Runtime & Execution Adapter | 2 | ✅ Завершён | `adapters/acp.py`, `engine/antigravity_runtime.py`, `adapters/antigravity.py` + 12 unit-тестов |
| `agy-backend-engineer` (B2) | Stage 1 DB Migration, Schemas, Discovery & Credentials | 1 | ✅ Завершён | `0031_antigravity_harness.py`, `models.py`, `schemas.py`, `transcript.py`, `graph_schema.py`, `model_catalog.py`, `native_credentials.py`, `harness_discovery.py` + 31 тест |
| `agy-backend-engineer` (B3) | Stage 3 & 5 Antigravity CLI/App Catalog Adapters | 3, 5 | ✅ Завершён | `adapters/catalog_antigravity.py`, `adapters/catalog.py` + 19 unit-тестов |
| `agy-backend-engineer` (B4) | Stage 2 Runner, Planning, Watchdog & Preflight Wiring | 1, 2 | ✅ Завершён | `runner.py`, `planning_native.py`, `planning.py`, `graph_preflight.py`, `stream_buffer.py`, `agent_recovery.py`, `harness_watchdog.py` + 20 новых и 41 регрессионный тест |
| `agy-backend-engineer` (B5) | Wave 3 Services, Capabilities, Native Chats, Transfers, API & Contracts | 1, 3–6 | ✅ Завершён | `harness.py`, `harness_capabilities.py`, `native_chats.py`, `transfers.py`, `transfer_worker.py`, `api/transfers.py`, синхронизация OpenAPI/TS + 70 тестов |
| `agy-frontend-engineer` (F1) | Frontend Settings, Profiles, Capabilities & Model Groups | 1, 2, 5 | ✅ Завершён | `HarnessCapabilitiesPanel`, `HarnessExecutionSettings`, `HarnessProfilesPanel`, `ModelGroupsPanel`, copy в `planning`/`runs` + 11 Vitest-тестов |
| `agy-frontend-engineer` (F2) | Frontend Projects, Chats, ChatView, Transfer Wizard & E2E | 3–6 | ✅ Завершён | `ProjectsPanel`, `ChatsPanel`, `ChatView`, `TransferWizardModal`, `App`, `styles.css`, Vitest + `antigravity.spec.ts` |
| `agy-backend-engineer` (RF1) | Antigravity Review Fixes Backend Engineer (All 6 Defects) | Ревью #1 | ✅ Завершён | Исправлены все 6 дефектов, перегенерированы контракты, `test_antigravity_review.py` 6/6, `check_antigravity_empty_cwd.py` (реальный `agy.exe`), `test_antigravity_review_fixes.py` (6/6), 89 целевых тестов ✅ |
| `agy-frontend-engineer` (RF2) | Antigravity Review Fixes Frontend Engineer (Defects #4 & #6 UI) | Ревью #1 | ✅ Завершён | Интерактивные разрешения и баннер `permission_denied` в `ChatView`, исключение App в `ChatsPanel`, `NativeChatPermissions.test.tsx` (6/6), 17/17 Vitest (204 теста), Playwright 6/6 ✅ |
| `agy-backend-engineer` (RC1) | Antigravity Recheck Backend Fixes Engineer (R1, R2, R3 API) | Повторное ревью | ✅ Завершён | Lease/heartbeat + crash recovery для `sending_draft`, сохранность пустого CLI-проекта и сессии, `GET .../turns` + синхронизация контрактов, `test_antigravity_recheck.py` 2/2, 41 backend-тест ✅ |
| `agy-frontend-engineer` (RC2) | Antigravity Recheck Frontend Fix Engineer (R3 Reload Recovery) | Повторное ревью | ✅ Завершён | `listNativeTurns` + восстановление `waiting_permission` после reload/reopen в `ChatView.tsx`, `antigravity-permission-reload.spec.ts` 1/1, Vitest 208/208, Playwright 7/7 ✅ |
| `agy-backend-engineer` (RC3) | Antigravity Multi-Draft Lease Fix Engineer (R1 Batch P1) | Повторное ревью #2 | ✅ Завершён | Process-scoped `_api_draft_lease_owner()`, `_release_draft_lease_if_idle()`, приоритет `sending_draft` в `compute_job_state()`, `test_antigravity_recheck2.py` 1/1, 56 backend-тестов ✅ |

## Результаты верификации (2026-12-14, после исправления P2 takeover в recheck3)

| Проверка | Команда / Набор | Результат |
|---|---|---|
| Контракты OpenAPI / TS | `uv run --locked python ../scripts/generate_contracts.py --check` | ✅ `Server contracts are synchronized` |
| Git Diff Hygiene | `git diff --check` | ✅ 0 ошибок пробелов / EOF |
| Backend Ruff Lint + Format | `uv run --locked ruff check src tests ../scripts` + `ruff format --check` | ✅ `All checks passed!` |
| Backend Mypy | `uv run --locked mypy src` | ✅ `Success: no issues found in 181 source files` |
| Регрессии всех ревью (неизменённые скрипты) | `.local/reviews/test_antigravity_recheck3.py` (2) + `test_antigravity_recheck2.py` (1) + `test_antigravity_recheck.py` (2) + `antigravity-permission-reload.spec.ts` (1) | ✅ **5/5 backend** + **1/1 Playwright** |
| Backend Pytest (целевые + все регрессии) | `tests/contracts`, `test_antigravity_review_fixes.py`, `test_transfer_engine`, `test_transfers_api`, `test_recheck_transfers` (включая 5 тестов из `.local/reviews/test_antigravity_recheck*.py`) | ✅ **43/43 passed** (`79.71s`) |
| Frontend ESLint / Prettier / Build | `npm.cmd run lint`, `format:check`, `build` | ✅ 0 ошибок, 0 предупреждений |
| Frontend Vitest | `npm.cmd run test` | ✅ **17 files / 208 tests passed** |
| Playwright E2E | `antigravity.spec.ts` (2) + `harness_transfer.spec.ts` (5) (ранее также `projects.spec.ts` 5 + `settings*.spec.ts` 12) | ✅ **7/7 passed** (`23.1s`) |

## Зафиксированные версии, реальные проверки, имитаторы и ограничения

- **Проверенные версии окружения:** Windows 10 x64 (`10.0.19045`), Python `3.12.7`, Node `22`, `agy.exe 1.5.16` (`<USERPROFILE>\.gemini\bin\agy.exe`), `Antigravity.exe 2.33.0`, `language_server.exe 1.11.0`, `codex-cli 0.177.4`, `opencode v2.3.0`.
- **Реальные проверки (0 вызовов внешних LLM и сети, пользовательские профили не изменялись):**
  - `agy.exe 1.5.16` (изолированный `--gemini-dir` + `--cloud_code_endpoint http://127.0.0.1:1`): `initialize` v1, `session/new`, `session/load`, `session/resume`, `session/list`, `session/set_mode`, `session/set_config_option`, `session/close`, `-32601` для `fork`/`delete`/`archive`, межпроцессная `verify_session`, `probe_transfer_capabilities` и реальный Playwright E2E `antigravity.spec.ts`.
  - `Antigravity.exe 2.33.0` / `language_server.exe 1.11.0`: `agentapi --help` (3 команды), изолированный запуск `-headless -standalone`, read-only SQLite-индекс `conversation_summaries.db` (`user_version=3`) и деградация при несовпадении версии схемы.
- **Проверки с имитаторами:**
  - Полный NDJSON ACP-сервер (subprocess): 2 последовательных хода с одним `session_id`, `resume_required`, `session/request_permission` с привязкой к `(session_id, req_id)`, `session/cancel`, обрыв транспорта → `unknown_external_result`, `auth_required`, `planning_native`, `harness_watchdog`, >200 сессий и >200 сообщений, фоновый длинный ход `send_native_message`, переносы `IDE ↔ Antigravity CLI`.
  - Изолированная временная SQLite WAL БД App (`user_version=3` + `conversations/<id>.db` с `step_format=0` Protobuf BLOB): >200 сессий, multi-root `workspace_uris`, `parent_conversation_id`, частичная FTS, `limited_export`, гейтированный вызов `agentapi`.
- **Оставшиеся ограничения (отражены в capability-матрице и UI):**
  1. Живой платный модельный ход на реальном `agy.exe` (живой выбор модели, живые tool-подтверждения, живой >60с ход) не выполнялся — 0 внешних вызовов LLM.
  2. Для Antigravity CLI `1.5.16` и App `2.33.0` операции `context_handoff`, `full_import`, `archive_session`, `restore_session` и `concurrent_write_guard` имеют статус `unsupported` (доступны копирование/продолжение через `first_message_draft` с сохранением полной истории в Agents IDE; `move_*` строго заблокирован).
  3. В Antigravity App полная история хранится как бинарный Protobuf (`steps.step_payload`, `step_format=0`), поэтому чтение истории отмечено как `limited_export`, а `conversations_fts` не используется как полный экспорт; запись через `agentapi` доступна только при явном `ANTIGRAVITY_LS_ADDRESS`, и живая запись в пользовательский desktop App не выполнялась.
