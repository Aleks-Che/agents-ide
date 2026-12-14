# Статус реализации: Проекты и чаты разных harness (`HARNESS_TRANSFER.md`)

- **План:** [HARNESS_TRANSFER.md](./HARNESS_TRANSFER.md)
- **Базовый коммит:** `61c5926` (`feature/ai-chat`)
- **Дата старта:** 2026-12-13
- **Текущий этап:** **Все этапы (0–5), 9 дефектов первого ревью и 5 дефектов повторного ревью (A–E) устранены и верифицированы**
- **Последнее обновление:** 2026-12-14 05:35

## Сводка по этапам

| Этап | Название | Статус | Прогресс | Примечания |
|---|---|---|---|---|
| 0 | Проверка протоколов | **Завершён** | 100% | Проведены изолированные эксперименты Codex `0.177.4` ↔ OpenCode `v2.3.0` ↔ Agents IDE (0 внешних LLM-вызовов); fixture и `CAPABILITIES.md` обновлены |
| 1 | Нативные проекты и чаты | **Завершён** | 100% | Миграция `0030`, адаптеры каталога, фоновый поток для долгих ходов OpenCode >60с (**C**, проверено на 63с), персистентный маркер в `POST /api/session` (**D**), `projectId`/`bindingId` по каждому источнику в режиме «Все» (**E**), k-way пагинация `v: 2` (#9) |
| 2 | Один чат (`TranscriptV1`, копирование и «Продолжить в…») | **Завершён** | 100% | Content-anchored стабильные ID находок секретов и строгая блокировка при неприменённой маске (**A**), DPAPI-хранилище с TTL GC, разделение сверки `draft_send` и создания сессии + обработка `httpx.ReadTimeout`/`failed`/`running` (**D**), атомарный `send_draft` (#7) |
| 3 | Несколько чатов и проект | **Завершён** | 100% | Множественный выбор, выбор чатов проекта с корректным внешним `project_id` в режиме «Все» (**E**), проверка объединения `(project_id, cwd)` и `(None, cwd)` перед скрытием привязки (#8 + **E**) |
| 4 | Обратимый перенос (архивирование и восстановление) | **Завершён** | 100% | Построчная живая перепроверка источника, активности, дочерних веток и копии прямо перед каждым архивированием + `concurrent_write_guard` (SQLite `archive_session_checked` verified; OpenCode/Codex unsupported → только копирование) (**B**), запрет архивации при `context_handoff`/черновике (#2), живая сверка `open_existing` (#3) |
| 5 | Обязательные проверки, E2E и `CAPABILITIES.md` | **Завершён** | 100% | **211/211** backend-тестов (вкл. живые `codex.exe`, `opencode.exe` и 63с долгий ход), **185/185** Vitest, **10/10** Playwright (вкл. real-backend E2E на 2 последовательных секрета и E2E режима «Все»), контракты, `ruff`, `mypy`, `eslint`, `prettier`, `vite build` |

## Обнаруженное окружение

- `codex`: `codex-cli 0.177.4` (`C:\Users\Aleks\AppData\Local\OpenAI\Codex\bin\687af9035ca1144a\codex.exe`)
- `opencode`: `opencode v2.3.0` (`C:\Users\Aleks\AppData\Roaming\npm\node_modules\@opencode\cli\bin\opencode.exe`)
- Платформа: Windows 10 (`10.0.19045`), Python 3.12.7, Node 22, `uv`, `pytest`, `mypy`, `ruff`, `vitest`, `playwright`
- Актуальная миграция БД: `0030_harness_transfers.py` (после `0029_run_review_drafts.py`)

## Результаты Этапа 0 и матрица подтверждённых возможностей

Артефакты Этапа 0:
- Скрипт воспроизведения: `scripts/probe_harness_transfer.py`
- Обезличенный fixture: `docs/integrations/fixtures/2026-12-13-harness-transfer-stage0.json`
- Матрица в документации: `docs/integrations/CAPABILITIES.md`

| Направление | Полный импорт с ролями (`full_import`) | Передача контекста (`context_handoff`) | Черновик 1-го сообщения (`first_message_draft`) | Архив и восстановление источника | Ключевые ограничения протокола |
|---|---|---|---|---|---|
| **Codex → OpenCode** | **go** | **go** | **go** | **go_with_caveats** | `POST /api/experimental/session/import` сохраняет роли/код/Unicode и виден в ACP/после рестарта; IDE генерирует свежие `ses_*`/`msg_*` ID и задаёт `model` на `assistant`-сообщениях; каскад `subAgentThreadSpawn` в Codex не подтверждён |
| **OpenCode → Codex** | **no-go** | **go_with_caveats** | **go** | **go** | `thread/inject_items` доставляет роли и контент модели после рестарта, но **невидим** в `thread/turns/list` и `thread/items/list`, а поток скрыт в `thread/list` до первого хода — IDE хранит `threadId` и локальную историю |
| **Agents IDE → OpenCode** | **go** | **go** | **go** | **go** | Полный импорт через `/api/experimental/session/import` или контекст через `/api/session/{id}/synthetic` (`resume: false`); `archive_chat` обратим с `expected_version` |
| **OpenCode → Agents IDE** | **go** | **go** | **go** | **go** | Массовая запись в SQLite использует строго монотонный `created_at` (защита от перестановки на Windows) и суффикс при коллизии `uq_chats_project_title` |
| **Agents IDE → Codex** | **no-go** | **go_with_caveats** | **go** | **go** | Те же ограничения `thread/inject_items` (model-only); исходный чат остаётся читаемым в IDE |
| **Codex → Agents IDE** | **go** | **go** | **go** | **go_with_caveats** | Постраничное чтение `thread/turns/list` (`itemsView="full"`, `sortDirection="asc"`) + монотонный `created_at` в SQLite; в `thread/list` не фильтровать только `sourceKinds=["appServer"]` |

## Выполненные субагенты

| Субагент | Роль | Задача | Статус |
|---|---|---|---|
| `protocol-verifier` | Верификатор протоколов (Этап 0) | Изолированные эксперименты Codex ↔ OpenCode ↔ Agents IDE, `scripts/probe_harness_transfer.py`, fixture и `CAPABILITIES.md` | **Завершён** |
| `codebase-auditor` | Архитектурный исследователь | Аудит БД, адаптеров, worker, API, контрактов и UI | **Завершён** |
| `backend-foundation` | Backend Engineer (Этап 1A) | Миграция `0030_harness_transfers`, 6 ORM-моделей, `TransferBlobStore` (DPAPI + TTL GC), `TranscriptV1` + сканер секретов | **Завершён** |
| `backend-adapters` | Backend Engineer (Этап 1B) | `adapters/catalog.py` (Agents IDE, Codex 0.177.4, OpenCode v2.3.0), расширение `harness_capabilities.py` | **Завершён** |
| `backend-native-chats` | Backend Engineer (Этап 1C) | `services/native_chats.py` (единый каталог «Все», дедупликация папок, индексация без локальных `Chat`, нативные сессии/ходы) | **Завершён** |
| `backend-transfer-engine` | Backend Engineer (Этапы 2–4) | `services/transfers.py`, `engine/transfer_worker.py`, интеграция в `worker/main.py` и интеграционные/fault-тесты | **Завершён** |
| `backend-api-contracts` | Backend Engineer (API & Contracts) | 18 маршрутов в `api/transfers.py`, обновление `domain/schemas.py` и `api/app.py`, синхронизация `generated.ts` и `openapi.json` | **Завершён** |
| `backend-live-checks` | Backend Engineer (Этап 5) | Обязательные краевые/отказные/конкурентные/Git-тесты + живые изолированные тесты production-адаптеров на реальных Codex и OpenCode (найдены и исправлены 3 бага) | **Завершён** |
| `frontend-transfers-module` | Frontend Engineer (Transfers UI) | `api/native_chats.ts`, `api/transfers.ts`, `TransferWizardModal.tsx`, `TransferJournalModal.tsx`, 11 unit-тестов | **Завершён** |
| `frontend-panels-integration` | Frontend Engineer (Shell, Panels & E2E) | Интеграция в `App.tsx`, `ProjectsPanel.tsx`, `ChatsPanel.tsx`, `ChatView.tsx`, `styles.css`, `vite.config.ts` и Playwright E2E `harness_transfer.spec.ts` | **Завершён** |
| `fix-backend-catalog-and-native` | Backend Engineer (Ревью #4, #5, #9) | Сохранение `transfer_capabilities` при обычной проверке, удержание процесса OpenCode до завершения хода, курсорная пагинация >200 чатов в режиме «Все» | **Завершён** (28/28, вкл. live `opencode.exe v2.3.0`) |
| `fix-backend-transfer-safety` | Backend Engineer (Ревью #2, #3, #6, #7, #8) | Запрет архивации при `context_handoff`/черновике, живая перепроверка копий перед архивом и для `open_existing`, проверка/изоляция дочерних веток, атомарный `send_draft`, проверка оставшихся чатов перед скрытием проекта | **Завершён** (6/6 новых регрессий, вкл. live OpenCode + Codex) |
| `fix-frontend-wizard-and-e2e` | Frontend Engineer (Ревью #1, #2, #4, #5, #8, E2E) | Блокировка запуска при неотредактированном предпросмотре секретов, `transfer_probe` из настроек и мастера, выбор чатов в мастере проекта, статус `accepted` в `ChatView`, реальный E2E без подмены API переносов | **Завершён** (183 Vitest + 9/9 Playwright, вкл. real-backend E2E) |

## Дефекты независимого ревью от 2026-12-14 (отчёт `.local/reviews/harness-transfer-2026-12-14.md`)

- [x] **#1 (Блокирующий):** Индивидуальная маскировка секретов не блокирует запуск до пересчёта предпросмотра; повторный пересчёт должен сохранять применённые маски — _исправлено (`hasUnappliedRedactions` блокирует запуск, кумулятивное сохранение масок, проверено Vitest + real-backend Playwright E2E)_
- [x] **#2 (Блокирующий):** Передача контекста / черновик разрешают архивирование оригинала и показывают «Все копии проверены» — _исправлено (строгий отказ `422 move_requires_full_import` / `move_not_eligible` при создании, запрет `awaiting_archive_confirmation` и `409 archive_requires_full_import` при подтверждении, переключение UI в `continue_in` без обещания архивирования; проверено в т.ч. вживую OpenCode → Codex)_
- [x] **#3 (Блокирующий):** Одноимённый посторонний чат (`open_existing`) или удалённая копия проходят проверку и разрешают архивирование — _исправлено (совпадение заголовка — только предупреждение; `open_existing` требует доказанной прошлой копии и живой проверки через отдельное соединение; `_action_confirm_archive` вживую перепроверяет все целевые копии и отпечатки до изменения первого источника)_
- [x] **#4 (Высокий):** Невозможно запустить `transfer_probe` из UI настроек/мастера; обычная проверка сбрасывает `transfer_capabilities` при неизменившемся бинарнике/хранилище — _исправлено (сохранение в `harness_capabilities.py` + кнопки в `HarnessCapabilitiesPanel` и `TransferWizardModal`)_
- [x] **#5 (Высокий):** Локальный процесс OpenCode завершается до ответа после `accepted`; `ChatView` не опрашивает `accepted` — _исправлено (удержание `opencode serve` до завершения хода + опрос `accepted` в `ChatView`; проверено вживую на `opencode.exe v2.3.0`)_
- [x] **#6 (Высокий):** Архивирование затрагивает активные дочерние ветки без копий и повторно архивирует/разархивирует ранее архивные ветки — _исправлено (индивидуальная проверка `get_session` + `check_activity` каждой ветки, блокировка активных/открытых/нескопированных веток, исключение ранее архивных из `archived_children_json` и `restore_originals`)_
- [x] **#7 (Высокий):** Две вкладки могут дважды отправить один черновик (`send_draft` без атомарного захвата до внешнего вызова) — _исправлено (атомарный `BEGIN IMMEDIATE` переход `draft_ready → sending_draft` + `state_version += 1` до вызова `send_turn`; проверено барьером двух потоков: ровно 1 вызов адаптера)_
- [x] **#8 (Высокий):** Частичный перенос проекта скрывает исходную привязку при оставшихся активных чатах; в мастере проекта нет выбора чатов из меню проекта — _исправлено (сверка оставшихся активных чатов проекта перед скрытием привязки + загрузка и выбор чатов проекта прямо на Шаге 1 мастера)_
- [x] **#9 (Средний):** Режим «Все» обрезает большие каталоги на 200 чатах одного источника (теряет `next_cursor`) — _исправлено: k-way курсорная пагинация `v: 2` с дедупликацией `store_id` (проверено на 205/325 чатах и ветках)_

## Дефекты повторного ревью от 2026-12-14 (отчёт `.local/reviews/harness-transfer-2026-12-14-recheck.md`)

- [x] **A (Блокирующий):** При последовательном скрытии двух секретов в одной текстовой части второй остаётся в копии (ID находки зависит от смещения; неизвестный ID пропускается) — _исправлено: content-anchored occurrence ID, строгая проверка неприменённых ID на сервере и в UI, реальный Playwright E2E на 2 секрета разной длины прошёл_
- [x] **B (Блокирующий):** Изменения во время пакетного архивирования (новое сообщение / удалённая копия / активность между строками) не останавливают архивирование следующей строки; нет явного `concurrent_write_guard` для клиентов без CAS — _исправлено: построчная живая перепроверка источника/копии/активности/веток в Phase 3 + `concurrent_write_guard` (`AgentsIdeCatalogAdapter.archive_session_checked` в `BEGIN IMMEDIATE` = `verified`; OpenCode/Codex без CAS = `unsupported` → только копирование)_
- [x] **C (Высокий):** Долгий ответ модели (>60с) в локальном OpenCode обрывает сервер и навсегда оставляет статус `running` — _исправлено: передача владения открытым адаптером в фоновый поток `_drive_opencode_turn_in_background` до терминального статуса `completed`/`failed`, закрытие процесса только в `finally`; подтверждено вживую на реальном `opencode.exe v2.3.0` с 63с задержкой (0 `ConnectionResetError`)_
- [x] **D (Высокий):** Сверка после потери ответа на `send_draft` ищет маркер создания, создаёт второй чат и допускает повторную отправку; `httpx.ReadTimeout` и `failed`/`running` обрабатываются неверно — _исправлено: разделение сверки `draft_send` (по известному `target_session_id` и `draft_text_sha256`) и создания сессии (`find_by_marker` с персистентным `metadata.agents_ide_marker`), полная обработка `httpx.ReadTimeout`/`TimeoutError` и строгая проверка `turn_res.status`_
- [x] **E (Высокий):** В режиме «Все» мастер передаёт локальный IDE `project_id` внешнему источнику OpenCode/Codex (непустой проект выглядит пустым, а скрытие привязки опирается на неверный фильтр) — _исправлено: per-source `projectId`/`bindingId` в UI + серверная валидация привязки и объединение `(project_id, cwd)` и `(None, cwd)` перед скрытием, подтверждено Vitest, pytest и Playwright E2E_

| Субагент (повторное ревью) | Задача | Статус |
|---|---|---|
| `recheck-backend-catalog-and-long-turn` (RC1) | Дефекты B (`concurrent_write_guard` + атомарная проверка IDE), C (фоновый поток для долгих ходов OpenCode >60с), D (персистентный маркер в OpenCode `create_session`) | **Завершён** (24/24, вкл. live 63с OpenCode) |
| `recheck-backend-secrets-archive-draft-project` (RC2) | Дефекты A (стабильные ID находок + строгий отказ при неприменённой маске), B (построчная перепроверка в цикле архивирования + gating `concurrent_write_guard`), D (разделение сверки `draft_send` и создания сессии + таймауты/статусы), E (валидация `project_id`/привязки на сервере) | **Завершён** (19/19 тестов, `mypy src` 176 файлов чисто) |
| `recheck-frontend-secrets-and-all-mode` (RC3) | Дефекты A (проверка применения масок в UI + реальный E2E на 2 последовательных секрета разной длины), E (per-source `projectId`/`bindingId` в `ProjectsPanel` и `TransferWizardModal` + E2E в режиме «Все») | **Завершён** (185 Vitest + 5/5 `harness_transfer.spec.ts` вкл. real-backend Defect A & Defect E) |

## Детальный чеклист задач

### Этап 0 — Проверка протоколов
- [x] Снять версии и JSON-схемы `codex app-server generate-json-schema` (обычный и `--experimental`)
- [x] Снять версии, OpenAPI `/openapi.json`, ACP и `opencode session --help`
- [x] Провести изолированный эксперимент Codex → OpenCode (экспорт/импорт, ID, вложенность, перезапуск, повтор с одноимённым чатом)
- [x] Провести изолированный эксперимент OpenCode → Codex (`thread/start`, `thread/inject_items`, `thread/read`, `thread/turns/list`, `thread/items/list`, `thread/archive`/`unarchive`, перезапуск)
- [x] Проверить контролируемым локальным провайдером, что фактически доходит до модели на тестовом ходе
- [x] Зафиксировать обезличенные результаты в `docs/integrations/fixtures/2026-12-13-harness-transfer-stage0.json` и `docs/integrations/CAPABILITIES.md`

### Этап 1 — Нативные проекты и чаты
- [x] Миграция `0030_harness_transfers.py` (связи проектов с хранилищами, индекс внешних сессий, расширенные статусы проверок, таблицы переноса и защищённые снимки истории)
- [x] Общий интерфейс каталога и истории + реализации для Agents IDE, Codex, OpenCode (с учётом v2.3.0 `/api/*` и Codex `experimentalApi`)
- [x] Расширение `harness_capabilities.py` (разделение advertised vs e2e-verified, изоляция, инвалидация по установке/хранилищу)
- [x] API: `/api/harness_profiles/{id}/projects`, `/sessions`, `/sessions/{sid}/messages`, `POST .../sessions`, `POST .../turns` + объединение для режима «Все»
- [x] Обновление `scripts/generate_contracts.py` и фронтенд-контрактов
- [x] UI: переключатель **Agents IDE · Codex · OpenCode · Все**, нативные проекты/чаты, создание/продолжение, кеш и черновики по `(source, id)`, защита от устаревших ответов

### Этап 2 — Один чат
- [x] Серверный формат `TranscriptV1`, устойчивая пагинация, отпечатки, loss ledger, вложения, очистка инструментов, поиск/редактирование секретов
- [x] Локальное защищённое хранение снимков истории, TTL временных пакетов, явное удаление, логи без текста чатов
- [x] `POST /api/transfers/preview`, `POST /api/transfers`, `GET /api/transfers`, `GET /api/transfers/{id}`, `POST /api/transfers/{id}/actions`
- [x] Идемпотентность (ключ + хеш тела + 409 при расхождении), запись намерения до внешнего вызова, сверка маркеров (`needs_reconciliation`)
- [x] Интеграция с `worker/main.py` (короткие транзакции, lease/generation, лимит параллелизма по хранилищу, сериализация по сессии)
- [x] Повторная проверка назначения через отдельное соединение (ID, cwd, количество, упорядоченные отпечатки)
- [x] Режимы «Копировать чат в…» (только подтверждённые пары) и «Продолжить в…» (контекст / редактируемый черновик первого сообщения + опциональное LLM-резюме)
- [x] UI: мастер переноса одного чата, редактор секретов, фоновый прогресс, ссылки «Открыть в…»

### Этап 3 — Несколько чатов и проект
- [x] Множественный выбор конкретных ID через все страницы, разделение основных чатов / веток / архивов / служебных сессий
- [x] «Копировать проект в…»: привязка папки (канонический путь, ветка, HEAD, грязное состояние, занятые worktree), статус «Только в IDE до первого сообщения»
- [x] Выбор другой папки/worktree с показом отличий, multi-root сопоставление по каждому чату, детектор совпадения хранилищ
- [x] Конфликты заголовков (никогда не перезаписывать, суффикс / переход к копии / пропуск / новая копия)
- [x] Частичные ошибки (например, 29 из 30 готовы), повтор только неудачных строк, отмена с сохранением журнала
- [x] UI: меню проекта, панель множественного выбора, сопоставление корней, журнал операций

### Этап 4 — Обратимый перенос
- [x] Повторная проверка отпечатка источника после чтения, перед копированием и перед архивированием
- [x] Блокировка архива при активном запуске, открытом permission, новом сообщении, потерях, неопределённом результате или неподтверждённом восстановлении
- [x] Проверка зависимых дочерних сессий (вкл. каскад `thread/archive` в Codex)
- [x] Отдельное подтверждение архива с полным списком затрагиваемых оригиналов и веток
- [x] «Восстановить оригиналы» по журналу операции (сохраняется после перезапуска IDE) и обработка частичного архивирования
- [x] Перенос проекта в режиме «Все» (выбор источника, скрытие только выбранной привязки, сохранение Project и других профилей)

### Этап 5 — Обязательные проверки
- [x] Тест миграции существующей БД с локальными чатами и активными запусками
- [x] Краевые сценарии (>200 сообщений, одинаковые заголовки, Unicode, пустые чаты, код, большие вложения, ветки, архивы, несколько профилей одного хранилища)
- [x] Тесты отказов (сбой после проекта/сессии/середины импорта/архива, повтор из двух вкладок, перезапуск worker, параллельная запись)
- [x] Проверка неизменности файлов/HEAD/индекса Git и отсутствия автозапуска модели/инструментов при импорте
- [x] Playwright E2E от выбора исходника до открытия результата и восстановления
- [x] Итоговые проверки (`generate_contracts.py --check`, `ruff`, `mypy`, `pytest`, `eslint`, `prettier`, `vitest`, `vite build`, `playwright`) и финализация `docs/integrations/CAPABILITIES.md`

## Сводка итоговой верификации (после устранения 5 дефектов повторного ревью A–E, 2026-12-14)

- **Контракты:** `uv run --locked python ../scripts/generate_contracts.py --check` — `Server contracts are synchronized`.
- **Backend качество:** `ruff check src tests ../scripts` — 0 ошибок; `ruff format --check` на всех 25 изменённых/новых `.py` файлах — чисто; `mypy src` — 0 ошибок (176 исходных файлов).
- **Backend тесты (`tests/contracts`, `tests/unit`, `test_harness_capabilities`, `test_native_chats`, `test_transfer_engine`, `test_transfers_api`, `test_transfer_mandatory_checks`, `test_review_fixes_native`, `test_review_fixes_transfers`, `test_recheck_long_turn_and_guards`, `test_recheck_transfers`):** **211/211 passed** (0 failures), включая живые изолированные тесты против реальных `codex.exe 0.177.4` и `opencode.exe v2.3.0` (в т.ч. живой 63-секундный тест долгого ответа OpenCode с 0 `ConnectionResetError` и персистентный маркер между процессами).
- **Frontend качество и тесты:** `npm.cmd run lint` (0 предупреждений), `npm.cmd run format:check` (чисто), `npm.cmd run test` (**15 файлов / 185 тестов passed**, вкл. 18 тестов `TransferWizardModal.test.tsx`), `npm.cmd run build` (чисто).
- **Playwright E2E:** `npx playwright test tests/e2e/harness_transfer.spec.ts tests/e2e/projects.spec.ts` — **10/10 passed** (0 `pageerror`), включая 100% реальный IDE → IDE тест без подмены `/api/transfers/*` с двумя последовательными секретами разной длины в одной части текста и E2E режима «Все» с отдельными IDE/OpenCode `project_id`.

## Журнал прогресса

- **2026-12-13 20:20** — Изучен план [HARNESS_TRANSFER.md](./HARNESS_TRANSFER.md), проверено окружение. Создан файл статуса, запущены `protocol-verifier` и `codebase-auditor`.
- **2026-12-13 20:24** — Завершён архитектурный аудит кодовой базы.
- **2026-12-13 20:36** — Завершён Этап 0 (`protocol-verifier`). Подтверждены версии Codex `0.177.4` и OpenCode `v2.3.0`, сняты схемы, проведены сквозные изолированные эксперименты в обоих направлениях + Agents IDE. Определена точная матрица go/no-go.
- **2026-12-13 20:50** — Завершён `backend-foundation` (`0030_harness_transfers.py`, 6 ORM-моделей, DPAPI `TransferBlobStore`, `TranscriptV1`, 8 тестов).
- **2026-12-13 20:53** — Завершён `backend-adapters` (`adapters/catalog.py`, расширение `harness_capabilities.py`, 15 тестов).
- **2026-12-13 21:03** — Завершён `backend-native-chats` (`services/native_chats.py`, 8 тестов).
- **2026-12-13 21:10** — Завершён `backend-transfer-engine` (`services/transfers.py`, `engine/transfer_worker.py`, `worker/main.py`, 9 тестов).
- **2026-12-13 21:20** — Завершён `backend-api-contracts` (18 маршрутов в `api/transfers.py`, обновление `generated.ts` и `openapi.json`, 11 тестов).
- **2026-12-13 21:29** — Завершён `frontend-transfers-module` (`api/native_chats.ts`, `api/transfers.ts`, `TransferWizardModal.tsx`, `TransferJournalModal.tsx`, 11 тестов).
- **2026-12-13 21:31** — Завершён `backend-live-checks` и исправлены 3 бага, выявленные на живых бинарниках; 49/49 backend-тестов (вкл. живые Codex и OpenCode) зелёные.
- **2026-12-13 21:38** — Завершён `frontend-panels-integration` (`App.tsx`, `ProjectsPanel.tsx`, `ChatsPanel.tsx`, `ChatView.tsx`, `styles.css`, `vite.config.ts`, Playwright E2E `harness_transfer.spec.ts` + `projects.spec.ts` 7/7).
- **2026-12-13 21:48** — Финализированы [CAPABILITIES.md](../integrations/CAPABILITIES.md) и статус-файл [HARNESS_TRANSFER_STATUS.md](./HARNESS_TRANSFER_STATUS.md); все этапы 0–5 завершены.
- **2026-12-14 04:22** — Получен отчёт независимого ревью (`.local/reviews/harness-transfer-2026-12-14.md`) с 9 подтверждёнными дефектами (3 блокирующих, 5 высоких, 1 средний). Запущены 3 параллельных субагента (`fix-backend-catalog-and-native`, `fix-backend-transfer-safety`, `fix-frontend-wizard-and-e2e`) на непересекающихся модулях для полного устранения всех 9 дефектов и добавления реальных регрессионных и E2E-тестов.
- **2026-12-14 04:34** — Завершён `fix-backend-catalog-and-native`: устранены дефекты #4 (backend), #5 (backend — проверено вживую на реальном `opencode.exe v2.3.0` с локальным mock LLM, история user+assistant сохраняется после переоткрытия), #9 (k-way пагинация `v: 2`, 205/325 чатов без обрезки); 28/28 тестов, `mypy src` (176 файлов) и `ruff` зелёные. Ожидаются R2 и R3.
- **2026-12-14 04:35** — Завершён `fix-frontend-wizard-and-e2e`: устранены дефекты #1 (блокировка запуска при неотправленной маскировке секретов и кумулятивное сохранение масок), #2 (UI), #4 (UI `transfer_probe` в настройках и мастере), #5 (UI опрос `accepted`), #8 (UI выбор чатов проекта); `lint`, `format:check`, 183 Vitest, `build` и 9/9 Playwright (вкл. real-backend IDE→IDE E2E без подмены `/api/transfers/*`) зелёные. Ожидается завершение R2 (`fix-backend-transfer-safety`).
- **2026-12-14 04:40** — Завершён `fix-backend-transfer-safety` (#2, #3, #6, #7, #8 backend + 6 новых регрессий, вкл. live OpenCode → Codex) и обновлены 2 устаревшие проверки в `test_transfer_engine.py`. Полная сквозная верификация пройдена на 100%: контракты, `ruff` (23 файла), `mypy src` (176 файлов), **194/194** backend-тестов (вкл. live `codex.exe` и `opencode.exe`), **183/183** Vitest, `build` и **9/9** Playwright E2E. Все 9 дефектов ревью закрыты.
- **2026-12-14 05:14** — Получен повторный отчёт (`.local/reviews/harness-transfer-2026-12-14-recheck.md`): все 9 исходных дефектов подтверждены исправленными, выявлено 5 новых дефектов (A, B — блокирующие; C, D, E — высокие). Запущены 3 параллельных субагента (`RC1`, `RC2`, `RC3`) для их полного устранения и верификации.
- **2026-12-14 05:22** — Завершён `RC3` (`recheck-frontend-secrets-and-all-mode`): исправлены UI-части дефектов A и E, прошли `lint`, `format:check`, 185 Vitest, `build` и 5/5 Playwright `harness_transfer.spec.ts` (включая реальный IDE → IDE E2E с двумя последовательными секретами разной длины и E2E режима «Все» с внешним `project_id`). Ожидаются отчёты `RC1` и `RC2`.
- **2026-12-14 05:27** — Завершён `RC2` (`recheck-backend-secrets-archive-draft-project`): исправлены A (`domain/transcript.py` content-anchored ID + `apply_redactions_detailed`), B (построчная перепроверка в Phase 3 + `concurrent_write_guard`), D (разделение сверки `draft_send` и создания сессии + `httpx.ReadTimeout`/`failed`/`running`), E (валидация привязки и `source_project_id`); 19/19 тестов и `mypy src` зелёные. Ожидается `RC1`.
- **2026-12-14 05:35** — Завершён `RC1` (`recheck-backend-catalog-and-long-turn`, вкл. живой 63-секундный тест OpenCode `v2.3.0` с 0 `ConnectionResetError`), закрыт краевой случай объединения `(project_id, cwd)` и `(None, cwd)` перед скрытием привязки. Полная верификация пройдена: **211/211** backend-тестов, **185/185** Vitest, **10/10** Playwright E2E, `ruff`, `mypy src`, `eslint`, `prettier`, `vite build` и синхронизация контрактов. Все 5 дефектов повторного ревью (A–E) закрыты; обновлены `CAPABILITIES.md` и статус-файл.
