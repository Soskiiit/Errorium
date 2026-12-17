# Errorium

> **Распределённая поисковая и RAG-система по базе знаний Stack Overflow с поддержкой протокола MCP**  
> Проект разрабатывается в рамках курса **НИРС (ОАД)** на кафедре **ИУ5 «Системы обработки информации и управления» МГТУ им. Н. Э. Баумана**.

**Сайт проекта / Демо:** [errorium.ru](https://errorium.ru)

---

## О проекте

**Errorium** — это специализированная интеллектуальная поисковая система, предназначенная для поиска программных ошибок, анализа стектрейсов и синтеза готовых решений на основе базы вопросов и ответов Stack Overflow.

Система решает проблему долгого поиска решений типовых и нетиповых ошибок разработки за счёт объединения ключевых подходов:
1. **Точный лексический поиск:** Самописный инвертированный индекс и ранжирование по алгоритму **BM25**, оптимизированный под синтаксис кода, имена исключений и стектрейсы.
2. **RAG-пайплайн (Retrieval-Augmented Generation):** Обогащение релевантного контекста через LLM для получения готового структурированного решения проблемы.
3. **Интеграция с AI-ассистентами (MCP):** Встроенный сервер протокола **Model Context Protocol (MCP)**, позволяющий современным кодинговым агентам (Cursor, Claude Code, Windsurf) вызывать Errorium напрямую из IDE.
4. **Интерактивный граф связанных тредов:** Визуализация связанных обсуждений Stack Overflow (дубликаты, ссылки в ответах) напрямую в результатах поиска.
5. **SSO и панель администрирования:** Единая точка входа (OAuth2 / OpenID Connect: GitHub, Google, корпоративный IdP), ролевой доступ (RBAC) и панель управления индексами и промптами.

---

## Архитектура системы

Система построена по микросервисной распределённой архитектуре и разделена на три ключевых слоя:

```
[ Пользователь в браузере ]           [ AI-ассистенты: Cursor / Claude Code ]
             │                                          │
             │ HTTP (REST)                              │ Remote MCP (HTTP / SSE)
             ▼                                          ▼
┌────────────────────────────────────────────────────────────────────────┐
│                        Web Frontend (:3000)                            │
│                        Пользовательский Web UI                         │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ HTTP REST API (:8000)
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│                   Gateway & MCP Service (:8000)                        │
│                RAG-оркестратор • Фасад API • MCP Server                │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ gRPC (:50051, protos/search.proto)
                                    ▼
┌────────────────────────────────────────────────────────────────────────┐
│                     Search Engine Core (:50051)                        │
│    Самописный Inverted Index • BM25 с нуля • Code Tokenizer            │
└────────────────────────────────────────────────────────────────────────┘
```

### Сервисы

| Сервис | Директория | Назначение | Интерфейс |
| :--- | :--- | :--- | :--- |
| **Search Engine Indexer** | `services/search_engine_indexer/` | [Роль 1] Потоковый парсинг 100GB дампа, токенизация кода/ошибок, построение индекса | Офлайн-процесс, запись в `data/index/` |
| **Search Engine Core** | `services/search_engine_core/` | [Роль 2] Поисковое ядро, расчет BM25, хранение/чтение Posting Lists, gRPC-сервер | gRPC Server (`:50051`) |
| **Gateway & MCP Service** | `services/gateway/` | [Роль 3] RAG-оркестрация, вызовы LLM, агрегация результатов поиска, фасады API | REST API (`:8000`), Remote MCP Server (`:8000/sse`) |
| **Web Frontend** | `services/frontend/` | [Роль 4] Пользовательский веб-интерфейс: ввод ошибок, просмотр тредов и ответа | Web UI (`:3000`) |

---

## Академические требования (Кафедра ИУ5)

В соответствии с требованиями НИРС:
- **Никаких сторонних поисковых библиотек:** Категорически запрещено использование `Elasticsearch`, `OpenSearch`, `Lucene`, `rank-bm25`, `tantivy` и т.д. Инвертированный индекс и расчет метрик реализованы вручную.
- **Алгоритм ранжирования BM25:**
  $$IDF(t) = \ln\left(1 + \frac{N - DF(t) + 0.5}{DF(t) + 0.5}\right)$$
  $$BM25(q, d) = \sum_{t \in q} IDF(t) \cdot \frac{TF(t, d) \cdot (k_1 + 1)}{TF(t, d) + k_1 \cdot \left(1 - b + b \cdot \frac{|d|}{avgdl}\right)}$$
  *Параметры:* $k_1 = 1.5$, $b = 0.75$.
- **Межсервисный протокол:** Взаимодействие между Gateway и Search Engine происходит строго через **gRPC** по контракту `protos/search.proto`.
- **Токенизация кода:** Сохранение неделимыми идентификаторов ошибок (`NullPointerException`), кодовых путей (`fmt.Println`, `os.path.join`), утилит (`pip3`, `docker-compose`) и синтаксиса (`C++`, `.NET`).

---

## Структура проекта

```text
.
├── AGENTS.md                  # Правила и регламент для AI-агентов (SDD)
├── README.md                  # Данное описание проекта
├── STATUS.md                  # Состояние проекта и следующий шаг
├── CHANGE_HISTORY.md          # Журнал изменений архитектуры и реализации
├── Makefile                   # Автоматизация сборки, тестов, gRPC и бенчмарков
├── docker-compose.yml         # Оркестрация локального запуска всех сервисов
├── protos/                    # Контракты gRPC
│   ├── search.proto           # Поисковое ядро и ранжирование BM25
│   └── graph.proto            # Граф связанных тредов
├── docs/                      # Документация проекта (Spec-Driven Development)
│   ├── README.md              # Карта документов
│   ├── document-manifest.json # Машиночитаемый манифест документов
│   ├── Product/               # Поведение продукта, сценарии, экраны, данные
│   ├── Tech/                  # Архитектура, запуск, хранение, API, тесты, карта кода
│   └── Service/               # Архитектурные решения (ADR), источники, верификация
├── services/
│   ├── search_engine_indexer/ # [Роль 1] Потоковый парсер дампа, токенизатор, инвертированный индекс
│   │   ├── Dockerfile
│   │   └── README.md
│   ├── search_engine_core/    # [Роль 2] BM25 с нуля, Top-K отбор, gRPC-сервер ядра
│   │   ├── Dockerfile
│   │   └── README.md
│   ├── gateway/               # [Роль 3] Шлюз, RAG, SSO, MCP Server
│   │   ├── Dockerfile
│   │   └── README.md
│   └── frontend/              # [Роль 4] Веб-интерфейс пользователя, граф знаний, админка
│       ├── Dockerfile
│       └── README.md
├── data/                      # Локальные дампы и индексы (в .gitignore)
├── benchmark/                 # Оценка качества поиска (НИРС: Recall@k, MRR)
└── tests/
    ├── unit/                  # Модульное тестирование
    └── integration/           # Интеграционное тестирование
```

---

## Быстрый старт

### Требования
- [Docker](https://docs.docker.com/get-docker/) и [Docker Compose](https://docs.docker.com/compose/)
- [GNU Make](https://www.gnu.org/software/make/)  
*(Все зависимости, среды исполнения и библиотеки изолированы в Docker-контейнерах)*

### 1. Запуск всех сервисов системы

Сборка образов и старт всех сервисов одной командой:

```bash
make up
# или напрямую: docker compose up --build
```

После старта доступны следующие интерфейсы:
- **Web UI:** [http://localhost:3000](http://localhost:3000)
- **REST API документация (Swagger):** [http://localhost:8000/docs](http://localhost:8000/docs)
- **Search Engine gRPC:** `localhost:50051`

Для остановки сервисов:
```bash
make down
```

### Full-индексация всего дампа Stack Overflow (КТ3, `feat/full-index-lazy-core`)

Режим `full` индексатора (`docs/Tech/03-data.md` п. 4.6, `services/search_engine_indexer/README.md` §3.2): весь корпус по 64 hash-шардам
без выборок на диск, параллельные стримящие воркеры, sidecar `lexicon.db` (ленивое ядро), глобальный граф одним проходом
`PostLinks.xml`, возобновление по `build_state.json`. Прогресс по шардам — в лог (процент/ETA линейные).

```bash
# Репак дампа в несолидный 7z на SSD (один раз, -ms=off обязателен):
#   cd /путь/к/sodump && 7z a -t7z -mx=9 -m0=LZMA2 -mmt=16 -ms=off so-src.7z Posts.xml PostLinks.xml Tags.xml
SO_DUMP_DIR=/путь/к/ssd SO_DUMP_FILE=so-src.7z FULL_WORKERS=4 make index-full
# хост-запуск (вне контейнера; полный путь к архиву, 7z на хосте):
#   PYTHONPATH=services/search_engine_indexer/src SEVENZIP_BIN=7z SO_DUMP_ARCHIVE=/путь/so-src.7z \
#     INDEX_OUTPUT_PATH=data/index FULL_WORKERS=4 python3 -m indexer full
# доставка на прод: scp -r data/index root@VM-624543:~/Errorium/data/ && docker restart errorium_search_core
```

Требования: ~95 ГБ свободно на SSD с архивом, 16 ГБ RAM, ноутбук на зарядке (от простоя не засыпает). Оценки: SSD+7z+4–6 воркеров
≈ 4–6 ч (HDD без параллелизма ≈ 25–30 ч). На машине сессии: 65 ГБ solid-архив `/home/archi/Downloads/stackoverflow.com.7z`,
111 ГБ свободно, job в фоне (12/64 шардов на момент последнего прогона гейтов; состояние — `data/index-full.log`,
`data/index/build_state.json`).

Гейты: `make test-unit` (в контейнере; в dockerless-сессии 2 grpc-теста — артефакт отсутствия `.venv` grpcio), `make test-integration`
(3 skip — принятое исключение граф-фикстур 27539308/15478423), `make benchmark` (Recall@10 ≥ 0.75, MRR@10 ≥ 0.50).

---

## Разработка и тестирование

Все команды разработки обёрнуты в `Makefile` и выполняются внутри изолированных контейнеров:

### Генерация кода gRPC из Protobuf
При обновлении `protos/search.proto`:

```bash
make proto
```

### Запуск тестов
```bash
# Запуск unit-тестов
make test-unit

# Запуск интеграционных тестов
make test-integration

# Запуск всех тестов
make test
```

### Индексатор и корпус benchmark
Индексатор — офлайн-задача со своим compose-файлом (`docker-compose.indexer.yml`), подробности — `services/search_engine_indexer/README.md`:

```bash
# Индекс малого корпуса benchmark (30 документов, секунды) → data/index-benchmark/
make index-corpus

# Выборка из дампа Stack Overflow → data/index/ (архив монтируется только на чтение)
SO_DUMP_DIR=/путь/к/каталогу/с/архивом make index-sample
```

Корпус и вопросы лежат в `benchmark/` (описание — `docs/Tech/05-verification.md`, раздел 3).

### Оценка качества поиска (Бенчмарк НИРС)
Проверка метрик качества ранжирования ($Recall@k$ и $MRR$):

```bash
make benchmark
```

---

## Контрольные точки НИРС

- [x] **КТ 1 (Октябрь):** Документация SDD (`docs/`), регламенты (`README.md`, `AGENTS.md`, `STATUS.md`), контракты gRPC (`protos/search.proto`, `protos/graph.proto`), каркас мультиконтейнерного стека (`docker-compose.yml`).
- [ ] **КТ 2 (Ноябрь):** Самописный инвертированный индекс и алгоритм BM25. Бенчмарк ($Recall@k$, $MRR$). RAG-генерация ответов через LLM.
- [ ] **КТ 3 (Декабрь):** Интеграция Frontend + Gateway + Search Engine Core + MCP Server + Thread Graph Visualization + SSO/Admin. Демонстрация работы в Cursor/Claude Code. Итоговый отчёт и защита.

---

## Методология разработки

Проект строго следует принципам **Spec-Driven Development (SDD)**. Любое изменение в коде обязательно проходит цепочку:  
`Документация (docs/)` $\rightarrow$ `Тесты (tests/)` $\rightarrow$ `Реализация` $\rightarrow$ `Бенчмарк` $\rightarrow$ `Лог (CHANGE_HISTORY.md)`.  
Подробные правила описаны в файле [AGENTS.md](AGENTS.md).
