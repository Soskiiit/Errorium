"""Режим ``full``: весь корпус Stack Overflow по hash-шардам (docs/Tech/03-data.md, п. 4.6, T4/T5).

- ``K = SHARD_COUNT`` непересекающихся шардов: шард ``r`` берёт треды с ``thread_hash(id) % K == r``
  (тот же хеш Кнута, что у ``in_sample``; **без расширения соседями**).
- Параллельные **стримящие** воркеры: каждый — один потоковый проход ``Posts.xml`` через
  ``open_member`` (7z ``7zz x -so`` или сырой файл, п. 4.2), отбор ``select_rows`` по хешу,
  разбор ``parse_row`` **в памяти**, ``build_threads``, шардовая ``graph_shard_<r>.db``,
  SPIMI-блоки ``block_s<r>_%06d.run`` в общий ``.building`` (без шардовых выборок на диск),
  отсортированный ``doc_lengths_shard_<r>.bin``, память шарда освобождается.
- Главный процесс: ``multiprocessing.Pool(FULL_WORKERS)``, ``imap_unordered`` по неготовым
  шардам, атомарный ``build_state.json`` (обновляет только главный процесс; воркеры не пишут).
- Возобновление: готовые шарды пропускаются (``shards_done``); несовпадение параметров
  (K, min_score) → ``ValueError``. После успешной публикации повторный запуск — ранний выход.
- После всех шардов: множество валидных doc_id из шардовых node-БД (стриминг), один проход
  ``PostLinks.xml`` → глобальный ``graph.db`` (``merge_shard_graphs``: ATTACH шардовых БД,
  рёбра только между валидными, индексы после вставки; шардовые БД удаляет вызывающий),
  финальное k-way слияние блоков всех шардов + слияние длин, ``metadata.json``
  (``index_mode="full"``), ``full_manifest.json``; публикация атомарно (``metadata.json`` последним);
  при падении прежний индекс не тронут. После успеха — блоки и шардовые файлы удаляются.

Только стандартная библиотека (ADR-008); готовых поисковых библиотек нет (ADR-001).
"""
import glob
import hashlib
import json
import os
import shutil
import sqlite3
import time
from multiprocessing import Pool
from typing import Callable, Dict, Optional, Set, Tuple

from .config import Config
from .graph_db import merge_shard_graphs, node_from_thread, write_graph_db
from .index_format import read_doc_lengths
from .pipeline import document_text
from .sampler import build_edges, build_threads, in_shard, iter_lines, parse_link_row, parse_row, select_rows
from .sources import open_member
from .spimi import (BUILDING_DIR, _publish, accumulate_blocks, finalize_index, merge_doc_lengths,
                    write_doc_lengths_shard)
from .tokenizer import tokenize

BUILD_STATE_FILE = "build_state.json"
MANIFEST_FILE = "full_manifest.json"


def _state_path(cfg: Config) -> str:
    return os.path.join(cfg.index_output_path, BUILD_STATE_FILE)


def _params_signature(cfg: Config) -> str:
    params = {"shard_count": cfg.shard_count, "sample_min_score": cfg.sample_min_score}
    return hashlib.sha256(json.dumps(params, sort_keys=True).encode("utf-8")).hexdigest()


def _atomic_write_json(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    os.replace(tmp, path)


def _load_state(cfg: Config) -> Optional[dict]:
    path = _state_path(cfg)
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _validate_state(state: Optional[dict], cfg: Config) -> None:
    if state is None:
        return
    if state.get("shard_count") != cfg.shard_count or state.get("sample_min_score") != cfg.sample_min_score:
        raise ValueError(
            "build_state.json: параметры (shard_count/sample_min_score) не совпадают с текущими; "
            "пересборка с другими параметрами требует чистого каталога сборки "
            "(rm -rf <INDEX_OUTPUT_PATH>/.building)"
        )


def _state_doc(cfg: Config, done: Set[int]) -> dict:
    return {
        "shard_count": cfg.shard_count,
        "sample_min_score": cfg.sample_min_score,
        "full_workers": cfg.full_workers,
        "params_signature": _params_signature(cfg),
        "shards_done": sorted(done),
    }


def build_shard(shard: int, cfg: Config, building: str, block_postings: int) -> Tuple[int, Dict[str, int]]:
    """Воркер шарда ``r`` — самодостаточен и picklable (главный процесс вызывает через Pool).

    В ОЗУ воркера — только его шард (~1.3–1.7 ГБ при K=64 на реальном корпусе; на фикстурах — байты).
    """
    in_corpus = lambda doc_id: in_shard(doc_id, cfg.shard_count, shard)  # noqa: E731

    with open_member(cfg, "Posts.xml") as stream:
        rows = [r for r in (parse_row(line) for line in select_rows(iter_lines(stream), in_corpus)) if r]

    threads = build_threads(rows, cfg.sample_min_score)

    shard_db = os.path.join(building, f"graph_shard_{shard}.db")
    write_graph_db(shard_db, (node_from_thread(t) for t in threads), edges=[])

    lengths, runs = accumulate_blocks(
        ((t.doc_id, tokenize(document_text(t))) for t in threads),
        building, block_postings, prefix=f"s{shard}_",
    )
    write_doc_lengths_shard(os.path.join(building, f"doc_lengths_shard_{shard}.bin"), lengths)

    return shard, {
        "docs": len(threads),
        "tokens": sum(lengths.values()),
        "blocks": len(runs),
    }


def _shard_job(job: Tuple[int, Config, str, int]) -> Tuple[int, Dict[str, int]]:
    """Picklable обёртка: распаковывает кортеж аргументов для ``Pool.imap_unordered``."""
    return build_shard(*job)


def _elapsed(started: float) -> str:
    return f"{time.time() - started:.0f}s"


def _shard_done_log(started: float, shard: int, k: int, c: Dict[str, int], ready: int) -> str:
    """Прогресс шарда: прошедшие секунды, доля r/K (проценты) и линейная ETA (elapsed/ready × остаток).

    ETA грубая (шарды разного размера), помечена «≈». При ready=0 ETA не считается.
    """
    elapsed = time.time() - started
    pct = f"{100 * ready / k:.0f}%" if k > 0 else "0%"
    if ready > 0:
        eta = int(elapsed / ready * (k - ready))
        return (f"[full] +{elapsed:.0f}s [{pct}] шард {shard}/{k} готов: документов {c['docs']}, "
                f"токенов {c['tokens']}, блоков {c['blocks']} (всего готово {ready}/{k}, ≈ ещё {eta}s)")
    return (f"[full] +{elapsed:.0f}s [{pct}] шард {shard}/{k} готов: документов {c['docs']}, "
            f"токенов {c['tokens']}, блоков {c['blocks']} (всего готово {ready}/{k})")


def run_full(cfg: Config, log: Callable[..., None] = print, timestamp: Optional[int] = None) -> dict:
    """Собирает full-индекс (п. 4.6) и публикует его в ``INDEX_OUTPUT_PATH``. Возвращает манифест."""
    started = time.time()
    ts = int(started) if timestamp is None else int(timestamp)
    out_dir = cfg.index_output_path
    K = cfg.shard_count
    workers = cfg.full_workers
    state_path = _state_path(cfg)

    state = _load_state(cfg)
    _validate_state(state, cfg)
    done: Set[int] = set(state["shards_done"]) if state else set()

    meta_path = os.path.join(out_dir, "metadata.json")
    manifest_path = os.path.join(out_dir, MANIFEST_FILE)
    if state is not None and len(done) == K and os.path.isfile(meta_path) and os.path.isfile(manifest_path):
        log(f"[full] все {K} шардов готовы, индекс уже опубликован — пропускаю сборку")
        try:
            with open(manifest_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass  # повреждён — пересобираем

    building = os.path.join(out_dir, BUILDING_DIR)
    todo = [r for r in range(K) if r not in done]
    # Guard до makedirs: state «все шарды готовы», но артефакты утрачены и индекс не
    # опубликован → ошибка, а не тихая публикация пустого индекса из нуля блоков.
    if not todo and not glob.glob(os.path.join(building, "block_s*_*.run")) \
            and not glob.glob(os.path.join(building, "graph_shard_*.db")):
        raise ValueError(
            "shards done but .building артефакты отсутствуют и индекс не опубликован: "
            "удалите build_state.json для полной пересборки"
        )
    os.makedirs(building, exist_ok=True)
    log(f"[full] шардов K={K}, воркеров FULL_WORKERS={workers}, готовых: {len(done)}, в работе: {len(todo)}")

    jobs = [(r, cfg, building, cfg.spimi_block_postings) for r in todo]
    counts: Dict[int, Dict[str, int]] = {}
    if workers <= 1 or len(jobs) <= 1:
        for job in jobs:
            shard, c = build_shard(*job)
            counts[shard] = c
            done.add(shard)
            log(_shard_done_log(started, shard, K, c, len(done)))
            _atomic_write_json(state_path, _state_doc(cfg, done))
    else:
        with Pool(processes=workers) as pool:
            for shard, c in pool.imap_unordered(_shard_job, jobs):
                counts[shard] = c
                done.add(shard)
                log(_shard_done_log(started, shard, K, c, len(done)))  # только главный процесс
                _atomic_write_json(state_path, _state_doc(cfg, done))

    total_docs = sum(c["docs"] for c in counts.values())
    total_tokens = sum(c["tokens"] for c in counts.values())
    total_blocks = sum(c["blocks"] for c in counts.values())
    log(f"[full] шаг 1/3: шарды готовы — документов {total_docs}, токенов {total_tokens}, блоков {total_blocks}")

    # --- валидные doc_id: стриминг из шардовых node-БД (множество в главном процессе)
    shard_dbs = sorted(glob.glob(os.path.join(building, "graph_shard_*.db")))
    valid_ids: Set[int] = set()
    for path in shard_dbs:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            for (doc_id,) in conn.execute("SELECT doc_id FROM thread_nodes"):
                valid_ids.add(doc_id)
        finally:
            conn.close()
    log(f"[full] валидных doc_id: {len(valid_ids)}")

    log(f"[full] шаг 2/3: глобальный graph.db — узлов {len(valid_ids)}, рёбер из PostLinks.xml (поток, оба конца валидны)")
    with open_member(cfg, "PostLinks.xml") as stream:
        raw_links = (parse_link_row(line) for line in iter_lines(stream))
        links = (l for l in raw_links if l is not None)
        edges = build_edges(links, valid_ids)
    log(f"[full] шаг 2/3 готов: рёбер графа {len(edges)}")

    global_graph = os.path.join(building, "graph.db")
    graph_counts = merge_shard_graphs(global_graph, shard_dbs, edges, valid_ids)
    log(f"[full] шаг 2/3: graph.db слит из {len(shard_dbs)} шардовых БД, узлов {graph_counts['nodes']}")

    # --- финальное слияние блоков всех шардов + длин (k-way)
    log("[full] шаг 3/3: k-way слияние блоков всех шардов и длин -> lexicon.bin/postings.bin/doc_lengths.bin + lexicon.db")
    runs = sorted(glob.glob(os.path.join(building, "block_s*_*.run")))
    shard_len_files = sorted(glob.glob(os.path.join(building, "doc_lengths_shard_*.bin")))
    merged_counts: Dict[str, int] = {"num_documents": len(valid_ids), "total_tokens": total_tokens, "avg_doc_length": 0.0}
    if shard_len_files:
        log(f"[full] шаг 3/3: длинных шардов {len(shard_len_files)}, блоков {len(runs)} (k-way слияние длин -> doc_lengths.bin)")
    merged_counts = merge_doc_lengths(shard_len_files, os.path.join(building, "doc_lengths.bin"))
    log(f"[full] шаг 3/3: длин слито {merged_counts['num_documents']} документов, {merged_counts['total_tokens']} токенов, "
        f"средняя {merged_counts['avg_doc_length']:.1f}")
    lengths = read_doc_lengths(os.path.join(building, "doc_lengths.bin")) if os.path.isfile(
        os.path.join(building, "doc_lengths.bin")) else {}

    log(f"[full] шаг 3/3: блоков на слияние {len(runs)}, длин {len(lengths)} -> lexicon/postings/doc_lengths + lexicon.db sidecar")
    meta = finalize_index(runs, lengths, building, index_mode="full", timestamp=ts,
                          source={"mode": "full", "shard_count": K, "full_workers": workers,
                                  "sample_min_score": cfg.sample_min_score, "manifest": MANIFEST_FILE})
    meta["index_mode"] = "full"
    meta["num_documents"] = merged_counts["num_documents"]
    meta["total_tokens"] = merged_counts["total_tokens"]
    meta["avg_doc_length"] = merged_counts["avg_doc_length"]

    manifest = {
        "mode": "full",
        "shard_count": K,
        "full_workers": workers,
        "sample_min_score": cfg.sample_min_score,
        "num_documents": meta["num_documents"],
        "edges": graph_counts["edges"],
        "total_tokens": meta["total_tokens"],
        "vocabulary_size": meta["vocabulary_size"],
        "avg_doc_length": meta["avg_doc_length"],
        "build_timestamp": ts,
    }
    log(f"[full] шаг 3/3: metadata/manifest написаны ({meta['num_documents']} документов, {meta['vocabulary_size']} термов) -> публикация (атомарный os.replace из .building)")
    _atomic_write_json(os.path.join(building, MANIFEST_FILE), manifest)
    _publish(building, out_dir, meta, {"graph.db": global_graph, MANIFEST_FILE: os.path.join(building, MANIFEST_FILE)})

    # --- очистка промежуточных артефактов full-сборки (п. 4.6 шаг 5); build_state.json (в корне индекса) остаётся
    for pattern in ("block_s*_*.run", "graph_shard_*.db", "doc_lengths_shard_*.bin"):
        for path in glob.glob(os.path.join(building, pattern)):
            os.remove(path)
    # .building больше не нужен: блоки/шарды удалены, state лежит рядом с индексом
    shutil.rmtree(building, ignore_errors=True)

    log(f"[full] опубликовано за {time.time() - started:.1f} с: документов {meta['num_documents']}, "
        f"термов {meta['vocabulary_size']}, рёбер {graph_counts['edges']}; средняя длина {meta['avg_doc_length']:.1f}")
    return manifest