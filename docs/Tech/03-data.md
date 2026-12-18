# 03-data.md — Хранение данных, форматы индексов и графа знаний

## 1. Структура инвертированного индекса (`data/index/`)

Индекс формируется офлайн сервисом `search_engine_indexer` и читается сервисом `search_engine_core` в режиме `read-only` с использованием механизма `mmap`.

```text
data/index/
├── lexicon.bin         # Словарь: отсортированные по байтам UTF-8 термы с df и положением списка постингов
├── postings.bin        # Сжатые списки постингов <doc_id, tf> (VByte, дельта по doc_id)
├── doc_lengths.bin     # Длины документов |d| в токенах: пары <doc_id, length>, отсортированы по doc_id
├── metadata.json       # Общая статистика: N, avgdl, размер словаря, версии, timestamp
└── graph.db            # Локальная база данных связей графа тредов (SQLite)
```

### 1.1. Бинарный контракт (версия формата `1`)

Контракт между Ролью 1 (запись) и Ролью 2 (чтение). Все целые — **little-endian**; `varint` — LEB128: 7 бит данных на байт, младшие группы первыми, старший бит байта = «есть следующий байт». Термы — UTF-8, нижний регистр (`casefold`), результат токенизатора из раздела 5; $doc\_id$ — `Id` вопроса Stack Overflow (`uint32`).

**`lexicon.bin`**
```text
header:  magic "ELX1" (4 байта) | format_version uint32 = 1 | vocab_size uint32
record × vocab_size, строго по возрастанию терма (сравнение байтов UTF-8):
         term_len uint16 | term (term_len байт) | df uint32 | offset uint64 | length uint32
```
`offset` и `length` — положение (в байтах) списка постингов терма в `postings.bin`. Ядро читает файл последовательно при старте и строит хеш-таблицу `терм -> (df, offset, length)`; файл отсортирован, что допускает и бинарный поиск по `mmap` после построения таблицы смещений. Это режим без sidecar (dict-режим): при наличии `lexicon.db` (п. 1.3) ядро строит ленивые структуры и не грузит словарь целиком (п. 1.4).

**`postings.bin`**
```text
header:  magic "EPS1" (4 байта) | format_version uint32 = 1
далее списки постингов подряд (границы — из lexicon.bin).
список терма с df документами: df пар, документы по возрастанию doc_id:
         varint(doc_id_i − doc_id_{i−1})  varint(tf_i)       # для i = 0 предыдущий doc_id = 0
```
Позиции токенов не хранятся (КТ2). Число пар в списке равно $DF(t)$ из `lexicon.bin`. $TF$ хранится как `varint` без ограничения 16 бит.

**`doc_lengths.bin`**
```text
header:  magic "EDL1" (4 байта) | format_version uint32 = 1 | N uint32
record × N, по возрастанию doc_id:  doc_id uint32 | length uint32
```
$length = |d|$ — число всех эмитированных токенов документа (п. 5.4). $N$ и $avgdl = \frac{1}{N}\sum_d |d|$ дублируются в `metadata.json`.

**`metadata.json`**
```json
{
  "format_version": 1,
  "tokenizer_version": "1",
  "index_mode": "sample",
  "num_documents": 0,
  "avg_doc_length": 0.0,
  "total_tokens": 0,
  "vocabulary_size": 0,
  "build_timestamp": 0,
  "source": {}
}
```
Ядро обязано отказаться загружать индекс, если `format_version` или `tokenizer_version` не поддерживаются, и считать $N$ и $avgdl$ из этого файла (а не пересчитывать). Поле `index_mode` принимает `sample` (п. 4.5), `corpus` (п. 4.9), `full` (п. 4.6); в режиме `full` поле `source` содержит параметры full-сборки (K, min_score, число документов/рёбер, ссылка на `full_manifest.json`), а `vocabulary_size` — размер словаря, который ленивое ядро берёт из metadata вместо сканирования `lexicon.db` (п. 1.4). Поле `source` для `sample` содержит параметры выборки и ссылку на `sample_manifest.json` (раздел 4.5).

### 1.2. Построение (SPIMI)

1. Документы поступают в порядке возрастания `doc_id` (режим `sample`) или произвольно (режим `full`, шарды пересекаются по диапазону `doc_id`). Для каждого документа токенизатор строит текст `Title + очищенный Body вопроса + очищенный Body принятого ответа` (п. 4.3, 5.1).
2. Токены накапливаются в блоке в памяти: `терм -> [(doc_id, tf)]`. Блок сбрасывается на диск во временный файл (внутренний формат индексатора, не контракт), как только число накопленных постингов превысит `SPIMI_BLOCK_POSTINGS` (по умолчанию 2 000 000; это держит пик ОЗУ в пределах бюджета ≤ 4 ГБ).
3. Блоки сливаются k-way слиянием по терму; постинги одного терма из разных блоков склеиваются по возрастанию `doc_id` (каждый документ лежит ровно в одном блоке, поэтому суммирование `tf` не требуется). Результат пишется потоком в `postings.bin` и `lexicon.bin`, затем записываются `doc_lengths.bin` и `metadata.json`; временные блоки удаляются.
4. Атомарность: каталог индекса может быть точкой монтирования тома, поэтому его нельзя переименовать. Файлы собираются в `<INDEX_OUTPUT_PATH>/.building/`, затем переносятся на место через `os.replace`, а **`metadata.json` записывается последним и служит маркером готовности**: индекс без `metadata.json` считается неполным, ядро не должно его загружать. Дополнительные артефакты (`graph.db`, `sample_manifest.json`) готовятся индексатором заранее во временном каталоге и публикуются тем же шагом, **до** маркера: либо ядро видит новый индекс целиком, либо прежний.

### 1.3. Sidecar-словарь `lexicon.db` (режим `full`, КТ3)

Параллельно с бинарным `lexicon.bin` индексатор при слиянии (T3: `finalize_index` / `_write_postings_and_lexicon` в `spimi.py`) пишет SQLite-файл `lexicon.db` в каталог сборки (`.building`); он публикуется вместе с индексом **до** `metadata.json` существующим `_publish` (`INDEX_FILES` пополняется `"lexicon.db"`, порядок: бинарные файлы, `graph.db`/`sample_manifest.json`, `lexicon.db`, маркер последним).

Схема (единственная таблица; пишется в том же цикле слияния, что и `lexicon.bin`):

```sql
CREATE TABLE lexicon (
    term    TEXT PRIMARY KEY,   -- UTF-8 терм, нижний регистр (тот же, что в lexicon.bin)
    df      INTEGER NOT NULL,   -- число документов с термом, DF(t)
    offset  INTEGER NOT NULL,   -- смещение списка постингов в postings.bin (байты)
    length  INTEGER NOT NULL    -- длина списка постингов (байты)
);
```

- Прагмы сборки: `PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF` (это артефакт сборки, а не контракт чтения — ядро открывает файл read-only, п. 1.4); вставка батчами по 5000, commit в конце слияния.
- **Бинарный контракт не меняется**: `lexicon.bin`, `postings.bin`, `doc_lengths.bin` и `FORMAT_VERSION=1` остаются побайтно детерминированными (п. 1.1, 4.8). `lexicon.db` из побайтного детерминизма **исключён** — проверяется логическая эквивалентность `read_lexicon(lexicon.bin)` (те же пары `(term, df, offset, length)` для каждого терма; T3, T6).
- **Обратная совместимость:** отсутствие `lexicon.db` (индексы `sample`/`corpus`, собранные до итерации 3) — прежний dict-режим ядра (п. 1.4); существующие тесты ядра не ломаются (T7, T8).

### 1.4. Ленивое ядро (чтение full-индекса, бюджет RAM процесса ~300–600 МБ)

`Index.load` (`services/search_engine_core/src/core/engine.py`) выбирает режим по наличию sidecar:

1. **`lexicon.db` отсутствует** → текущий dict-режим: `read_lexicon(lexicon.bin)` целиком в `Dict[str, LexiconEntry]`, `read_doc_lengths(doc_lengths.bin)` целиком в `Dict[int, int]` (п. 1.1).
2. **`lexicon.db` присутствует** → ленивые структуры (T7, модуль `engine.py` или новый `lazy.py`):
   - `LazyLexicon` — SQLite read-only (`file:...?mode=ro`), точечный запрос по терму, возвращает тот же `LexiconEntry(df, offset, length)`; опциональный LRU-кэш горячих термов ≤ 10000 (не обязателен). Отсутствующий терм → `None`/`KeyError` по фиксированному протоколу (T6). `len()`/`vocabulary_size` — из `metadata["vocabulary_size"]`, без сканирования таблицы (в файле нет заголовка с vocab_size, в отличие от `lexicon.bin`).
   - `LazyDocLengths` — `mmap` по `doc_lengths.bin` + `bisect` по записям `<II` (8 байт; файл уже отсортован по `doc_id`: `_write_doc_lengths` пишет `sorted(lengths)`); отсутствующий `doc_id` → поведение как у `dict.get` (0 в формуле BM25, п. 1.1). Файл не материализуется в RAM целиком (проверяется через интерфейс, не psutil — T6).
   - `iter_postings(path, entry)` — генератор: потоковый varint-декод (`decode_varint`, п. 1.1), те же пары `(doc_id, tf)`, что `read_postings`, без материализации списка; `Index.get_postings` остаётся для совместимости, поиск использует генератор.
   - `Engine.search`: аккумулятор `doc_scores` (dict) после каждого терма при `len > cfg.max_scored` отсекается до top по частичному скору (`heapq.nlargest(cfg.max_scored, ...)`; `CORE_MAX_SCORED` default 2_000_000, `CoreConfig.from_env`, T7) — осознанный компромисс памяти для патологически частотных терминов; финальный отбор — `heapq.nlargest(top_k, ...)` с сохранением порядка ties (score DESC, doc_id ASC); обогащение из `graph.db`: новый лёгкий `ThreadStore.tags(doc_ids)` (SELECT `doc_id, tags` без тел) для фильтрации всех кандидатов, `thread_store.nodes(...)` с телами ответов — только для финального top-k; `total_hits` — по-прежнему число прошедших фильтр кандидатов (семантика не меняется).

Ленивый режим не меняет gRPC-контракт (`protos/search.proto`) и REST gateway — только внутренние структуры ядра (T7, T8).

---

## 2. Граф связанных тредов (`graph.db`)

Связи графа формируются индексатором и сохраняются в легковесной встраиваемой базе данных SQLite (`data/index/graph.db`).
Такой подход устраняет необходимость ручного управления бинарными смещениями и гарантирует мгновенную точечную выборку 1-hop/2-hop окрестностей по B-Tree индексу ($< 1$ мс).

### Схема базы данных `graph.db`

#### Таблица связей `thread_links` (Ребра графа)
```sql
CREATE TABLE thread_links (
    source_doc_id INTEGER NOT NULL,
    target_doc_id INTEGER NOT NULL,
    link_type     TEXT NOT NULL,    -- 'DUPLICATE_OF' | 'LINKED_IN_ANSWER'
    weight        REAL DEFAULT 1.0,
    PRIMARY KEY (source_doc_id, target_doc_id, link_type)
);

CREATE INDEX idx_thread_links_source ON thread_links(source_doc_id);
CREATE INDEX idx_thread_links_target ON thread_links(target_doc_id);
```

#### Таблица метаданных `thread_nodes` (Узлы графа и детали)
```sql
CREATE TABLE thread_nodes (
    doc_id              INTEGER PRIMARY KEY,
    title               TEXT NOT NULL,
    snippet             TEXT NOT NULL,
    has_accepted_answer BOOLEAN DEFAULT FALSE,
    tags                TEXT,         -- сериализованный JSON-список, например '["java", "spring"]'
    question_score      INTEGER DEFAULT 0,
    best_answer_score   INTEGER DEFAULT 0,
    best_answer_body    TEXT,         -- полный текст ответа (для GetThreadDetails)
    accepted_answer_id  INTEGER DEFAULT 0,  -- Id принятого ответа (0, если нет); SearchHit.accepted_answer_id
    created_at          INTEGER DEFAULT 0   -- дата создания вопроса, Unix-время UTC (с); SearchHit.created_at
);
```

Содержимое полей `thread_nodes` (контракт Роли 1 → Роли 2):
- `snippet` — текст вопроса после `clean_html` (п. 5.1), пробельные символы схлопнуты, длина ≤ 300 символов (при обрезке в конце `…`).
- `best_answer_body` — тело принятого ответа **как в дампе (HTML)**: подсветка кода на фронтенде опирается на `<pre><code>`; санитизацию HTML перед выводом выполняют Gateway/Frontend.
- `tags` — JSON-массив строк (`["c#", ".net"]`); `has_accepted_answer` — `1` для тредов выборки и для документов режима `corpus`, у которых выделен ответ (п. 4.9), иначе `0`.
- Файл создаётся индексатором целиком (без инкрементальных обновлений) и публикуется вместе с остальными артефактами индекса (п. 1.2, шаг 4).

- **Запись (Роль 1, `search_engine_indexer`):** 
  - Пакетная вставка связей транзакциями при потоковом разборе `PostLinks.xml`.
  - Заполнение метаданных узлов при разборе `Posts.xml`.
- **Чтение (Роль 2, `search_engine_core`):** 
  - Выборка подграфа в режиме read-only (`file:data/index/graph.db?mode=ro`):
    1. Нахождение смежных ID:
       ```sql
       SELECT target_doc_id, link_type, weight FROM thread_links WHERE source_doc_id IN (?, ?, ...);
       ```
    2. Извлечение метаданных для всех узлов окрестности:
       ```sql
       SELECT doc_id, title, snippet, has_accepted_answer, tags, question_score, best_answer_score 
       FROM thread_nodes WHERE doc_id IN (?, ?, ...);
       ```
    3. Выборка деталей треда по клику (`GetThreadDetails`):
       ```sql
       SELECT title, best_answer_body FROM thread_nodes WHERE doc_id = ?;
       ```

---

## 3. База данных пользователей, сессий и чатов Gateway (PostgreSQL)

В качестве СУБД для сервиса `gateway` используется **PostgreSQL 18+**.
Все первичные ключи используют стандарт **UUIDv7** с нативным встроенным генератором `uuidv7()` ядра PostgreSQL (time-ordered идентификаторы, обеспечивающие естественную хронологическую сортировку B-Tree индексов без фрагментации).

### 3.1. Схема таблиц

```mermaid
erDiagram
    users ||--o{ user_sso_accounts : "SSO провайдеры"
    users ||--o{ user_sessions : "активные сессии"
    users ||--o{ chats : "владеет диалогами"
    chats ||--o{ chat_messages : "содержит сообщения"
    chat_messages ||--o{ chat_message_tags : "размечены тегами"
    tags ||--o{ chat_message_tags : "входит в сообщения"
    users ||--o{ audit_logs : "совершает действия"

    users {
        uuid id PK "UUIDv7"
        text email UK "Уникальный email (CHECK <= 255)"
        text username "Отображаемое имя (CHECK <= 100)"
        text avatar_url "Прокси-путь /api/v1/users/{id}/avatar (ADR-010)"
        text password_hash "Хэш пароля bcrypt (NULL для чистого SSO)"
        text role "user | admin (CHECK, RBAC)"
        text profession "Профессиональная роль из UI (<= 100)"
        text gender "Male | Female | Not specified (CHECK)"
        text language "English | Русский (CHECK)"
        boolean is_active "Флаг активности"
        timestamptz created_at "Время создания"
        timestamptz updated_at "Время обновления"
        timestamptz last_login_at "Последний вход"
    }

    user_sso_accounts {
        uuid id PK "UUIDv7"
        uuid user_id FK "Ссылка на users(id)"
        text provider "google | yandex | github (CHECK)"
        text provider_user_id "Внешний ID пользователя в IdP"
        text email "Email от провайдера"
        jsonb profile_data "Метаданные профиля (логин, имя и др.)"
        timestamptz created_at "Время привязки"
        timestamptz updated_at "Время обновления"
    }

    user_sessions {
        uuid id PK "UUIDv7"
        uuid user_id FK "Ссылка на users(id)"
        text refresh_token_hash UK "SHA-256 хэш (CHECK length = 64)"
        text user_agent "Клиентский User-Agent"
        inet client_ip "IP-адрес инициатора"
        boolean is_revoked "Флаг отзыва сессии"
        timestamptz expires_at "Срок действия сессии (TTL)"
        timestamptz created_at "Время создания"
        timestamptz last_used_at "Время последнего обновления"
    }

    chats {
        uuid id PK "UUIDv7"
        uuid user_id FK "Ссылка на users(id)"
        text title "Заголовок чата (CHECK <= 255)"
        boolean is_pinned "Закреплен ли в сайдбаре"
        text memory "Компактная память RAG, remember-блок модели (000004, ADR-014)"
        timestamptz created_at "Время создания"
        timestamptz updated_at "Время последнего сообщения"
    }

    chat_messages {
        uuid id PK "UUIDv7"
        uuid chat_id FK "Ссылка на chats(id)"
        text sender_role "user | assistant | system (CHECK)"
        text message_type "text | error_report | rag_solution (CHECK)"
        text content "Текст: запрос user / решение assistant (000002)"
        text code "Блок кода решения assistant (000002)"
        jsonb error_context "Контекст ошибки (язык, стектрейс, ошибка)"
        jsonb rag_sources "Источники SO (doc_id, question_score, bm25_score, title, url)"
        jsonb token_usage "Статистика токенов"
        timestamptz created_at "Время отправки сообщения"
    }

    tags {
        uuid id PK "UUIDv7"
        text name UK "Нормализованное имя тега (CHECK <= 50)"
        timestamptz created_at "Время создания"
    }

    chat_message_tags {
        uuid chat_message_id PK,FK "Ссылка на chat_messages(id)"
        uuid tag_id PK,FK "Ссылка на tags(id)"
    }

    audit_logs {
        uuid id PK "UUIDv7"
        uuid user_id FK "Ссылка на users(id)"
        text action "Код действия (CHECK <= 100)"
        inet client_ip "IP адрес"
        jsonb details "Контекст события"
        timestamptz created_at "Время события"
    }
```

### 3.2. Описание таблиц и ограничений

1. **`users`:** Учетные записи пользователей.
   - `id`: UUID (UUIDv7, PK).
   - `email`: TEXT NOT NULL UNIQUE CHECK (length(email) <= 255).
   - `username`: TEXT NOT NULL CHECK (length(username) <= 100).
   - `avatar_url`: TEXT NULL — прокси-путь `/api/v1/users/{id}/avatar` (ADR-010; объект лежит в Garage, наружу не публикуется).
   - `password_hash`: TEXT NULL CHECK (password_hash IS NULL OR length(password_hash) <= 255) — bcrypt-хэш (cost 12); legacy `salt:sha256` принимается при входе и перехэшируется. Для SSO-пользователей `NULL`.
   - `role`: TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')) — RBAC, клиенту недоступен для изменения.
   - `profession`: TEXT NOT NULL DEFAULT 'Backend developer' CHECK (length(profession) <= 100) — профессиональная «роль» из профиля UI (миграция `000002`).
   - `gender`: TEXT NOT NULL DEFAULT 'Not specified' CHECK (gender IN ('Male', 'Female', 'Not specified')) — дропдаун профиля (миграция `000002`).
   - `language`: TEXT NOT NULL DEFAULT 'English' CHECK (language IN ('English', 'Русский')) — язык интерфейса (миграция `000002`).
   - `is_active`: BOOLEAN NOT NULL DEFAULT TRUE.
   - `created_at`, `updated_at`: TIMESTAMPTZ NOT NULL DEFAULT NOW().
   - `last_login_at`: TIMESTAMPTZ NULL.
   - Индексы: `idx_users_email` (UNIQUE), `idx_users_role`.

2. **`user_sso_accounts`:** Привязанные SSO-аккаунты.
   - `provider`: TEXT NOT NULL CHECK (provider IN ('google', 'yandex', 'github')).
   - `provider_user_id`: TEXT NOT NULL CHECK (length(provider_user_id) <= 255).
   - `email`: TEXT NULL CHECK (email IS NULL OR length(email) <= 255).
   - `profile_data`: JSONB NOT NULL DEFAULT '{}'::jsonb.
   - Ограничения: `UNIQUE (provider, provider_user_id)`, `FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE`.
   - Индексы: `idx_sso_user_id`.

3. **`user_sessions`:** Активные пользовательские сессии и хэши refresh-токенов.
   - `refresh_token_hash`: TEXT NOT NULL UNIQUE CHECK (length(refresh_token_hash) = 64) — SHA-256 в hex.
   - `user_agent`: TEXT NULL, `client_ip`: INET NULL.
   - `is_revoked`: BOOLEAN NOT NULL DEFAULT FALSE.
   - `expires_at`: TIMESTAMPTZ NOT NULL, `last_used_at`: TIMESTAMPTZ NOT NULL DEFAULT NOW().
   - Ограничения: `FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE`.
   - Индексы: `idx_sessions_user_id`, `idx_sessions_active_expiry` (частичный по `WHERE is_revoked = FALSE`).

4. **`chats`:** Диалоги и история запросов в Web UI (`Recent chats`).
   - `title`: TEXT NOT NULL DEFAULT 'Новый чат' CHECK (length(title) <= 255).
   - `is_pinned`: BOOLEAN NOT NULL DEFAULT FALSE.
   - `memory`: TEXT NOT NULL DEFAULT '' — компактная память чата для RAG (факты о стеке/ошибке), обновляется моделью через remember-блок (миграция `000004`, ADR-014).
   - Ограничения: `FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE`.
   - Индексы: `idx_chats_user_updated` (`(user_id, updated_at DESC)`), `idx_chats_title_trgm` (GIN триграммный поиск).

5. **`chat_messages`:** Сообщения в диалоге (запросы пользователей и ответы RAG).
   - `sender_role`: TEXT NOT NULL CHECK (sender_role IN ('user', 'assistant', 'system')).
   - `message_type`: TEXT NOT NULL DEFAULT 'error_report' CHECK (message_type IN ('text', 'error_report', 'rag_solution')).
   - `content`: TEXT NULL — текст сообщения: исходный запрос для `user`, синтезированное решение для `assistant` (миграция `000002`, ADR-010).
   - `code`: TEXT NULL — блок исправленного кода решения, только `assistant` (миграция `000002`).
   - `error_context`: JSONB NULL (тип ошибки, стектрейс, язык, исходный ввод `raw_query` со скобками тегов).
   - `rag_sources`: JSONB NULL (массив `[{doc_id, title, url, snippet, tags, question_score, bm25_score, is_accepted}]`; `question_score` — голоса SO, `bm25_score` — релевантность).
   - `token_usage`: JSONB NULL (`{prompt_tokens, completion_tokens, total_tokens}`).
   - Ограничения: `FOREIGN KEY (chat_id) REFERENCES chats(id) ON DELETE CASCADE`.
   - Индексы: `idx_messages_chat_created` (`(chat_id, created_at ASC)`).

6. **`tags` и `chat_message_tags`:** Нормализованный каталог тегов.
   - `tags`: `id` (UUIDv7, PK), `name` TEXT NOT NULL UNIQUE CHECK (length(name) <= 50), `created_at` TIMESTAMPTZ.
   - `chat_message_tags`: `(chat_message_id, tag_id)` (PK), внешние ключи с `ON DELETE CASCADE`. Индекс `idx_cmt_tag_id`.

7. **`audit_logs`:** Журнал безопасности и административных действий.
   - `action`: TEXT NOT NULL CHECK (length(action) <= 100), `details`: JSONB NOT NULL DEFAULT '{}'::jsonb.
   - Индексы: `idx_audit_logs_user_id`, `idx_audit_logs_created_at DESC`.

### 3.3. Объектное хранилище аватарок (Garage / S3)

Для хранения загружаемых аватарок пользователей используется совместимое с Amazon S3 объектное хранилище **Garage** (решение ADR-010 заменяет прежнюю схему «публичный WebP-URL»):
- **Бакет:** `errorium-avatars` (приватный; публичный доступ к бакету не открывается).
- **Путь к объекту:** `avatars/{user_id}` — один объект на пользователя, перезапись при каждой загрузке; Content-Type сохраняется в метаданных объекта.
- **Формат:** оригинал PNG/JPEG/WebP/GIF ≤ 5 МиБ, тип определяется сниффингом содержимого. Конвертация в WebP на стороне Gateway **не выполняется** (в Go нет stdlib-энкодера WebP, cgo-библиотеки неоправданно тяжёлые).
- **Выдача:** публичный прокси-эндпоинт `GET /api/v1/users/{id}/avatar` — Gateway стримит объект из S3 с его Content-Type, `Cache-Control` и `ETag`. Причина: тег `<img>` во фронтенде не может передать Bearer-токен.
- **Ссылка в БД:** в поле `users.avatar_url` сохраняется относительный прокси-путь `/api/v1/users/{id}/avatar` (nginx фронтенда проксирует `/api/` на gateway).

### 3.4. Политика доступа для MCP (Model Context Protocol)

**Открытый доступ без токенов** (ADR-012, решение владельца 2026-11-19; заменяет гибрид из ADR-011 до его реализации):
- `GET /sse` и `POST /mcp/messages` работают без авторизации — для всех локальных AI-агентов.
- Таблицы `mcp_tokens` в БД **нет**; персональные MCP-токены не выпускаются.
- Защита от абьюза — лимиты в памяти gateway (не по IP-запросам, чтобы не блокировать зал за общим NAT на защите):
  - ≤ `MCP_MAX_SESSIONS_PER_IP` (100) одновременных SSE-сессий с одного IP (X-Real-IP от nginx, fallback RemoteAddr) → 429 + Retry-After;
  - ≤ `MCP_MAX_SESSIONS` (200) сессий глобально → 503;
  - ≤ `MCP_CALLS_PER_MIN` (60) `tools/call` в минуту на сессию → 429;
  - ≤ `LLM_MAX_CONCURRENT` (8) одновременных LLM-вызовов глобально (все потребители: RAG, чаты, MCP) → ожидание до 2 с, затем деградация до шаблонного синтеза.

### 3.5. Механизм версионирования и применения миграций (embed.FS)

Миграции схемы БД встроены непосредственно в исполняемый файл Gateway с помощью механизма Go **`embed.FS`** (`services/gateway/migrations/migrations.go`).
- **Автоматический накат при старте:** При запуске Gateway считывает `AUTO_MIGRATE=true` (по умолчанию включено), подключается к PostgreSQL и атомарно накатывает ожидающие `.up.sql` миграции через драйвер `golang-migrate/v4/source/iofs`.
- **Изоляция инфраструктуры:** Контейнер `postgres` в `docker-compose` остается полностью чистым от скриптов инициализации (устранен антипаттерн разового монтирования в `/docker-entrypoint-initdb.d/`), а версионирование схемы (`schema_migrations`) ведется стандартными средствами мигратора.
- **Миграция `000002_profile_and_message_content`** (итерация «Ядро + стабы», ADR-010): добавляет `users.profession`, `users.gender`, `users.language` и `chat_messages.content`, `chat_messages.code`.
- **Миграция `000003_iteration2`** (итерация 2, ADR-011/012): добавляет `password_reset_tokens` (`id`, `user_id FK`, `token_hash UNIQUE`, `expires_at`, `used_at`, `created_at`), `sso_auth_states` (`state TEXT PK`, `provider`, `redirect_to`, `expires_at`), `rag_config` (одна строка `id=1`: `provider`, `base_url`, `model`, `system_prompt`, `temperature`, `max_tokens`, `updated_at`). Таблица `mcp_tokens` НЕ создаётся (ADR-012: MCP без токенов).
- **Миграция `000004_chat_memory`** (ADR-014): добавляет `chats.memory` (TEXT NOT NULL DEFAULT '') — память чата для RAG: окно из 5 последних сообщений + компактная ячейка фактов, обновляемая remember-блоком модели; блок извлекается gateway и пользователю не показывается.

---

## 4. Источник данных Stack Overflow и стратегия формирования корпуса (Indexer, Роль 1)

### 4.1. Факты об исходном архиве (измерены 2026-11-18)

Источник — официальный дамп Stack Exchange `stackoverflow.com.7z` (68 946 936 349 байт ≈ 64 ГиБ). Архив **несолидный**: 10 независимых блоков LZMA2:22, каждый файл извлекается отдельно, без чтения соседних.

| Файл в архиве | Распаковано | Используется |
| :--- | :--- | :--- |
| `Posts.xml` | 105.6 ГБ (24.14 млн вопросов, 36.08 млн ответов, по ~57 тыс. tag-wiki типов 4 и 5) | Да (поток) |
| `PostLinks.xml` | 0.8 ГБ | Да (поток) |
| `Tags.xml` | 5.9 МБ | Да |
| `PostHistory.xml`, `Comments.xml`, `Votes.xml`, `Users.xml`, `Badges.xml` | 185 / 28 / 24 / 8 / 6.5 ГБ | **Нет** |

Формат `Posts.xml`: UTF-8 с BOM, окончания строк CRLF, одна запись `<row .../>` на строку, текст в атрибутах экранирован XML-сущностями (`&lt;`, `&amp;`, `&#xA;`). Поле `Tags` имеет вид `<c++><c#><.net>`.

**Порядок записей:** `Posts.xml` **не отсортирован по `Id`**; вопросы и ответы перемешаны крупными блоками по всему файлу (первые `Id` по 5-гибибайтным блокам: 145, 7.2 млн, 11.6 млн, 11.5 млн, 32.5 млн, ...), а ответ не обязан лежать рядом со своим вопросом. На префиксе 3 ГиБ у 48% вопросов есть `AcceptedAnswerId`, но сам принятый ответ найден лишь в 12% случаев. Следовательно, **префиксный срез («первые N ГБ») запрещён как способ формирования корпуса**: он даёт вопросы без ответов и смещён в ранние годы.

### 4.2. Принцип: поток без распаковки на диск

- Сырые XML **никогда не распаковываются на диск целиком**. Индексатор читает файл потоком: `7zz x -so <archive> Posts.xml` (stdout), в обработку попадает построчный итератор.
- Допустимы два источника, выбираются автоматически: (а) архив `SO_DUMP_ARCHIVE` (по умолчанию), (б) уже распакованные `Posts.xml` / `PostLinks.xml` / `Tags.xml` в `RAW_DATA_PATH`.
- Контейнер индексатора содержит 7-Zip (`7zz`) и монтирует каталог с архивом **только на чтение**. Ограничение хост-окружения (Docker + Make) сохраняется.
- Пропускная способность потока ≈ 180 МБ/с и выше; полный проход `Posts.xml` ≈ 10 минут на 4 ядрах. Это дёшево, поэтому стратегия ниже допускает несколько проходов.

### 4.3. Документ и состав корпуса

- **Документ = тред Stack Overflow:** `doc_id` = `Id` вопроса (`PostTypeId=1`). Это согласуется с `SearchHit.doc_id` в `protos/search.proto`.
- **Тред валиден**, если есть `AcceptedAnswerId` и запись ответа с этим `Id` присутствует в потоке. Фильтр качества: `Score >= SAMPLE_MIN_SCORE` (по умолчанию 1). Тред без принятого ответа в корпус не входит (в `graph.db` ему нечего показывать по клику).
- **Индексируемый текст** `Title` + `Body` вопроса + `Body` принятого ответа, HTML снят, содержимое `<code>`/`<pre>` сохранено как токены кода (правила токенизатора — `AGENTS.md`, п. 2.3). `thread_nodes.best_answer_body` = тело принятого ответа.
- Типы постов 3–7 (tag-wiki, мод-посты) игнорируются.

### 4.4. Режимы работы

Режим выбирается подкомандой CLI (`python -m indexer sample` / `corpus` / `full`, п. 4.10); отдельной переменной окружения для режима нет — `full` включает шардирование по хешу (4.6) и параллельные стримящие воркеры (`FULL_WORKERS`, default 4, п. 4.7).

| Режим | Контрольная точка | Что обрабатывается | Бюджет диска (оценка) |
| :--- | :--- | :--- | :--- |
| `sample` | КТ2 | Детерминированная случайная выборка тредов + их соседи по графу | ≈ 2 ГиБ при `SAMPLE_DENOM=100` |
| `full` | КТ3 | Весь корпус по шардам без выборок на диск (4.6) | ~33 ГБ итог (`graph.db` ~25 ГБ, `postings.bin` ~6 ГБ, `lexicon.bin` ~1–1.2 ГБ, `doc_lengths.bin` ~0.1 ГБ) + пик сборки ~65 ГБ с очисткой (4.6) |
| `corpus` | КТ2 (benchmark в рантайме) | Небольшой файл документов из репозитория (4.9) | Единицы МБ |

### 4.5. Режим `sample`: хеш-выборка + расширение графа

Выборка по хешу идентификатора треда равномерна по годам, тегам и языкам и воспроизводима. Хеш:

```text
h(id) = (id * 2654435761) mod 2^32        # мультипликативный хеш Кнута
в выборке S:  h(id) mod SAMPLE_DENOM == SAMPLE_RESIDUE   # по умолчанию 100 и 0
```

Для ответа проверяется хеш `ParentId` (а не собственного `Id`), поэтому вопрос и его ответы попадают в выборку вместе независимо от порядка строк в файле, и состояние между строками не хранится.

> [!IMPORTANT]
> Простая выборка 1% разрушает граф: ребро `PostLinks` выживает с вероятностью $p^2 = 10^{-4}$. Поэтому корпус расширяется соседями по связям, а рёбра графа строятся только между документами корпуса.

Алгоритм (воспроизводимый, ≈ 12–15 минут суммарно):

1. **Проход 0 — `PostLinks.xml` (0.8 ГБ, ~1 мин).** Для каждой связи, у которой хотя бы один конец (`PostId` или `RelatedPostId`) входит в `S`, добавить второй конец в множество соседей $N(S)$ (не более `GRAPH_MAX_NEIGHBORS=20` на узел, чтобы хабы с тысячами дубликатов не раздували корпус). Корпус $C = S \cup N(S)$ — множество идентификаторов, в памяти ≈ 10–50 МБ.
2. **Проход 1 — `Posts.xml` (весь поток, ≈ 10 мин).** Записать в `data/raw/sample/Posts.sample.xml` строки, где `PostTypeId=1` и `Id ∈ C`, либо `PostTypeId=2` и `ParentId ∈ C`. Строки пишутся как есть (CRLF/BOM нормализуются); ожидаемый размер ≈ 1 ГиБ при `SAMPLE_DENOM=100`.
3. **Проход 2 — `Tags.xml` и `PostLinks.xml`.** `Tags.xml` копируется целиком; из `PostLinks.xml` оставляются связи, у которых **оба** конца — валидные треды корпуса (после применения фильтра 4.3).
4. **Сборка документов (SPIMI).** Из `Posts.sample.xml` соединяются вопрос и его принятый ответ, невалидные треды отбрасываются, остальное идёт в токенизатор и построение индекса (форматы артефактов — разделы 1–2 выше).
5. **Манифест выборки** `data/index/sample_manifest.json`: `SAMPLE_DENOM`, `SAMPLE_RESIDUE`, `SAMPLE_MIN_SCORE`, `GRAPH_MAX_NEIGHBORS`, имя и размер архива (или файлов в `RAW_DATA_PATH`), версия `7zz`, число отобранных вопросов и ответов, число валидных тредов и рёбер, размер `Posts.sample.xml` и его SHA-256. Одинаковые параметры обязаны давать побайтно одинаковый `Posts.sample.xml`.

Память на шаге 4: `Posts.sample.xml` читается дважды. Первый проход отбирает валидные вопросы (есть `AcceptedAnswerId`, `Score ≥ SAMPLE_MIN_SCORE`) и запоминает `Id` их принятых ответов; второй проход оставляет только эти вопросы и ответы. В ОЗУ одновременно находятся лишь валидные треды.

**Замер на реальном архиве (2026-11-18, `SAMPLE_DENOM=100`, `SAMPLE_MIN_SCORE=1`, `GRAPH_MAX_NEIGHBORS=20`; код запущен на хосте, Apple Silicon, один процесс Python + `7zz`):**

| Показатель | Значение |
| :--- | :--- |
| Время полного прогона (все 5 этапов) | 274 с (≈ 4.6 мин) на хосте; 398 с (≈ 6.6 мин) через `make index-sample` в Docker |
| Пик ОЗУ (`maximum resident set size`) | 852 МБ на хосте; 799 МиБ в контейнере под `mem_limit: 4g` |
| Соседи вне выборки ($\lvert N(S)\rvert$) | 96 022 |
| Отобрано вопросов / ответов | 337 129 / 730 630 |
| `Posts.sample.xml` | 1.73 ГиБ (1 857 424 721 байт) |
| Валидных тредов ($N$) | 120 352 (36% отобранных вопросов) |
| Рёбер графа | 39 297 (`LINKED_IN_ANSWER` 36 338, `DUPLICATE_OF` 2 959) |
| Токенов всего / $avgdl$ | 43 700 923 / 363.1 |
| Размер словаря | 1 249 669 термов |
| `data/index/` | 339 МБ (`graph.db` 253 МБ, `postings.bin` 62 МБ, `lexicon.bin` 39 МБ, `doc_lengths.bin` 1 МБ) |
| Диск суммарно (`data/raw/sample/` + `data/index/`) | ≈ 2.1 ГиБ |

Прогон через `make index-sample` в контейнере дал **побайтно те же** `lexicon.bin`, `postings.bin`, `doc_lengths.bin` и тот же `sample_manifest.json` (кроме времени сборки и версии 7-Zip), что и запуск на хосте.

Контрольный эталонный BM25 (из `tests/integration/test_indexer_e2e.py`) по этому индексу отвечает за ≈ 0.8 с на запрос вместе с загрузкой словаря и по запросам вроде `NullPointerException java`, `ECONNREFUSED connection refused`, `docker-compose volume permission denied` возвращает релевантные треды. Прежние оценки (≈ 1 ГиБ выборки, 12–15 минут) оказались завышены по времени и занижены по объёму выборки: расширение соседями добавило ≈ 96 тыс. вопросов.

### 4.6. Режим `full` (КТ3): параллельные стримящие шарды без выборок на диск

Весь корпус (24 133 975 вопросов, 36 100 225 ответов, ≈12 млн валидных тредов при `SAMPLE_MIN_SCORE=1`, п. 4.1) не помещается в ОЗУ ≤ 4 ГБ и не собирается одним SPIMI-проходом. Режим `full` — это `sample`-проход (п. 4.5), повторённый для `K` непересекающихся шардов, с одним глобальным графом и одним финальным слиянием, **без записи шардовых выборок на диск**:

1. **Параметры.** `K = SHARD_COUNT` (default 64, п. 4.7); шард `r` отбирает треды по `thread_hash(id) % K == r` (тот же хеш Кнута, что у `in_sample`, п. 4.5; функция `in_shard(id, K, r)` в T2), **без расширения соседями** (в отличие от `sample`). Параллелизм — `FULL_WORKERS` (default 4, максимум 6 по ОЗУ; `FULL_WORKERS=1` — последовательный fallback без `multiprocessing.Pool`).
2. **Каталог сборки и состояние.** Сборка идёт в `<INDEX_OUTPUT_PATH>/.building/` (существующий паттерн `build_index`, п. 1.2); состояние — `build_state.json` рядом с индексом (`<INDEX_OUTPUT_PATH>/build_state.json`): `{"shard_count": K, "sample_min_score": ..., "full_workers": ..., "shards_done": [...], "params_hash": ...}`. При старте параметры (K, min_score) сверяются с state: несовпадение → `ValueError`, а не тихая пересборка; repeat запуск с готовыми шардами и опубликованным индексом — ранний выход (индекс и байты не меняются). Готовые шарды пропускаются (возобновление после сбоя); падение воркера → ошибка всего прогона, state сохраняет готовые шарды (блоки готовых шардов остаются в `.building/` до финального слияния). State атомарно обновляет **только главный процесс** (`Pool.imap_unordered` по неготовым шардам; воркеры state не пишут — гонки).
3. **Воркер шарда `r`** (самодостаточная функция, `multiprocessing.Pool(processes=cfg.full_workers)`):
   a. один потоковый проход `Posts.xml` через `open_member(cfg, "Posts.xml")` (7z `7zz x -so` или сырой файл, п. 4.2) — свой источник на воркер;
   b. отбор `select_rows` с `in_corpus = lambda id: thread_hash(id) % K == r`; **шардовые выборки на диск НЕ пишутся** (в отличие от `sample`, где пишется `Posts.sample.xml`);
   c. отобранные строки разбираются `parse_row` в памяти: dict вопросов (с `accepted_answer_id`, `score >= SAMPLE_MIN_SCORE`) + dict ответов шарда; соединение через `build_threads` (порядок строк не важен — ответ может идти раньше вопроса, п. 4.1);
   d. узлы → шардовая `graph_shard_<r>.db` через `write_graph_db(..., edges=[])` (схема `graph_db.SCHEMA`, п. 2);
   e. `accumulate_blocks(docs, building, block_postings, prefix="s<r>_")` (T3) в общий `.building` — блоки всех шардов сливаются одним k-way слиянием в финале; длины шарда пишутся в отсортированный `doc_lengths_shard_<r>.bin` (записи `<II`, 8 байт, по возрастанию doc_id — тот же формат `_write_doc_lengths`, п. 1.1);
   f. память шарда освобождается; воркер возвращает номер шарда и счётчики (документы, токены, блоки). В ОЗУ воркера — только его шард (~1.3–1.7 ГБ при K=64); главный процесс держит только счётчики и state. Пик: 4 воркера ≈ 7 ГБ, 6 ≈ 10 ГБ (контейнерный `mem_limit: 4g` для full поднимается до 12g — T5).
4. **Глобальный граф (после всех шардов).** Множество валидных `doc_id` собирается из шардовых node-БД; один проход `PostLinks.xml` → `build_edges(links, valid_ids_all)` (оба конца валидны, как п. 4.5 шаг 3); глобальный `graph.db` создаётся по существующей схеме (`graph_db.SCHEMA`): соединение в autocommit (`isolation_level=None`), `ATTACH` **по одной** шардовой БД + `INSERT INTO thread_nodes SELECT ...` + сразу `DETACH` (лимит SQLite — 10 прикреплённых БД на соединение при K=64; DETACH внутри неявной транзакции валится `database is locked`), затем рёбра батчами (как `write_graph_db`); индексы `INDEXES` — после вставки; **шардовые node-БД удаляются**.
5. **Финальное слияние и публикация.** `finalize_index(runs, lengths, building, index_mode="full", timestamp, source)` (T3) по всем блокам всех шардов (`block_s<r>_%06d.run`, k-way слияние `heapq.merge` по терму; постинги одного терма из разных шардов склеиваются по возрастанию `doc_id`); `doc_lengths.bin` — k-way слияние отсортированных шардовых файлов длин (записи 8 байт, по doc_id); `metadata.json`: `index_mode="full"`, `N` = сумма по шардам, `avgdl` = total_tokens/N, `source` = параметры full; манифест `full_manifest.json` (K, min_score, число документов/рёбер, timestamp). Публикация — существующий `_publish` (п. 1.2): `lexicon.db` (п. 1.3) и `graph.db` до маркера, `metadata.json` последним; после успеха удаляются блоки и шардовые файлы длин. При падении на любом шаге прежний индекс не трогается (существующая гарантия п. 1.2).

**Бюджеты (план на замер 2026-12-17, T9 фиксирует факт):** пик сборки ~65 ГБ (блоки ~7 ГБ + шардовые node-БД ~25 ГБ + итог ~33 ГБ, с очисткой по ходу) + 7z-архив ~30 ГБ ≈ 95 ГБ на NVMe (117 ГБ свободно — влезает; без очистки шардовых node-БД — не влезает). Время: SSD + 7z + 4–6 воркеров ≈ 4–6 ч (отбор+токенизация+блоки ~1–1.5 ч, слияние ~2–3 ч, граф ~1 ч); HDD без параллелизма ≈ 25–30 ч. RAM сборки: 4 воркера ≈ 7 ГБ, 6 ≈ 10 ГБ (ноут 16 ГБ). Память **ядра** при обслуживании full-индекса: ~300–600 МБ (п. 1.4).

> [!NOTE]
> Блоки SPIMI и итоговый индекс полного корпуса — десятки ГБ; перед запуском `make index-full` проверьте свободное место (п. 4.7). Если корпус целиком не нужен, достаточно `sample` с большей долей (`SAMPLE_DENOM=10`, п. 4.5).

### 4.7. Переменные окружения индексатора

| Переменная | По умолчанию | Назначение |
| :--- | :--- | :--- |
| `SO_DUMP_DIR` | `./data/dump` | Каталог **на хосте** с архивом; монтируется в контейнер как `/dump:ro` (только для Docker Compose) |
| `SO_DUMP_FILE` | `stackoverflow.com.7z` | Имя файла архива в `SO_DUMP_DIR` (только для Docker Compose) |
| `CORPUS_PATH` | `benchmark/corpus/documents.jsonl` | Файл документов для режима `corpus` (4.9) |
| `SPIMI_BLOCK_POSTINGS` | `2000000` | Размер блока SPIMI в постингах (1.2) |
| `SEVENZIP_BIN` | `7zz` | Исполняемый файл 7-Zip для чтения архива |
| `SO_DUMP_ARCHIVE` | _(пусто)_ | Путь к `stackoverflow.com.7z` внутри контейнера (монтируется `:ro`) |
| `RAW_DATA_PATH` | `/app/data/raw` | Каталог с распакованными XML, если архив не задан; также каталог `sample/` |
| `INDEX_OUTPUT_PATH` | `/app/data/index` | Каталог артефактов индекса |
| `SAMPLE_DENOM` | `100` | Знаменатель доли выборки (1/DENOM тредов) |
| `SAMPLE_RESIDUE` | `0` | Остаток хеша, определяющий выборку |
| `SAMPLE_MIN_SCORE` | `1` | Минимальный `Score` вопроса |
| `GRAPH_MAX_NEIGHBORS` | `20` | Предел соседей на узел при расширении (только `sample`, п. 4.5) |
| `SHARD_COUNT` | `64` | Число шардов `K` в режиме `full` (п. 4.6); шард `r` = `thread_hash(id) % K == r`; параметр уже существует в `config.py`, в `full` используется по назначению (ранее не применялся) |
| `FULL_WORKERS` | `4` | Число параллельных стримящих воркеров шардов в `full` (T4, `config.py`); `=1` — последовательный fallback без `Pool`; validate ≥ 1; максимум 6 по ОЗУ сборки (п. 4.6) |
| `CORE_MAX_SCORED` | `2000000` | Предел аккумулятора BM25-скоров ядра (`CoreConfig.from_env`, T7, п. 1.4); переменная **ядра**, приведена здесь для полноты бюджета `full` |

### 4.8. Критерии приёмки и верификация

- **Память:** пик ОЗУ ≤ 4 ГБ на любом проходе `sample`/`corpus` (замер на хосте: 852 МБ; в контейнере лимит `mem_limit: 4g` для этих режимов). Режим `full` — отдельный бюджет (п. 4.6): 4 воркера ≈ 7 ГБ, 6 ≈ 10 ГБ; контейнерный лимит для full-сборки поднят до `mem_limit: 12g` (T5, docker-compose.indexer.yml), т.к. пики воркеров превышают 4 ГБ.
- **Диск:** распакованные XML не появляются на диске; в режиме `sample` занято ≤ 3 ГиБ суммарно (`data/raw/sample/` + `data/index/`).
- **Детерминизм:** два запуска с одинаковыми параметрами дают одинаковые SHA-256 `Posts.sample.xml` и `sample_manifest.json` (кроме timestamp).
- **Unit-тесты** (`tests/unit/test_sampler.py`, на малой синтетической фикстуре XML с BOM, CRLF и сущностями): стабильность `h(id)`; ответ попадает в выборку вместе с вопросом при любом порядке строк; фильтры `PostTypeId`, `AcceptedAnswerId`, `Score`; ограничение `GRAPH_MAX_NEIGHBORS`; рёбра только между документами корпуса; корректный разбор `Tags` вида `<c++><c#>`.
- **Интеграционный прогон** на реальном архиве: индексация в режиме `sample` (`make index-sample`) завершается за ≤ 20 минут; в манифесте число валидных тредов ≥ 50 тыс. (замер: 120 352) (достаточно для benchmark КТ2: 30 документов, 10 + 5 вопросов, ≥ 3 релевантных документа на вопрос).
- **`full` (КТ3, T2–T5):** на синтетическом мини-дампе (BOM/CRLF/отступ 2 пробела, 30–60 постов, K=4) `run_full` даёт индекс, побайтово равный однопоточной сборке `build_index` по `*.bin`; `lexicon.db` логически эквивалентен `read_lexicon(lexicon.bin)`; `FULL_WORKERS=1` и `=2` дают побайтово одинаковые `*.bin`; `build_state.json` возобновляет готовые шарды, несовпадение K/min_score → ошибка; после публикации шардовые node-БД и блоки удалены, файлов шардовых выборок на диске нет.
- **Ленивое ядро (КТ3, T6–T8):** при наличии `lexicon.db` `Index.load` работает в ленивом режиме (SQLite-словарь, mmap+бисект длин, потоковые постинги); BM25 совпадает с эталоном на мини-дампе (тот же `tests/integration/test_indexer_e2e.py`); бюджет RAM процесса ядра ~300–600 МБ (интерфейсная проверка, не psutil); без `lexicon.db` — прежний dict-режим (обратная совместимость, тесты ядра без правок). Принятое исключение: граф-фикстуры 27539308/15478423 (`test_graph_threads`, `test_graph_thread_details`, граф-фикстуры `test_frontend_e2e.py`) на full-индексе падают — известное состояние, тесты не правятся (владелец).

### 4.9. Режим `corpus`: индекс для benchmark в рантайме

Курс требует, чтобы benchmark можно было запустить вживую при сдаче КТ2. Для этого индекс малого учебного корпуса (занятие 3: 30 документов `D01`–`D30`, 10 обычных вопросов и 5 вопросов-ловушек, ≥ 3 релевантных документа на вопрос) должен собираться **за секунды, без архива дампа и без сети**.

- **Вход:** `CORPUS_PATH` — UTF-8 JSON Lines, одна строка = один документ:
  ```json
  {"doc_id": 1, "title": "Заголовок", "text": "Обычный текст документа без HTML", "tags": ["python"]}
  ```
  `doc_id` (целое > 0) и `text` обязательны, `title` и `tags` — нет. Метка `D01` соответствует `doc_id = 1` (`D{doc_id:02d}`); сопоставление меток эталона с `doc_id` — забота `benchmark/`.
- **Обработка:** текст не очищается от HTML (это обычный текст), индексируется `title + " " + text` тем же токенизатором и тем же SPIMI-построителем (1.2), формат артефактов — тот же (1.1), `graph.db` создаётся с пустой таблицей связей и узлами из документов. Если `text` содержит разделитель `\n\nAnswer: ` (формат корпуса benchmark: `Question: …\n\nAnswer: …`), часть до разделителя (без префикса `Question: `) становится `snippet`, а часть после — `best_answer_body` в виде HTML (абзацы `<p>…</p>`, спецсимволы экранированы), `has_accepted_answer = 1`; без разделителя `best_answer_body` пуст, `has_accepted_answer = 0`. Так RAG-слой gateway получает в контекст ответ документа, а не только начало вопроса (gateway берёт `title`, `snippet` и `best_answer_body`). На файлы индекса (`lexicon.bin`, `postings.bin`, `doc_lengths.bin`) правило не влияет: индексируется весь `text`.
- **Выход:** в `INDEX_OUTPUT_PATH` (для benchmark рекомендуется отдельный каталог, например `data/index-benchmark/`, чтобы не затирать индекс выборки); `metadata.json` содержит `"index_mode": "corpus"`.
- **Запуск:** `python -m indexer corpus` (внутри контейнера индексатора); цель `make benchmark` должна последовательно вызывать сборку индекса в режиме `corpus` и расчёт метрик, не требуя запущенных gateway/frontend.
- **Критерий приёмки:** сборка корпуса из 30 документов ≤ 5 секунд; повторный запуск даёт побайтно тот же индекс (кроме `build_timestamp`).
- **Корпус benchmark** (30 документов, 15 вопросов, эталоны) хранится в `benchmark/` и описан в `docs/Tech/05-verification.md`, раздел 3; он фиксируется до начала сравнения версий поиска (занятие 3). Документы выбраны из выборки Stack Overflow режима `sample`.

### 4.10. Запуск индексатора

```bash
python -m indexer sample     # выборка из дампа SO (КТ2)
python -m indexer corpus     # индекс малого корпуса из JSONL (benchmark)
python -m indexer full       # весь корпус по шардам (КТ3, п. 4.6; FULL_WORKERS, SHARD_COUNT)
```

Параметры берутся из переменных окружения (п. 4.7); `SEVENZIP_BIN` (по умолчанию `7zz`) задаёт путь к 7-Zip. Через Make: `make index-sample`, `make index-corpus`, `make index-full` (T5: цель по образцу `index-sample`, `$(INDEXER_RUN) indexer full`; `docker-compose.indexer.yml` для full: `SHARD_COUNT=${SHARD_COUNT:-64}`, `FULL_WORKERS=${FULL_WORKERS:-4}`, `mem_limit` поднят до 12g) — всё выполняется в контейнере индексатора по отдельному файлу `docker-compose.indexer.yml` (основной `docker-compose.yml` и автодеплой не затрагиваются). Образ индексатора пересобирается при каждом запуске (из кеша, секунды), поэтому изменения кода сразу попадают в контейнер. Архив монтируется только на чтение: `SO_DUMP_DIR=/путь/к/каталогу make index-sample`. Индекс режима `corpus` пишется в `data/index-benchmark/`, индекс выборки — в `data/index/`. Код возврата `0` — индекс опубликован, иначе — прежний индекс не затронут. Прогресс и итоговые числа выводятся в stdout.

---

## 5. Токенизация и подготовка текста (Indexer, Роль 1)

Токенизатор — общий для индексации и запросов: запрос обязан проходить **ту же** обработку, что и документы (методичка, замечание 1.1). Версия правил хранится в `metadata.json` (`tokenizer_version`, сейчас `"1"`); индекс с другой версией ядро обязано отвергнуть.

### 5.1. Очистка текста (HTML → строка)

1. Атрибуты XML-строки (`Title`, `Body`) раскрываются при разборе `<row .../>` (`&lt;` → `<`, `&amp;` → `&`, `&#xA;` → перевод строки); `Body` после этого — HTML, внутри которого сущности (`&lt;int&gt;`) остаются экранированными до шага `clean_html`.
2. Теги `<p>`, `<a>`, `<pre>`, `<code>`, `<li>` и прочие снимаются, **содержимое `<pre><code>` и `<code>` сохраняется** и токенизируется теми же правилами, что и проза; после снятия тегов раскрываются HTML-сущности (`&lt;int&gt;` → `<int>`).
3. Очистка HTML (`clean_html`) применяется **только к текстам документов** (`Title`, `Body`); запрос пользователя — обычный текст, HTML из него не удаляется (иначе `List<String>` был бы принят за тег). Порядок в `clean_html`: сначала снимаются теги, затем раскрываются сущности.
4. URL (`https?://...`) вырезаются целиком (текст ссылок остаётся) на этапе самой токенизации, поэтому правило действует и для документов, и для запросов.
5. Регистр: сравнение без учёта регистра (`casefold`), исходное написание идентификатора для сниппета берётся из `Body`, а не из индекса.

### 5.2. Правила выделения токенов (порядок применения)

1. **Базовый токен** — максимальная последовательность символов `[буква/цифра Unicode, _]`. Внутри токена допускаются соединители `.` и `-`, если по обе стороны от них буква или цифра (`os.path.join`, `docker-compose`, `3.11.2`, `foo.java`). Хвостовые `.` и `-` отбрасываются.
2. **Спецсимволы языков:** суффикс `++` или `#` сразу после буквенно-цифровой последовательности входит в токен, если за ним не идёт буква или цифра (`c++`, `g++`, `c#`, `f#`); ведущая точка перед буквой в начале слова входит в токен (`.net`). Остальная пунктуация (`( ) [ ] { } ; , : " ' = < > / \ ! ? * &` и т.д.) — разделитель.
3. **Неделимость:** токен из п. 1–2 всегда попадает в индекс **целиком** (в нижнем регистре): `nullpointerexception`, `c++`, `fmt.println`, `os.path.join`, `pip3`, `docker-compose`, `econnrefused`. Целиком-токен никогда не заменяется стеммом или частью.
4. **Подтокены (дополнительно, не вместо):** если токен состоит из нескольких частей, сразу после него эмитятся части. Граница части: переход `нижний→ВЕРХНИЙ` (`NullPointer`), конец акронима перед словом (`HTTPServer` → `http`, `server`), `_`, `.`, `-`. На цифрах токен **не** делится (`pip3`, `utf8`, `0x80070005` остаются одной частью). Токен без внутренних границ (`ECONNREFUSED`, `pip3`) подтокенов не имеет. У `.net` подтокен — `net`.
5. **Длина:** токены длиннее 64 символов отбрасываются (base64, хеши); односимвольные токены (в том числе подтокены и одиночные цифры) отбрасываются, кроме случаев из п. 2 (`c#`, `c++`).
6. **Числа** остаются токенами (`404`, `500`, `42`): коды ответов и номера строк стектрейса несут смысл, а вес малоинформативных снижает IDF.

### 5.3. Что **не** делается (обоснование выбора для методички)

- **Нет стемминга и лемматизации.** Корпус — английский текст с кодом и идентификаторами, слепой стемминг (Porter, Snowball) портит стектрейсы и имена (`AGENTS.md`, п. 2.3). Точное совпадение + подтокены покрывают вариативность; решение пересматривается по метрикам `benchmark/evaluate.py` (допускается только схема «стемм *вместе* с исходным токеном»).
- **Нет списка стоп-слов.** Шумовые слова получают низкий IDF; это согласуется с примерами курса (занятие 3: «как» и «происходит» не удаляли).
- **Нет разбиения по цифрам и регистру без явной границы** (см. п. 4) — это защищает `ECONNREFUSED`, `pip3`, `utf8` от дробления.

### 5.4. Длина документа и частоты

- $|d|$ — число **всех эмитированных токенов** документа (целые + подтокены); $avgdl$ считается по этому же определению. $TF(t, d)$ — число эмиссий терма $t$ в документе. Позиции токенов в индексе в КТ2 не хранятся.
- Равные баллы BM25 упорядочиваются по возрастанию `doc_id` (как в занятии 3).

### 5.5. Эталонные примеры (основа `tests/unit/test_tokenizer.py`)

| Вход | Выход (в порядке эмиссии) |
| :--- | :--- |
| `NullPointerException` | `nullpointerexception`, `null`, `pointer`, `exception` |
| `IndexOutOfBoundsException` | `indexoutofboundsexception`, `index`, `out`, `of`, `bounds`, `exception` |
| `ZeroDivisionError` | `zerodivisionerror`, `zero`, `division`, `error` |
| `ECONNREFUSED` | `econnrefused` |
| `HTTPServer` | `httpserver`, `http`, `server` |
| `C++ vs C#` | `c++`, `vs`, `c#` |
| `in .NET` | `in`, `.net`, `net` |
| `pip3 install docker-compose` | `pip3`, `install`, `docker-compose`, `docker`, `compose` |
| `g++ -o app main.cpp` | `g++`, `app`, `main.cpp`, `main`, `cpp` |
| `fmt.Println("hi")` | `fmt.println`, `fmt`, `println`, `hi` |
| `os.path.join(a, b)` | `os.path.join`, `os`, `path`, `join` |
| `at com.example.Foo.bar(Foo.java:42)` | `at`, `com.example.foo.bar`, `com`, `example`, `foo`, `bar`, `foo.java`, `foo`, `java`, `42` |
| `HTTP 404, see https://x.io/a` | `http`, `404`, `see` |
| `my_var = 1` | `my_var`, `my`, `var` |
| `a.b` | `a.b` (части `a` и `b` односимвольные и отбрасываются) |

### 5.6. Подключение токенизатора в ядро поиска

- Ядро токенизирует запрос **этим же модулем**: `services/search_engine_indexer/src/` публикует пакет токенизатора без внешних зависимостей (stdlib), который ядро подключает при сборке образа (независимо от способа подключения поведение фиксируют эталонные примеры 5.5 и `tokenizer_version`).
- Результат токенизации запроса возвращается в `SearchResponse.tokenized_query`.


