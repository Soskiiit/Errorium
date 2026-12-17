# Задачи T1–T9: full-индекс + ленивое ядро

Каждая задача самодостаточна. Общие правила (действуют для ВСЕХ задач):

- Репозиторий: Errorium (корень — директория с `AGENTS.md`, `Makefile`, `services/`). Ветка `feat/full-index-lazy-core` (создать от `main`, если нет).
- Один коммит на задачу. Сообщение коммита простое, без префиксов вида `feat:`/`fix:`. Пример: `full mode: sharded indexer pipeline`.
- Только стандартная библиотека Python для indexer/core (`sqlite3`, `mmap`, `heapq`, `struct`, `json`, `os`…). Никаких новых зависимостей, никаких поисковых библиотек (`rank-bm25`, `elasticsearch`, `whoosh` и т.п. — запрещены, AGENTS.md п. 2.1).
- BM25 — строго формула кафедры: IDF = ln(1 + (N − DF + 0.5)/(DF + 0.5)); k1 = 1.5, b = 0.75. Менять формулу/параметры запрещено.
- Контракты `protos/search.proto`, `protos/graph.proto` и gRPC-сервисы не менять. Gateway ↔ Core только gRPC.
- Тесты других задач и фикстурные граф-тесты (`test_graph_threads`, `test_graph_thread_details` в `tests/integration/test_gateway_api.py`, граф-фикстуры в `test_frontend_e2e.py`) НЕ редактировать. Их падение на full-индексе — принятое владельцем исключение (фикстуры 27539308/15478423 без рёбер в дампе).
- Гейты после задачи: `make test-unit`; `make test-integration` (с исключением выше); `make benchmark` — если задача трогает ранжирование/токенизацию/формат индекса. Метрики Recall@3/5/10 и MRR не должны ухудшаться.
- Дифф строго в рамках задачи. Непонятно — остановись и спроси.
- Все команды — через `make`/`docker compose` (AGENTS.md п. 5). Локальный запуск тестов вне контейнера допустим только если контейнеры недоступны; тогда явно укажи это в отчёте.

Ключевые файлы (проверены, существуют):

- Индексатор: `services/search_engine_indexer/src/indexer/{__main__,config,pipeline,sampler,spimi,index_format,graph_db,sources,tokenizer}.py`
- Ядро: `services/search_engine_core/src/core/{engine,config,search_servicer,graph_servicer}.py`
- Формат индекса: `index_format.py` — `FORMAT_VERSION=1`, `read_lexicon` (грузит ВЕСЬ словарь в dict), `read_doc_lengths` (ВЕСЬ dict), `read_postings` (возвращает list), `encode_postings`/`decode_postings` (varint LEB128, Δdoc_id).
- SPIMI: `spimi.py` — `build_index(docs, out_dir, ...)`, внутри `_build` (блоки `block_%06d.run`, порог `SPIMI_BLOCK_POSTINGS=2_000_000` постингов), `_write_postings_and_lexicon(runs, building)` (k-way слияние `heapq.merge`), `_write_doc_lengths`, `_publish` (перенос файлов, `metadata.json` последним — маркер готовности).
- Ядро: `engine.py` — `Index.load` (читает metadata, проверяет format/tokenizer версии, грузит lexicon+doc_lengths целиком), `Index.get_postings`, `Engine.search` (BM25: dict `doc_scores` по ВСЕМ кандидатам, затем `thread_store.nodes(candidate_ids)` для ВСЕХ кандидатов — с телами ответов, фильтр tags/language, сортировка, top_k clamp [1,50]), `ThreadStore` (SQLite `graph.db` read-only: `nodes`, `details`, `neighbors`).
- Выборка: `sampler.py` — `thread_hash(id) = (id*2654435761) mod 2^32`, `in_sample(id, denom, residue)`, `select_rows`, `build_threads(rows, min_score)`, `build_edges(links, valid_ids)`, `parse_row`, `parse_link_row`, `iter_lines`.
- Конфиг индексатора: `config.py` — `SHARD_COUNT` (default 64) уже есть, но нигде не используется.
- Конфиг ядра: `services/search_engine_core/src/core/config.py` — `CoreConfig.from_env`, `INDEX_DIR`.
- Тесты: `tests/unit/test_spimi.py`, `test_index_format.py`, `test_sampler.py`, `test_pipeline.py`, `test_core_engine.py`, `test_graph_db.py`; `tests/integration/test_indexer_e2e.py`, `test_benchmark_e2e.py`.
- Спека: `docs/Tech/03-data.md` (п. 1 формат, п. 4 режимы, п. 4.6 full — черновик), `docs/Service/decisions.md` (ADR).
- Makefile: цели `index-sample`, `index-corpus`, `test-unit`, `test-integration`, `benchmark`. `docker-compose.indexer.yml`: env `SAMPLE_*`, `SPIMI_BLOCK_POSTINGS`, mount `${SO_DUMP_DIR:-./data/dump}:/dump:ro`, `mem_limit: 4g`.

Факты о дампе (замерено 2026-12-17, использовать как данность):

- `Posts.xml` ~99 ГБ: 24 133 975 вопросов, 36 100 225 ответов. Строки `<row .../>` с отступом 2 пробела, CRLF, BOM в начале файла. `AcceptedAnswerId` у вопроса стоит ПОСЛЕ `Body` (искать по всей строке); у ответа `ParentId` в первых ~400 байтах. Порядок записей НЕ по Id — ответ может идти раньше вопроса.
- Валидный тред = вопрос с `AcceptedAnswerId`, `Score >= SAMPLE_MIN_SCORE` (default 1), и строка принятого ответа присутствует. Доля валидных ≈ 50% вопросов → full ≈ 12 млн документов.
- `PostLinks.xml` ~0.76 ГБ, 6 503 595 связей; типы 1 (LINKED_IN_ANSWER) и 3 (DUPLICATE_OF).
- Ожидаемый full-вывод: `graph.db` ~25 ГБ, `postings.bin` ~6 ГБ, `lexicon.bin` ~1–1.2 ГБ (~25–30 млн термов), `doc_lengths.bin` ~0.1 ГБ; итого ~33 ГБ.
- Диск сборки: NVMe ~117 ГБ свободно. Full стримит шарды из источника (7z/сырой файл) без записи выборок на диск; пик ~65 ГБ + архив ~30 ГБ. Шардовые node-БД удаляются после сборки глобального графа, блоки — после слияния (см. T4/T5).

---

## T1. Спецификации (SDD: доки до кода)

**Что сделать:**

1. `docs/Tech/03-data.md`:
   - п. 1 (формат): добавить подраздел про sidecar `lexicon.db` — SQLite-таблица `lexicon(term TEXT PRIMARY KEY, df INTEGER NOT NULL, offset INTEGER NOT NULL, length INTEGER NOT NULL)`, пишется индексатором при слиянии, публикуется вместе с индексом до `metadata.json`. Бинарные файлы (`lexicon.bin`, `postings.bin`, `doc_lengths.bin`) и `FORMAT_VERSION=1` НЕ меняются. `lexicon.db` исключён из требования побайтного детерминизма (проверяется логическая эквивалентность словарю).
   - п. 4.6 (full): конкретизировать алгоритм: K = `SHARD_COUNT` (default 64); шард r = треды с `thread_hash(id) % K == r`, БЕЗ расширения соседями; на шард — один потоковый проход `Posts.xml` (из 7z через `7zz x -so` или сырого файла), отобранные строки разбираются в памяти (вопросы + ответы шарда), сборка тредов/токенизация/SPIMI-блоки в общий каталог сборки; **шардовые выборки на диск НЕ пишутся**; шарды обрабатываются параллельно через `multiprocessing.Pool` (`FULL_WORKERS`, default 4, каждый воркер — свой поток-источник и свой шард, в ОЗУ воркера только его шард ~1.3–1.7 ГБ); состояние `build_state.json` (список готовых шардов + параметры) для возобновления; глобальный граф собирается один раз из `PostLinks.xml` после всех шардов (узлы — из шардовых node-БД, рёбра — оба конца валидны); финальное k-way слияние блоков всех шардов; публикация атомарно, `metadata.json` последним, `index_mode="full"`.
   - новый подраздел «Ленивое ядро»: `Index.load` при наличии `lexicon.db` использует SQLite-словарь (поиск по терму, `vocabulary_size` из metadata); `doc_lengths.bin` читается через mmap + бинарный поиск по отсортированным записям (файл уже отсортирован по doc_id, записи по 8 байт); постинги декодируются потоково (генератор); аккумулятор скоров ограничен `CORE_MAX_SCORED` (default 2 000 000, при превышении — отсечение до top по частичному скору, осознанный компромисс памяти для патологически частотных терминов); обогащение из `graph.db`: теги — лёгким запросом для всех кандидатов, тела ответов — только для финального top-k. Бюджет RAM процесса ~300–600 МБ.
   - п. 4.7: добавить `CORE_MAX_SCORED` (ядро), `FULL_WORKERS` (индексатор, default 4), уточнить `SHARD_COUNT`.
   - бюджеты диска/времени: пик сборки ~65 ГБ (блоки ~7 ГБ + шардовые node-БД ~25 ГБ + итог ~33 ГБ, с очисткой по ходу) + 7z-архив ~30 ГБ; SSD+7z+4–6 воркеров ~4–6 ч, HDD без параллелизма ~25–30 ч.
2. `docs/Service/decisions.md`: новый ADR (следующий свободный номер, стиль существующих): «Ленивое ядро и full-индексация» — контекст (1 ГБ RAM дев-машины, цель ~33–50 ГБ индекс), решение (sidecar SQLite-словарь, mmap doc_lengths, streaming+bounded scorer, шарды с очисткой), последствия (компромисс pruning, латентность частотных терминов, WAND — будущая работа), альтернативы (mmap-бинпоиск по лексикону, WAND сразу — отклонены по сложности для текущей итерации).
3. `docs/Service/verification.md`: добавить критерии проверки full-режима и ленивого ядра (эквивалентность BM25 эталону на синтетическом мини-дампе, RAM-бюджет, возобновление после сбоя).

**Критерии готовности:** документы согласованы между собой и с кодом (номера пунктов, имена файлов/переменных существуют или будут созданы в T3–T8); ADR пронумерован; нет противоречий с AGENTS.md.

**Гейт:** ревью диффа по чек-листу выше. Коммит: `specs for full index and lazy core`.

---

## T2. Красные тесты full-режима (unit)

**Что сделать:** создать `tests/unit/test_full_mode.py` (синтетические фикстуры XML исполнитель создаёт сам, по образцу `tests/unit/test_sampler.py` — BOM, CRLF, отступы, сущности; 30–60 постов достаточно):

1. Шардовый отбор: `in_shard(id, K, r)` ≡ `thread_hash(id) % K == r`; каждый валидный тред попадает ровно в один шард; объединение шардов = вся выборка без дублей.
2. Возобновление: `build_state.json` с готовыми шардами → повторный запуск пропускает их; несовпадение параметров (K, min_score) → ошибка, а не тихая пересборка.
3. Слияние блоков разных шардов: постинги одного терма из разных шардов склеиваются по возрастанию doc_id; итоговый индекс побайтно равен индексу, построенному из тех же документов одним потоком (на мини-фикстуре).
4. Стриминг без выборок на диск: full-проход не создаёт файлов шардовых выборок; после финальной публикации шардовые node-БД и блоки удалены.

Тесты должны ПАДАТЬ (функций ещё нет) — это ожидаемо; в отчёте зафиксировать, какие именно падают и почему. Импортить будущие функции по именам из T3/T4 (`indexer.full` или расширения `pipeline`/`spimi` — имена зафиксировать в тесте и согласовать с T3/T4; если сомневаешься в имени — спроси).

**Гейт:** `make test-unit` — новые тесты красные, ВСЕ существующие зелёные. Коммит: `red tests for full mode`.

---

## T3. SPIMI: рефакторинг на блоки + sidecar lexicon.db

**Что сделать в `services/search_engine_indexer/src/indexer/spimi.py` (и `index_format.py` при необходимости):**

1. Выделить из `_build` две функции с точно такими сигнатурами:
   - `accumulate_blocks(docs, building, block_postings, prefix="") -> (lengths: Dict[int,int], runs: List[str])` — накапливает блоки, сбрасывает на диск (`block_<prefix>%06d.run`), возвращает длины документов и пути блоков. Ничего не публикует.
   - `finalize_index(runs, lengths, building, index_mode, timestamp, source) -> dict` — существующее слияние `_write_postings_and_lexicon` + `_write_doc_lengths` + возврат metadata. `build_index` и `run_sample`/`run_corpus` продолжают работать через эти функции без изменения поведения и байтов результата.
2. В `_write_postings_and_lexicon` (или в `finalize_index`) параллельно с `lexicon.bin` писать `lexicon.db`: SQLite, `PRAGMA journal_mode=OFF; synchronous=OFF`, таблица `lexicon(term TEXT PRIMARY KEY, df INTEGER, offset INTEGER, length INTEGER)`, вставка батчами по 5000 в том же цикле слияния, commit в конце. Файл создаётся в `building`.
3. `INDEX_FILES` дополнить `"lexicon.db"` (публикуется до `metadata.json` существующим `_publish`).
4. Детерминизм: `lexicon.bin`/`postings.bin`/`doc_lengths.bin` остаются побайтно детерминированными; `lexicon.db` — нет (зафиксировано в T1).

**Тесты (до кода, в рамках задачи):** расширить `tests/unit/test_spimi.py`: эквивалентность `accumulate_blocks`+`finalize_index` старому `build_index` на фикстуре; `lexicon.db` содержит ровно те же (term, df, offset, length), что `read_lexicon(lexicon.bin)`.

**Гейт:** `make test-unit` зелёный (включая существующие `test_spimi`, `test_index_format`, `test_pipeline`); `make benchmark` без ухудшения; sample/corpus индексы собираются как раньше. Коммит: `spimi blocks refactor and lexicon.db sidecar`.

---

## T4. Индексатор: подкоманда full, параллельные стримящие шарды

**Что сделать:**

1. `__main__.py`: добавить subparser `full`. `config.py`: добавить `FULL_WORKERS` (env `FULL_WORKERS`, default 4, validate ≥1).
2. Новый модуль `services/search_engine_indexer/src/indexer/full.py` (или функции в `pipeline.py` — выбрать одно, зафиксировать в T2-тестах):
   - `run_full(cfg, log, timestamp)`: K = `cfg.shard_count`; каталог сборки `<INDEX_OUTPUT_PATH>/.building` (существующий паттерн `build_index`); `build_state.json` в нём: `{"shard_count": K, "sample_min_score": ..., "full_workers": ..., "shards_done": [...], "params_hash": ...}`; при старте сверить параметры (K, min_score), несовпадение → `ValueError`.
   - Обработка шарда r (функция-воркер, самодостаточная, вызывается через `multiprocessing.Pool(processes=cfg.full_workers)`):
     a. один потоковый проход `Posts.xml` через `open_member(cfg, "Posts.xml")` (7z или сырой файл — существующий `sources.py`); отбор `select_rows` с `in_corpus = lambda id: thread_hash(id) % K == r`; **на диск выборка НЕ пишется**;
     b. отобранные строки разбираются `parse_row` в памяти: dict вопросов (с `accepted_answer_id`, `score >= min_score`) + dict ответов шарда; соединение через `build_threads` (порядок строк не важен — ответы могут идти раньше вопросов);
     c. узлы → шардовая `graph_shard_<r>.db` через `write_graph_db(..., edges=[])`;
     d. `accumulate_blocks` с prefix `s<r>_` в общий building; длины шарда записать в отсортированный `doc_lengths_shard_<r>.bin`;
     e. освободить память шарда; вернуть номер шарда и счётчики (документы, токены, блоки).
   - Главный процесс: `Pool.imap_unordered` по неготовым шардам; по завершении каждого — атомарно обновить `build_state.json` (`shards_done`). Воркеры НЕ пишут state сами (гонки).
   - Память: в ОЗУ воркера только его шард (~1.3–1.7 ГБ при K=64); главный процесс — счётчики и state. При `FULL_WORKERS=4` пик ~7 ГБ, при 6 ~10 ГБ.
3. Возобновление: повторный запуск продолжает с неготовых шардов; блоки готовых шардов уже в building. Падение воркера → ошибка всего прогона, state сохраняет готовые шарды.
4. Последовательный fallback: `FULL_WORKERS=1` — тот же код без Pool (для отладки и слабых машин).

**Тесты:** зелёные T2-тесты по отбору/возобновлению/стримингу (дописать недостающие в рамках задачи); эквивалентность результата при `FULL_WORKERS=1` и `=2` на мини-фикстуре (побайтно для bin-файлов).

**Гейт:** `make test-unit` зелёный; `make benchmark` без ухудшения. Коммит: `full mode parallel streaming shards`.

---

## T5. Full: глобальный граф, финальное слияние, публикация, Makefile

**Что сделать:**

1. После всех шардов: собрать множество валидных doc_id из шардовых node-БД (или id-файлов, если T4 их писал); один проход `PostLinks.xml` → `build_edges(links, valid_ids_all)`; глобальный `graph.db`: создать по существующей схеме (`graph_db.SCHEMA`), `ATTACH` шардовые БД по очереди и `INSERT INTO thread_nodes SELECT ...`, затем вставить рёбра (батчи, как в `write_graph_db`); индексы `INDEXES` создать после вставки; **удалить шардовые node-БД**.
2. Финальное слияние: `finalize_index` по всем блокам всех шардов; `doc_lengths.bin` — k-way слияние отсортированных шардовых файлов длины (записи 8 байт, по doc_id); metadata: `index_mode="full"`, N = сумма, avgdl = total_tokens/N, `source` = параметры full; манифест `full_manifest.json` (K, min_score, число документов/рёбер, timestamp).
3. Публикация существующим `_publish` (metadata последним); после успеха удалить блоки и шардовые файлы длины. При падении на любом шаге прежний индекс не трогается (существующая гарантия).
4. `Makefile`: цель `index-full` по образцу `index-sample` (`mkdir -p data/raw data/index data/dump`; `$(INDEXER_RUN) indexer full`). `docker-compose.indexer.yml`: добавить `- SHARD_COUNT=${SHARD_COUNT:-64}` и `- FULL_WORKERS=${FULL_WORKERS:-4}` в environment; для full поднять `mem_limit` до 12g (отдельный override или параметр — выбрать простое, зафиксировать в README).
5. Интеграционный тест (написать ДО кода шагов 1–3, в рамках задачи): `tests/integration/test_indexer_e2e.py` (или новый `test_full_e2e.py`) — синтетический мини-дамп (XML-файлы во временном каталоге, K=4, ~40 постов), `run_full` → индекс опубликован → эталонный BM25 (образец уже есть в `test_indexer_e2e.py`) совпадает с поиском по индексу; граф: рёбра только между валидными, узлы все; повторный запуск с готовым state не пересобирает.

**Гейт:** `make test-unit` + `make test-integration` зелёные (с принятым исключением по граф-фикстурам); `make benchmark` без ухудшения. Коммит: `full mode global graph merge and publish`.

---

## T6. Красные тесты ленивого ядра (unit)

**Что сделать:** создать `tests/unit/test_lazy_core.py` (фикстуры — синтетический индекс через существующий `build_index` на 20–50 документах, плюс `lexicon.db` из T3):

1. `LazyLexicon` (SQLite): `get(term)`/`[term]` возвращает тот же `LexiconEntry(df, offset, length)`, что `read_lexicon`; отсутствующий терм → `None`/`KeyError` по выбранному протоколу (зафиксировать); `len`/`vocabulary_size` берётся из metadata, не сканирует таблицу.
2. `LazyDocLengths` (mmap + бисект по `doc_lengths.bin`): значения совпадают с `read_doc_lengths` для всех id фикстуры; отсутствующий id → поведение как у dict.get; файл не грузится целиком в RAM (проверять через интерфейс, не через psutil).
3. `iter_postings(path, entry)` — генератор, выдаёт те же пары, что `read_postings`, но не материализует список (тест: типы/порядок/эквивалентность).
4. Ограниченный аккумулятор: при `CORE_MAX_SCORED` меньше числа кандидатов результат top-k для ЗАПРОСОВ С РЕДКИМИ термами не меняется; при превышении лимита размер аккумулятора ≤ лимита (проверять через параметр/хук, не через частный случай).
5. `Index.load`: при наличии `lexicon.db` — ленивый режим; без него — старый dict-режим (обратная совместимость, существующие тесты ядра не ломаются).

Тесты красные до T7. **Гейт:** существующие unit-тесты зелёные, новые красные. Коммит: `red tests for lazy core`.

---

## T7. Ленивое ядро: реализация

**Что сделать в `services/search_engine_core/src/core/`:**

1. `engine.py` / новый `lazy.py`:
   - `LazyLexicon`: SQLite read-only (`file:...?mode=ro`), запрос по терму; кэш горячих термов опционально (LRU ≤ 10000, не обязательно).
   - `LazyDocLengths`: `mmap` файла + `bisect` по записям `<II` (файл отсортирован по doc_id — проверено, `_write_doc_lengths` пишет sorted).
   - `Index.load`: если `lexicon.db` существует → ленивые структуры; иначе текущий путь. `vocabulary_size` в ленивом режиме — из `metadata["vocabulary_size"]`.
   - `iter_postings`: потоковый varint-декод (переиспользовать `decode_varint`, неmaterialизующая версия `decode_postings`); `Index.get_postings` оставить для совместимости, поиск использует генератор.
2. `Engine.search`:
   - аккумулятор `doc_scores` — dict; после каждого терма, если `len > cfg.max_scored` → `dict(heapq.nlargest(cfg.max_scored, items, key=score))`;
   - финальный отбор — `heapq.nlargest(top_k, ...)` вместо полной сортировки (порядок ties: score DESC, doc_id ASC — сохранить существующий);
   - обогащение: новый лёгкий метод `ThreadStore.tags(doc_ids)` (SELECT doc_id, tags — без тел) для фильтрации всех кандидатов; `thread_store.nodes(...)` с телами — ТОЛЬКО для финального top-k;
   - `total_hits` — по-прежнему число прошедших фильтр кандидатов (семантика не меняется).
3. `config.py`: `CORE_MAX_SCORED` (default 2_000_000) в `CoreConfig.from_env`.
4. Существующие тесты ядра (`test_core_engine.py`, `test_core_grpc.py`, `test_core_graph_grpc.py`) должны остаться зелёными без правок (если тест лезет в приватные поля dict-режима — адаптировать реализацию, не тест; если невозможно — спроси).

**Гейт:** `make test-unit` зелёный (T6 + существующие); `make benchmark` без ухудшения; `make test-integration` (с принятым исключением). Коммит: `lazy core: sqlite lexicon, mmap lengths, bounded scorer`.

---

## T8. Интеграция: ядро сервирует full-формат

**Что сделать:**

1. Интеграционный тест: полный цикл на синтетическом мини-дампе — `run_full` (K=4) → `Engine.load` в ленивом режиме → gRPC `Search`/`GetThreadGraph`/`GetThreadDetails` отвечают, BM25-скоры совпадают с эталоном из T5; `lexicon.db` используется (проверка: режим ленивый по факту наличия sidecar).
2. Проверка обратной совместимости: старый sample-индекс БЕЗ `lexicon.db` (собрать `run_sample` на мини-фикстуре или удалить sidecar из копии) → ядро работает в dict-режиме, тесты T5-эталона проходят.
3. Gateway-контракт не меняется: `tests/integration/test_core_gateway_e2e.py` зелёный без правок.

**Гейт:** `make test-unit` + `make test-integration` (с принятым исключением) + `make benchmark`. Коммит: `lazy core serves full index end to end`.

---

## T9. Верификация, история, инструкции

**Что сделать:**

1. Прогнать полные гейты: `make test-unit`, `make test-integration`, `make benchmark`; зафиксировать числа (тесты passed/skipped/known-fail, Recall@3/5/10, MRR).
2. `CHANGE_HISTORY.md`: запись по существующему формату (дата, затронутые спеки, суть, результаты тестов/бенчмарка). `STATUS.md`: обновить состояние и следующий шаг.
3. `README.md` (корень) или `services/search_engine_indexer/README.md`: раздел «Full-индексация»: команда `make index-full`, рекомендуемый источник — несолидный 7z на SSD (точная команда репака: `7z a -t7z -mx=9 -m0=LZMA2 -mmt=16 -ms=off so-src.7z Posts.xml PostLinks.xml Tags.xml`), env `SO_DUMP_DIR`/`SO_DUMP_FILE`/`FULL_WORKERS`, требования (~95 ГБ свободно с архивом, 16 ГБ RAM, ноут на зарядке — от простоя не засыпает), ожидаемое время (SSD+7z+4–6 воркеров ~4–6 ч; HDD без параллелизма ~25–30 ч), доставка на прод (`scp -r data/index root@VM-624543:~/Errorium/data/` + `docker restart errorium_search_core` — core читает индекс только при старте).
4. В отчёте явно: известные ограничения (pruning частотных терминов, латентность частотных запросов, граф-фикстуры — принятое исключение, WAND — будущая работа).

**Гейт:** все гейты зелёные (с исключением), документы обновлены. Коммит: `full index verification and docs`.
