# Search Engine Indexer

> **Роль 1: Data & Indexing Engineer**  
> Офлайн-пайплайн потокового парсинга дампа Stack Overflow, токенизации и построения поисковых индексов.

---

## 1. Назначение и зона ответственности

Сервис отвечает за автономную офлайн-обработку исходных дампов Stack Overflow (~100 ГБ) и формирование артефактов, необходимых для работы поискового ядра `search_engine_core`.

### Основные задачи:
1. **Потоковый парсинг архива XML:**
   - Чтение `Posts.xml`, `Tags.xml`, `PostLinks.xml` потоком (из архива через `7zz x -so` либо из каталога `data/raw/`) без загрузки всего файла в RAM (лимит памяти $\le 4$ ГБ, построчный разбор записей `<row .../>`).
   - Выделение вопросов (`PostTypeId=1`) и ответов (`PostTypeId=2`), привязка принятого ответа по `AcceptedAnswerId` (треды без принятого ответа в корпус не входят).
2. **Специализированная токенизация кода и ошибок:**
   - Сохранение неделимыми идентификаторов исключений (`NullPointerException`, `IndexOutOfBoundsException`).
   - Сохранение языковых конструкций и библиотек (`C++`, `C#`, `.NET`, `fmt.Println`, `os.path.join`).
   - Сохранение имен утилит и пакетов (`pip3`, `g++`, `docker-compose`).
3. **Построение инвертированного индекса (SPIMI):**
   - Single-Pass In-Memory Indexing: накопление блоков в оперативной памяти, сброс на диск и последующее многопутевое слияние (Multi-way merge).
   - Подсчет общего числа документов $N$, частот терминов $TF(t, d)$, документных частот $DF(t)$ и средней длины $avgdl$.
4. **Сжатие и запись артефактов в `data/index/`:**
   - Бинарные структуры постингов и словаря с дельта-кодированием (VByte/Varint).
   - База данных графа связей и метаданных тредов `graph.db` (SQLite).

---

## 1.1. Стек

Python 3 + стандартная библиотека (ADR-008 в `docs/Service/decisions.md`). Правила токенизации и эталонные примеры — `docs/Tech/03-data.md`, раздел 5; код — `src/indexer/`, тесты — `tests/unit/` (`test_tokenizer`, `test_sampler`, `test_index_format`, `test_spimi`, `test_graph_db`, `test_pipeline`, `test_indexer_docker`, `test_benchmark_corpus`) и `tests/integration/`.

---

## 2. Входные и выходные данные

### Входные данные:
Основной источник — архив `stackoverflow.com.7z` (64 ГиБ, несолидный), который читается **потоком** (`7zz x -so`), без распаковки на диск. Альтернатива — уже распакованные файлы в `data/raw/`.
- `Posts.xml` — все посты (105.6 ГБ; вопросы и ответы перемешаны, порядок не по `Id`).
- `Tags.xml` — словарь тегов.
- `PostLinks.xml` — связи между постами (дубликаты `LinkTypeId=3`, связанные темы `LinkTypeId=1`).

Корпус формируется **хеш-выборкой тредов** (`python -m indexer sample`, КТ2) либо по шардам (подкоманда `full`, КТ3). Префиксный срез «первые N ГБ» не используется: в нём почти нет принятых ответов. Полная спецификация — `docs/Tech/03-data.md`, раздел 4; обоснование — ADR-007 в `docs/Service/decisions.md`.

### Выходные артефакты (`data/index/`):
- `lexicon.bin` — бинарный словарь уникальных терминов с оффсетами и $DF(t)$.
- `postings.bin` — сжатые списки постингов $\langle doc\_id, tf \rangle$.
- `doc_lengths.bin` — длины документов в токенах.
- `metadata.json` — параметры индекса ($N$, $avgdl$, timestamp).
- `graph.db` — SQLite база данных связей графа (`thread_links`) и метаданных узлов (`thread_nodes`).

---

## 3. Конфигурация и переменные окружения

```bash
RAW_DATA_PATH=/app/data/raw          # Путь к сырым XML-дампам (и к sample/)
INDEX_OUTPUT_PATH=/app/data/index    # Путь для сохранения готовых индексов
SO_DUMP_ARCHIVE=/dump/stackoverflow.com.7z   # Архив дампа (монтируется :ro), читается потоком
CORPUS_PATH=benchmark/corpus/documents.jsonl   # только для `corpus`
SPIMI_BLOCK_POSTINGS=2000000         # размер блока SPIMI в постингах
SAMPLE_DENOM=100                     # доля выборки 1/DENOM тредов
SAMPLE_RESIDUE=0
SAMPLE_MIN_SCORE=1
GRAPH_MAX_NEIGHBORS=20
SHARD_COUNT=64                       # зарезервировано для КТ3 (режим full)
```

Описание переменных и критериев приёмки — `docs/Tech/03-data.md`, п. 4.7–4.8.

---

## 3.1. Запуск

На хосте нужны только Docker, Docker Compose и Make. Индексатор — офлайн-задача, у него отдельный compose-файл `docker-compose.indexer.yml` (основной `docker-compose.yml` не затрагивается).

```bash
# Выборка из дампа Stack Overflow (КТ2). Архив монтируется в контейнер только на чтение.
SO_DUMP_DIR=/путь/к/каталогу/с/архивом make index-sample

# Индекс малого корпуса benchmark из benchmark/corpus/documents.jsonl (секунды)
make index-corpus
```

Результат `index-sample`: `data/index/` (`lexicon.bin`, `lexicon.db`, `postings.bin`, `doc_lengths.bin`, `metadata.json`, `graph.db`, `sample_manifest.json`) и промежуточная выборка `data/raw/sample/` (`Posts.sample.xml`, `Tags.xml`). Результат `index-corpus`: `data/index-benchmark/`. Параметры выборки (`SAMPLE_DENOM` и др.) задаются в `.env` (см. `.env.example`). Тесты индексатора: `make test-unit`, `tests/integration/test_indexer_e2e.py`.

---

## 3.2. Full-индексация (КТ3, весь корпус по шардам)

Весь корпус (~12 млн валидных тредов, 24 млн вопросов) не помещается в ОЗУ ≤ 4 ГБ. Режим `full`
(спецификация: `docs/Tech/03-data.md` п. 4.6; ADR-015) повторяет проход `sample` для `K` непересекающихся
hash-шардов (`thread_hash(id) % K == r`, без расширения соседями) с одним глобальным графом и одним
финальным слиянием. Шарды стримятся параллельно и **не пишут выборки на диск**; сборка возобновляема
(`build_state.json` рядом с индексом, `<INDEX_OUTPUT_PATH>/build_state.json`).

```bash
# Рекомендуемый источник — несолидный 7z на SSD (репак один раз, ~0.5–1.5 ч на 16 потоках):
#   cd /путь/к/sodump && 7z a -t7z -mx=9 -m0=LZMA2 -mmt=16 -ms=off so-src.7z Posts.xml PostLinks.xml Tags.xml
#   (-ms=off обязателен: каждый член извлекается независимо). В контейнере 7zz уже есть;
#   для хост-запуска SEVENZIP_BIN=7z. На хосте: SO_DUMP_DIR=/путь/к/ssd SO_DUMP_FILE=so-src.7z
SO_DUMP_DIR=/путь/к/ssd SO_DUMP_FILE=so-src.7z FULL_WORKERS=4 make index-full
```

- **Команда:** `python -m indexer full` (в контейнере — `make index-full`).
- **Окружение:** `SHARD_COUNT=${SHARD_COUNT:-64}` (K), `FULL_WORKERS=${FULL_WORKERS:-4}` (4 воркера ≈ 7 ГБ RAM,
  6 ≈ 10 ГБ; `FULL_WORKERS=1` — последовательный fallback без Pool), `SPIMI_BLOCK_POSTINGS` (порог блока, 2M),
  `SAMPLE_MIN_SCORE` (фильтр валидности тредов), `SO_DUMP_DIR`/`SO_DUMP_FILE` (или сырые XML в `RAW_DATA_PATH`).
- **Диск:** пик сборки ~65 ГБ (блоки ~7 ГБ + шардовые node-БД ~25 ГБ + итог ~33 ГБ, с очисткой по ходу) +
  7z-архив ~30 ГБ ≈ 95 ГБ; на NVMe 117 ГБ свободно — влезает (без очистки шардовых node-БД — не влезает).
- **Время:** SSD + 7z + 4–6 воркеров ≈ 4–6 ч (отбор+токенизация+блоки ~1–1.5 ч, слияние ~2–3 ч, граф ~1 ч);
  HDD без параллелизма ≈ 25–30 ч.
- **RAM:** контейнерный `mem_limit: 12g` для full (sample/corpus укладываются в 4 ГБ — п. 4.8).
- **Доставка на прод:** `scp -r data/index root@VM-624543:~/Errorium/data/` + `docker restart errorium_search_core`
  (core читает индекс только при старте; sidecar `lexicon.db` включает ленивое ядро — волна C, T6–T8).
- **Верификация:** `make test-unit` (319), `make test-integration` (граф-фикстуры 27539308/15478423 —
  принятое исключение, не чинится), `make benchmark` (Recall@k/MRR не хуже baseline, корпус `data/index-benchmark`).

---

---

## 4. Академические ограничения (ИУ5)

- **СТРОГО ЗАПРЕЩЕНО:** использовать готовые движки и библиотеки (`Elasticsearch`, `Lucene`, `rank-bm25`, `Whoosh`).
- Алгоритм инвертированного индекса и постингов пишется **полностью вручную**.
