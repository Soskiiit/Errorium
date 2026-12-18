# STATUS.md — Текущее состояние и следующий шаг проекта Errorium

## 1. Текущий статус проекта
- **Этап:** **КТ 3 (Завершена).** Все три волны (Волна A, Волна B, Волна C) и 18 задач итерации 2 выполнены и верифицированы.
- **Инфраструктура и оркестрация:**
  - Полный стек поднимается через `docker compose -f docker-compose.dev.yml up --build` (`make dev-docker`).
  - Все сетевые порты вынесены в переменные `.env` (`FRONTEND_PORT=3000`, `GATEWAY_PORT=8000`, `SEARCH_GRPC_PORT=50051`, `POSTGRES_PORT=5432`, `GARAGE_PORT=3900`).
  - Контракт переменных окружения выверен (2026-11-20): `.env.example` синхронизирован с compose и `pkg/config` gateway (credentials `POSTGRES_*`, `SSO_REDIRECT_BASE`, порты продакшн-фронтенда); gateway получает ключи SSO/LLM/SMTP/JWT через `env_file: .env`, сертификат НУЦ монтируется в `/app/certs`. Регрессия закрыта тестом `tests/unit/test_env_contract.py` (307 unit-тестов OK).
  - Наблюдаемость и dev-среда (2026-11-20): каждый HTTP-запрос Gateway логируется middleware `RequestLogger` (`docker logs -f errorium_gateway_dev`); dev-nginx отдаёт статику с `Cache-Control: no-cache`, скрипты SPA подключены с версионным `?v=`; для dev-поиска построен индекс малого корпуса в `data/index/` (без индекса core отвечает `search backend unavailable`).
  - Пайплайн автодеплоя `.github/workflows/deploy.yml` исправлен (2026-11-20, ADR-013): CI собирает все три образа (gateway, search-engine-core, frontend) и публикует в GHCR с тегом `:develop`; сервер получает только `docker-compose.yml` + `deploy/` (включая сертификат НУЦ Минцифры `deploy/certs/russian_trusted_root_ca.crt`) и ничего не собирает локально. Регрессия закрыта контрактом `tests/unit/test_deploy_contract.py` (317 unit-тестов OK).
- **Сквозная интеграция:**
  - Web Frontend (:3000) $\to$ Gateway (:8000) по REST API и SSE.
  - Gateway (:8000) $\to$ Search Engine Core (:50051) исключительно по gRPC (SearchService, GraphService).
  - Remote MCP Server (:8000/sse, :8000/mcp/messages) работает открыто без токенов (ADR-012) для подключения из Cursor и Claude Code.
  - Память чата для RAG (2026-11-20, ADR-014, ветка `fix/chat-memory`): окно из 5 последних сообщений + ячейка `chats.memory`, обновляемая remember-блоком модели; stateless-пути (поиск, MCP) не тронуты. Гейты зелёные (317 unit, 15 integration, бенчмарк NFR PASS); ждёт merge в `main` для деплоя.

---

## 2. Матрица готовности сервисов

| Компонент | Роль | Статус | Выполненный объем и подтверждение |
| :--- | :--- | :---: | :--- |
| **Search Engine Indexer** | Роль 1 | **Готов (КТ1–КТ3)** | Реализован потоковый парсер дампа Stack Overflow, токенизатор кода и ошибок (неделимые стектрейсы), SPIMI инвертированный индекс формата v1, SQLite база связей `graph.db`, режимы `sample` и `corpus` (в `graph.db` корпуса benchmark хранятся ответы документов для RAG, 2026-11-21). 212 unit + 9 integration тестов пройдены успешно. |
| **Search Engine Core** | Роль 2 | **Готов (КТ2–КТ3)** | BM25 алгоритм с нуля по методичке ИУ5 ($k_1=1.5, b=0.75$), потокобезопасная горячая перезагрузка `ReloadIndex`, gRPC-сервисы `SearchService` и `GraphService` (`:50051`), бенчмарк `evaluate.py` подтвердил NFR: $Recall@10=0.9667$ ($\ge 0.75$), $MRR@10=1.0000$ ($\ge 0.50$). |
| **Gateway & MCP Service** | Роль 3 | **Готов (КТ2–КТ3)** | REST API на Go stdlib, gRPC-клиенты к ядру, LLM-провайдеры (OpenAI, GigaChat с сертификатом НУЦ Минцифры, stub), RAG-оркестратор с семафором `LLM_MAX_CONCURRENT=8` и потоковым SSE-стримингом, открытый Remote MCP сервер с in-memory rate limiting, SSO Яндекс ID, сброс пароля по email (`LogMailer`/`SMTPMailer`), Admin API, bootstrap первого администратора `FIRST_ADMIN_*`. |
| **Web Frontend** | Роль 4 | **Готов (КТ1–КТ3)** | Адаптивный SPA без внешних фреймворков (Vanilla JS, HTML5, CSS3); клиентский слой `api.js` с прозрачным обновлением токенов; чаты с уникальными адресами `/chats/<uuid>` и потоковой выдачей RAG; восстановление пароля по email-ссылке `/reset-password?token=...` через реальные `POST /auth/password/forgot` и `/reset` (без моков, 2026-11-20); гостевой сайдбар без моковых записей (подсказка о входе); Star Map (`/star-map`) на чистом Canvas 2D (ADR-006) на реальных данных `/graph/threads`; открытый MCP без токенов (ADR-012), кнопка MCP ведёт на лендинг-якорь `#mcp`; профиль, загрузка аватара и теги. Все 318 unit и 39 e2e/integration тестов зеленые (2 skip — граф-фикстуры из дампа SO). |

---

## 3. Следующий шаг (Next Step)

1. **Итерация 3 выполнена и верифицирована, фиксы ревью применены (ветка `feat/full-index-lazy-core`, 2026-12-17/18, не закоммичены):** режим `full` (п. 4.6, `python -m indexer full` / `make index-full`): 64 hash-шарда без выборок на диск, 4–6 параллельных стримящих воркеров + прогресс по шардам, sidecar `lexicon.db`, глобальный граф `merge_shard_graphs`, атомарная публикация, resume по `build_state.json`, лимит контейнера 12g; **ленивое ядро** (`LazyLexicon` SQLite ro, `LazyDocLengths` mmap+bisect, `iter_postings`, bounded-аккумулятор `CORE_MAX_SCORED` + `ThreadStore.tags`, тела только top-k; dict-режим без sidecar — обратная совместимость). **Фиксы ревью 2026-12-18:** импорт `Iterator` (контейнеры Python 3.13 падали при импорте; хостовый 3.14 маскировал ленивыми аннотациями), потокобезопасный `LazyLexicon` (`check_same_thread=False` + лок — gRPC-сервер работает в пуле из 10 потоков), guard возобновления `run_full` (утраченные артефакты → ошибка, не пустая публикация), проброс `CORE_MAX_SCORED` в оба compose; +3 регрессионных теста. Гейты: 336 unit (2 ошибки — артефакт хоста без grpcio; в контейнере ядра 22 grpc-теста OK), 21 integration (3 skip — принятое исключение граф-фикстур), контейнерный benchmark Recall@3/5/10 = 0.9333/0.9333/0.9667, MRR@10 = 1.0000 (NFR PASS, без регрессий). **Full-сборка завершена 2026-12-18 02:37** (третья попытка): 6 847 824 документа, 32.96 млн термов, 1.61 млн рёбер, ~19 ГБ; ночные падения `merge_shard_graphs` (`too many attached databases - max 10`, затем `database _s0 is locked`) починены ночным агентом (autocommit + ATTACH/DETACH по одному шарду, не закоммичено) + регрессионный тест K=12. Доставка на `err_vps` **завершена 2026-12-18 ~06:20**: ночной rsync упал (нет rsync на сервере), watchdog остановлен, индекс доставлен через scp (~8 мин), переключён в `~/Errorium/data/index/` (старый 30-доковый — в `index-old-corpus` для rollback); core healthy, ленивая загрузка full-индекса ~1 с, процесс ~291 МБ на 967 MiB RAM.Известное ограничение: поиск по частотному термину на холодном кэше — минуты (обогащение тегами всех кандидатов по 13-ГБ graph.db). **Осталось:** поправить завышенные прогнозы в доках (факт: 6.85 млн тредов / ~19 ГБ, а не 12 млн / 33 ГБ) и противоречие §7.5/§7.6 `verification.md` про бенчмарк. **Чат (2026-12-18, FR-2.2/2.5/2.6, в рабочем дереве, ждут коммита и merge в `main`):** приветливый системный промпт (прод-БД `rag_config` уже обновлена — действует сразу), адаптивная инструкция вместо жёсткой «суть/код/профилактика» на любой запрос (действует после CI-образа gateway), минимальный markdown (`*`, `**`, `` ` ``) в ответах ассистента, анимированная заглушка «Errorium думает…» до первого токена. Гейты: Go все пакеты OK, 340 unit (2 ошибки — артефакт хоста без grpcio), 21 integration (3 skip).
2. **Запуск прода на errorium.ru (остаток на стороне сервера, не кода):** ...
   - Заполнить `~/Errorium/.env` по `.env.example`: `GIGACHAT_CLIENT_ID/SECRET`, `LLM_PROVIDER=gigachat`, `SSO_REDIRECT_BASE=https://errorium.ru`, `FRONTEND_URL=https://errorium.ru`, SMTP (деплой `.env` не доставляет). `GIGACHAT_CA_CERT` можно не задавать — путь `/app/certs/russian_trusted_root_ca.crt` стал дефолтом в `pkg/config`.
   - Положить поисковый индекс в `~/Errorium/data/index/` (без него core стартует unready, поиск недоступен).
   - Влить ветку в `main` — деплой триггерится только на push в `main` (или `workflow_dispatch`). Включая `fix/chat-memory` (память чата, ADR-014): миграция `000004` накатится автоматически при старте gateway.
2. **Защита проекта НИРС:**
   - Демонстрация поиска решений и стектрейсов через Web UI (`http://localhost:3000`).
   - Демонстрация интерактивного графа связей Star Map на Canvas 2D.
   - Демонстрация работы открытого Remote MCP сервера через внешнюю IDE (Cursor / Claude Code) по SSE-протоколу.
   - Подготовка финальной презентации и отчета по ГОСТ.
3. **Дальнейшее развитие (после КТ3):**
   - Перевод индексатора (Роль 1) в режим `full` на полный 100 ГБ архив Stack Overflow с хеш-шардированием.
   - Расширение панели администратора во фронтенде (графики задержек, управление RAG-конфигом через Web UI).
