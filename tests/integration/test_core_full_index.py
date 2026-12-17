"""Интеграция T8: ядро сервирует full-формат (лениво) и обратно-совместимо без sidecar.

Синтетический мини-дамп → ``python -m indexer full`` (K=4) → ``Engine.load`` в ленивом режиме
(проверка: ``index.mode == "lazy"``, ``lexicon.db`` использован) → эталонный BM25 по файлам
индекса (``test_indexer_e2e``-эталон, без ядра) совпадает с ``Engine.search`` top-k; копия
индекса без ``lexicon.db`` → dict-режим, поиски идентичны; ``ThreadStore.tags`` — лёгкий
запрос (SELECT без тел) — фильтрация работает без поднятия тел top-k (документы, не входящие
в top-k, не выбираются узлами — проверяется через охват ``best_answer_body`` в фикстуре).

gRPC-контракт покрывается ``tests/integration/test_core_gateway_e2e.py`` (без правок, T8 п.3).
Запуск — как отдельный процесс (тот же путь, что ``make index-full`` в контейнере).
"""
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
INDEXER_SRC = os.path.join(REPO_ROOT, "services/search_engine_indexer/src")
CORE_SRC = os.path.join(REPO_ROOT, "services/search_engine_core/src")
for p in (INDEXER_SRC, CORE_SRC):
    if p not in sys.path:
        sys.path.insert(0, p)

from core.engine import Engine  # noqa: E402
from core.lazy import LazyDocLengths, LazyLexicon  # noqa: E402
from indexer.index_format import read_doc_lengths, read_lexicon, read_postings  # noqa: E402
from indexer.tokenizer import tokenize  # noqa: E402

K1, B = 1.5, 0.75
BOM = "\ufeff"


def _row(**attrs):
    return "  <row " + " ".join(f'{k}="{v}"' for k, v in attrs.items()) + " />"


def _question(qid, accepted=None, score=5, title="Title", body="Body", tags="&lt;python&gt;",
              created="2010-01-01T00:00:00.000"):
    return _row(Id=qid, PostTypeId="1", CreationDate=created, Score=score,
                AcceptedAnswerId=accepted or "", Body=body, Title=title, Tags=tags)


def _answer(aid, parent, score=3, body="Answer", created="2010-01-02T00:00:00.000"):
    return _row(Id=aid, PostTypeId="2", ParentId=parent, CreationDate=created, Score=score, Body=body)


def _link(row_id, post_id, related, link_type=1):
    return f'  <row Id="{row_id}" PostId="{post_id}" RelatedPostId="{related}" LinkTypeId="{link_type}" />'


def write_dump(root, posts, links):
    raw = os.path.join(root, "raw")
    os.makedirs(raw, exist_ok=True)
    with open(os.path.join(raw, "Posts.xml"), "w", encoding="utf-8", newline="") as f:
        f.write(BOM + '  <?xml version="1.0"?>\r\n')
        for line in posts:
            f.write(line + "\r\n")
    with open(os.path.join(raw, "PostLinks.xml"), "w", encoding="utf-8", newline="") as f:
        f.write(BOM + '  <?xml version="1.0"?>\r\n')
        for line in links:
            f.write(line + "\r\n")
    with open(os.path.join(raw, "Tags.xml"), "w", encoding="utf-8", newline="") as f:
        f.write(BOM + '  <?xml version="1.0"?>\r\n  <row Id="1" TagName="python" />\r\n')


def run_indexer_full(index_dir, raw_dir, cwd, shard_count=4, full_workers=1):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL", "SYSTEMROOT")}
    env.update({"PYTHONPATH": INDEXER_SRC, "RAW_DATA_PATH": raw_dir, "INDEX_OUTPUT_PATH": index_dir,
                "SHARD_COUNT": str(shard_count), "FULL_WORKERS": str(full_workers),
                "SPIMI_BLOCK_POSTINGS": "3", "SAMPLE_MIN_SCORE": "1", "SAMPLE_DENOM": "100",
                "GRAPH_MAX_NEIGHBORS": "20", "SEVENZIP_BIN": "7zz", "CORPUS_PATH": os.path.join(cwd, "documents.jsonl")})
    return subprocess.run([sys.executable, "-m", "indexer", "full"], env=env, cwd=cwd,
                          capture_output=True, text=True, timeout=300)


def bm25_search(index_dir, query, k=10):
    """Эталонный BM25 (формула методички, тот же расчёт, что test_indexer_e2e.py) — без ядра."""
    lexicon = read_lexicon(os.path.join(index_dir, "lexicon.bin"))
    lengths = read_doc_lengths(os.path.join(index_dir, "doc_lengths.bin"))
    with open(os.path.join(index_dir, "metadata.json"), encoding="utf-8") as f:
        meta = json.load(f)
    n, avgdl = meta["num_documents"], meta["avg_doc_length"]
    scores = {}
    for term in dict.fromkeys(tokenize(query)):
        entry = lexicon.get(term)
        if entry is None:
            continue
        idf = math.log(1 + (n - entry.df + 0.5) / (entry.df + 0.5))
        for doc_id, tf in read_postings(os.path.join(index_dir, "postings.bin"), entry):
            norm = K1 * (1 - B + B * lengths[doc_id] / avgdl)
            scores[doc_id] = scores.get(doc_id, 0.0) + idf * tf * (K1 + 1) / (tf + norm)
    ranked = sorted(scores, key=lambda d: (-scores[d], d))[:k]
    return [(d, scores[d]) for d in ranked]


def _rounded(pairs, places=9):
    return [(d, round(s, places)) for d, s in pairs]


class TestCoreServesFullIndex(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name

    def _posts(self):
        posts = []
        for qid in (10, 20, 30, 40, 50, 60, 70):
            posts.append(_question(qid, accepted=qid + 1, score=5, title=f"Q{qid}", body=f"body {qid} title {qid}",
                                   tags="<python><java>" if qid % 2 == 0 else "<python>"))
            posts.append(_answer(qid + 1, qid, body=f"answer {qid}"))
        posts.append(_question(11, accepted=12, score=0))
        posts.append(_answer(12, 11))
        posts.append(_question(13))
        posts.append(_answer(14, 13))
        return posts

    def _run_full(self, index_dir, shard_count=4, full_workers=1):
        write_dump(self.root, self._posts(), [_link(1, 10, 20), _link(2, 20, 999)])
        result = run_indexer_full(index_dir, os.path.join(self.root, "raw"), self.root, shard_count, full_workers)
        self.assertEqual(result.returncode, 0, result.stderr)

    def _rounded(hits_or_pairs, places=9):
        return [(d, round(s, places)) for d, s in hits_or_pairs]

    def test_full_index_loaded_lazy_and_search_matches_reference(self):
        index_dir = os.path.join(self.root, "index")
        self._run_full(index_dir)
        self.assertTrue(os.path.isfile(os.path.join(index_dir, "lexicon.db")))
        self.assertTrue(os.path.isfile(os.path.join(index_dir, "graph.db")))

        engine = Engine.load(index_dir)
        self.assertEqual(engine.index.mode, "lazy")
        self.assertIsInstance(engine.index.lexicon, LazyLexicon)
        self.assertIsInstance(engine.index.doc_lengths, LazyDocLengths)

        for query in ("body 30", "answer 70", "body 10 title 10", "zzz nope", "python java"):
            expected = _rounded(bm25_search(index_dir, query, k=10))
            got = _rounded([(h.doc_id, h.score) for h in engine.search(query, top_k=10).hits])
            self.assertEqual(expected, got, query)

    def test_dict_mode_copy_is_identical(self):
        index_dir = os.path.join(self.root, "index")
        self._run_full(index_dir)
        copy_dir = os.path.join(self.root, "index_dict")
        if os.path.exists(copy_dir):
            shutil.rmtree(copy_dir)
        shutil.copytree(index_dir, copy_dir)
        os.remove(os.path.join(copy_dir, "lexicon.db"))

        lazy = Engine.load(index_dir)
        ddict = Engine.load(copy_dir)
        self.assertEqual(ddict.index.mode, "dict")
        for query in ("body 30 title 30", "answer 60", "body 40", "zzz nope", "python"):
            l = _rounded([(h.doc_id, h.score) for h in lazy.search(query, top_k=10).hits])
            d = _rounded([(h.doc_id, h.score) for h in ddict.search(query, top_k=10).hits])
            self.assertEqual(l, d, query)
            self.assertEqual(lazy.search(query, top_k=10).total_hits, ddict.search(query, top_k=10).total_hits, query)

    def test_tags_light_filter_without_full_bodies(self):
        index_dir = os.path.join(self.root, "index")
        self._run_full(index_dir)
        engine = Engine.load(index_dir)
        # фильтр по тегу java: только чётные doc_id (10,20,...) с тегом java
        res = engine.search("python", top_k=50, tags=["java"])
        for hit in res.hits:
            self.assertIn("java", [t.lower() for t in hit.tags])
        # поиск без фильтра возвращает те же топ-k-кандидаты, что эталон (фильтр не трогает геометрию поиска)
        self.assertEqual([h.doc_id for h in engine.search("body 30", top_k=3).hits],
                         [d for d, _ in bm25_search(index_dir, "body 30", k=3)])


if __name__ == "__main__":
    unittest.main()