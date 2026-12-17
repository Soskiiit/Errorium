# Промпты: оркестратор + ручные (по одному на задачу)

Правила продублированы в каждом промпте намеренно — исполнитель может не открыть ссылки.
Файл задач `handoff/full-index-lazy-core/tasks.md` лежит в клоне репозитория; промпт велит прочитать нужный раздел.

---

## Оркестратор-инструкция (для /teamwork или аналога)

```text
Ты оркестратор сборки фичи «full-индекс + ленивое ядро» в репозитории Errorium.

Пакет: handoff/full-index-lazy-core/ (README.md, tasks.md, prompts.md).
Граф задач строго линейный по волнам: T1 → T2 → T3 → T4 → T5 → T6 → T7 → T8 → T9.
T6 можно начать после T3, но завершать волну C только после T5.

На каждую задачу:
1. Запусти воркера с промптом задачи из prompts.md (раздел «T<N>»). Один воркер = одна задача = один коммит в ветке feat/full-index-lazy-core.
2. Гейты воркера: make test-unit; make test-integration; make benchmark (если задача трогает формат/ранжирование). Метрики Recall@3/5/10 и MRR не хуже baseline.
3. Принятое исключение: граф-тесты с фикстурами 27539308/15478423 (test_graph_threads, test_graph_thread_details в tests/integration/test_gateway_api.py и граф-фикстуры test_frontend_e2e.py) на full-индексе падают — это ИЗВЕСТНОЕ состояние, править эти тесты ЗАПРЕЩЕНО. Не считай их падение провалом гейта, но требуй, чтобы воркер упомянул их в отчёте.
4. Ревью диффа: изменения строго в рамках задачи; никаких новых зависимостей; никаких правок protos/; формула BM25 и k1=1.5, b=0.75 не тронуты; сообщения коммитов простые, без conventional-префиксов.
5. Ретраи: максимум 2 повторных запуска воркера на задачу с тем же промптом + текст ошибки гейта. После 2 неудач — эскалация человеку, не пытайся чинить сам.
6. Воркеру запрещено: менять тесты других задач, расширять скоуп, добавлять зависимости, менять gRPC-контракты, коммитить в main.
7. После T9: сводный отчёт человеку — числа тестов, метрики бенчмарка, список коммитов, известные ограничения.

Непонятно — остановись и спроси человека. Не догадывайся.
```

---

## Общий блок правил (вставляется в каждый ручной промпт)

```text
ПРАВИЛА (обязательны):
- Репозиторий Errorium, ветка feat/full-index-lazy-core (от main). Один коммит на задачу, сообщение простое, без префиксов feat:/fix:.
- Прочитай раздел T<N> в handoff/full-index-lazy-core/tasks.md и общие правила в начале файла. Делай ТОЛЬКО эту задачу.
- Только stdlib Python для indexer/core. Никаких новых зависимостей. Запрещены поисковые библиотеки (rank-bm25, elasticsearch, whoosh и т.п.).
- BM25 строго по формуле кафедры, k1=1.5, b=0.75. Формулу не менять.
- protos/*.proto и gRPC-контракты не менять. Gateway ↔ Core только gRPC.
- Тесты других задач НЕ редактировать. Граф-тесты с фикстурами 27539308/15478423 (test_graph_threads, test_graph_thread_details, граф-фикстуры test_frontend_e2e.py) НЕ трогать — их падение на full-индексе принято владельцем.
- SDD: сначала тесты (если задача их требует), потом код. Команды через make/docker compose.
- Гейты перед коммитом: make test-unit; make test-integration (с исключением выше); make benchmark если задача трогает формат индекса/ранжирование — метрики не хуже baseline.
- Дифф строго в рамках задачи. Непонятно — остановись и спроси, не догадывайся.
- В отчёте: что сделано, результаты гейтов (числа), упомяни известные падения граф-фикстур если прогонял интеграцию.
```

---

## T1

```text
Ты исполнитель в репозитории Errorium. Задача T1: спецификации full-индекса и ленивого ядра (SDD — доки до кода).
[ОБЩИЙ БЛОК ПРАВИЛ]
Прочитай T1 в handoff/full-index-lazy-core/tasks.md. Обнови docs/Tech/03-data.md (формат lexicon.db, п. 4.6 full: стримящие параллельные шарды без выборок на диск, ленивое ядро, env CORE_MAX_SCORED/SHARD_COUNT/FULL_WORKERS, бюджеты: пик ~65 ГБ + архив ~30 ГБ, SSD+7z+воркеры ~4–6 ч / HDD ~25–30 ч), добавь ADR в docs/Service/decisions.md (следующий свободный номер, стиль существующих), критерии в docs/Service/verification.md. Код не трогай.
Гейт: документы согласованы с кодом и между собой, ADR пронумерован, противоречий с AGENTS.md нет.
Коммит: specs for full index and lazy core
```

## T2

```text
Ты исполнитель в репозитории Errorium. Задача T2: красные unit-тесты full-режима.
[ОБЩИЙ БЛОК ПРАВИЛ]
Прочитай T2 в handoff/full-index-lazy-core/tasks.md. Создай tests/unit/test_full_mode.py с синтетическими XML-фикстурами (создай сам, образец tests/unit/test_sampler.py: BOM, CRLF, отступ 2 пробела, сущности). Покрыть: шардовый отбор по thread_hash%K, возобновление по build_state.json (несовпадение параметров → ошибка), побайтную эквивалентность слияния блоков разных шардов однопотоковой сборке, стриминг без файлов выборок на диск и очистку шардовых node-БД/блоков после публикации.
Тесты ДОЛЖНЫ падать (функций ещё нет) — это ожидаемо. Существующие тесты не ломай. Имена будущих функций зафиксируй в тестах; сомневаешься — спроси.
Гейт: make test-unit — новые красные, все существующие зелёные. В отчёте перечисли падающие тесты и причины.
Коммит: red tests for full mode
```

## T3

```text
Ты исполнитель в репозитории Errorium. Задача T3: рефакторинг SPIMI на блоки + sidecar lexicon.db.
[ОБЩИЙ БЛОК ПРАВИЛ]
Прочитай T3 в handoff/full-index-lazy-core/tasks.md. В services/search_engine_indexer/src/indexer/spimi.py выдели accumulate_blocks(docs, building, block_postings, prefix="") -> (lengths, runs) и finalize_index(runs, lengths, building, index_mode, timestamp, source) -> meta; build_index/run_sample/run_corpus работают через них без изменения байтов результата. При слиянии пиши lexicon.db (SQLite: lexicon(term TEXT PRIMARY KEY, df, offset, length), journal_mode=OFF, synchronous=OFF, батчи 5000, commit в конце). Добавь "lexicon.db" в INDEX_FILES (публикация до metadata.json). Бинарные файлы остаются побайтно детерминированными, lexicon.db — нет.
Сначала тесты (расширь tests/unit/test_spimi.py): эквивалентность рефакторинга старому поведению; lexicon.db ≡ read_lexicon(lexicon.bin).
Гейт: make test-unit зелёный (test_spimi, test_index_format, test_pipeline включительно); make benchmark без ухудшения.
Коммит: spimi blocks refactor and lexicon.db sidecar
```

## T4

```text
Ты исполнитель в репозитории Errorium. Задача T4: подкоманда full, параллельные стримящие шарды.
[ОБЩИЙ БЛОК ПРАВИЛ]
Прочитай T4 в handoff/full-index-lazy-core/tasks.md. Добавь subparser full в __main__.py и FULL_WORKERS (default 4) в config.py; реализуй run_full(cfg, log, timestamp): K=cfg.shard_count; воркер шарда r — один потоковый проход Posts.xml через open_member (7z или сырой файл), select_rows с in_corpus=(thread_hash(id)%K==r), разбор отобранных строк parse_row В ПАМЯТИ (вопросы+ответы шарда, build_threads; выборка на диск НЕ пишется), узлы в graph_shard_<r>.db (write_graph_db, edges=[]), accumulate_blocks(prefix="s<r>_") в общий .building, длины в отсортированный doc_lengths_shard_<r>.bin, память освободить. Главный процесс: multiprocessing.Pool(cfg.full_workers), imap_unordered по неготовым шардам, атомарный build_state.json (shard_count, min_score, params_hash, shards_done) обновляет ТОЛЬКО главный процесс; несовпадение параметров при старте → ValueError. FULL_WORKERS=1 — последовательный fallback без Pool. Возобновление пропускает готовые шарды; падение воркера → ошибка прогона, state сохраняет готовые.
Доведи красные тесты T2 до зелёных; добавь тест эквивалентности FULL_WORKERS=1 и =2 (побайтно bin-файлы) на мини-фикстуре.
Гейт: make test-unit зелёный; make benchmark без ухудшения.
Коммит: full mode parallel streaming shards
```

## T5

```text
Ты исполнитель в репозитории Errorium. Задача T5: глобальный граф, финальное слияние, публикация full, Makefile.
[ОБЩИЙ БЛОК ПРАВИЛ]
Прочитай T5 в handoff/full-index-lazy-core/tasks.md. Сначала интеграционный тест (синтетический мини-дамп, K=4, ~40 постов): run_full → индекс опубликован → эталонный BM25 (образец в tests/integration/test_indexer_e2e.py) совпадает; рёбра только между валидными; повторный запуск не пересобирает. Затем реализация: глобальный graph.db (ATTACH шардовых node-БД + INSERT SELECT, рёбра из одного прохода PostLinks.xml через build_edges, индексы после вставки, шардовые БД удалить); finalize_index по всем блокам; doc_lengths.bin — k-way слияние шардовых файлов; metadata index_mode="full", N/avgdl из сумм; full_manifest.json; публикация _publish (metadata последним), блоки и шардовые файлы длины удалить после успеха; при падении прежний индекс не тронут. Makefile: цель index-full по образцу index-sample; docker-compose.indexer.yml: SHARD_COUNT=${SHARD_COUNT:-64}, FULL_WORKERS=${FULL_WORKERS:-4}, mem_limit для full 12g.
Гейт: make test-unit + make test-integration зелёные (граф-фикстуры — принятое исключение); make benchmark без ухудшения.
Коммит: full mode global graph merge and publish
```

## T6

```text
Ты исполнитель в репозитории Errorium. Задача T6: красные unit-тесты ленивого ядра.
[ОБЩИЙ БЛОК ПРАВИЛ]
Прочитай T6 в handoff/full-index-lazy-core/tasks.md. Создай tests/unit/test_lazy_core.py (фикстуры: синтетический индекс через build_index на 20–50 документах + lexicon.db). Покрыть: LazyLexicon (SQLite) ≡ read_lexicon по всем термам, vocabulary_size из metadata; LazyDocLengths (mmap+бисект по doc_lengths.bin) ≡ read_doc_lengths; iter_postings — генератор ≡ read_postings без материализации списка; ограниченный аккумулятор CORE_MAX_SCORED (top-k редких запросов не меняется, размер аккумулятора ≤ лимита); Index.load: с lexicon.db — ленивый режим, без — старый dict-режим.
Тесты ДОЛЖНЫ падать до T7. Существующие не ломай.
Гейт: make test-unit — новые красные, существующие зелёные.
Коммит: red tests for lazy core
```

## T7

```text
Ты исполнитель в репозитории Errorium. Задача T7: ленивое ядро — реализация.
[ОБЩИЙ БЛОК ПРАВИЛ]
Прочитай T7 в handoff/full-index-lazy-core/tasks.md. В services/search_engine_core/src/core/: LazyLexicon (SQLite mode=ro, lookup по терму), LazyDocLengths (mmap+bisect по записям <II, файл отсортирован), Index.load выбирает ленивый режим при наличии lexicon.db (vocabulary_size из metadata), iter_postings — потоковый varint-декод. Engine.search: аккумулятор dict с отсечением до top CORE_MAX_SCORED (heapq.nlargest) после каждого терма при превышении; финал heapq.nlargest(top_k) с ties score DESC/doc_id ASC; ThreadStore.tags(doc_ids) — лёгкий SELECT без тел для фильтрации всех кандидатов; тела (nodes) — только финальный top-k; total_hits — число прошедших фильтр (семантика не меняется). CoreConfig: CORE_MAX_SCORED default 2_000_000.
Существующие тесты ядра (test_core_engine, test_core_grpc, test_core_graph_grpc) должны остаться зелёными БЕЗ правок; если тест лезет в приватные поля dict-режима — адаптируй реализацию, не тест; невозможно — спроси.
Гейт: make test-unit зелёный (T6+существующие); make benchmark без ухудшения; make test-integration (с принятым исключением).
Коммит: lazy core: sqlite lexicon, mmap lengths, bounded scorer
```

## T8

```text
Ты исполнитель в репозитории Errorium. Задача T8: интеграция — ядро сервирует full-формат.
[ОБЩИЙ БЛОК ПРАВИЛ]
Прочитай T8 в handoff/full-index-lazy-core/tasks.md. Интеграционный тест: run_full (K=4, синтетический мини-дамп) → Engine.load в ленивом режиме → gRPC Search/GetThreadGraph/GetThreadDetails отвечают, BM25 совпадает с эталоном T5. Обратная совместимость: индекс без lexicon.db → dict-режим, эталон проходит. tests/integration/test_core_gateway_e2e.py зелёный без правок.
Гейт: make test-unit + make test-integration (с принятым исключением) + make benchmark.
Коммит: lazy core serves full index end to end
```

## T9

```text
Ты исполнитель в репозитории Errorium. Задача T9: верификация, история, инструкции.
[ОБЩИЙ БЛОК ПРАВИЛ]
Прочитай T9 в handoff/full-index-lazy-core/tasks.md. Прогони make test-unit, make test-integration, make benchmark; зафиксируй числа. Обнови CHANGE_HISTORY.md (формат существующих записей: дата, спеки, суть, результаты) и STATUS.md. В README (корень или services/search_engine_indexer/README.md): раздел Full-индексация — make index-full, рекомендуемый источник несолидный 7z на SSD (точная команда репака из tasks.md), env SO_DUMP_DIR/SO_DUMP_FILE/FULL_WORKERS, требования (~95 ГБ свободно с архивом, 16 ГБ RAM, ноут на зарядке), время SSD+7z+4–6 воркеров ~4–6 ч / HDD ~25–30 ч, доставка на прод scp + docker restart errorium_search_core. В отчёте: известные ограничения (pruning частотных терминов, латентность частотных запросов, граф-фикстуры — принятое исключение, WAND — будущая работа).
Гейт: все гейты зелёные (с исключением), документы обновлены.
Коммит: full index verification and docs
```
