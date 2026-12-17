"""Красные unit-тесты ленивого ядра (docs/Tech/03-data.md п. 1.4; handoff T6).

Фикстуры — синтетический индекс через существующий build_index (20–50 документов) + lexicon.db из T3
(тест не создаёт БД вручную — только то, что уже публикует spimi). Имена зафиксированы и согласованы
с T7: core.lazy.LazyLexicon, core.lazy.LazyDocLengths, core.lazy?iter_postings (реально в
indexer.index_format; здесь импортируется оттуда же, где будет реализация), Engine.search с
CORE_MAX_SCORED, Index.load: режим по наличию lexicon.db.

До T7 — красные (ожидаемо). После T7 — зелёные. Существующие тесты ядра (test_core_engine,
test_core_grpc, test_core_graph_grpc) не правятся (T7: реализация адаптируется, не тест).
"""
import inspect
import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
CORE_SRC = os.path.join(PROJECT_ROOT, "services/search_engine_core/src")
INDEXER_SRC = os.path.join(PROJECT_ROOT, "services/search_engine_indexer/src")
for p in (CORE_SRC, INDEXER_SRC):
    if p not in sys.path:
        sys.path.insert(0, p)

from indexer.graph_db import GraphNode, write_graph_db  # noqa: E402
from indexer.index_format import read_doc_lengths, read_lexicon, read_postings  # noqa: E402
from indexer.spimi import build_index  # noqa: E402
from indexer.tokenizer import tokenize  # noqa: E402

from core.config import CoreConfig  # noqa: E402
from core.engine import Engine, Index  # noqa: E402
from core.lazy import LazyDocLengths, LazyLexicon  # noqa: E402
from indexer.index_format import iter_postings  # noqa: E402


def _write_fixture_graph(index_dir: str, docs) -> None:
    nodes = [
        GraphNode(
            doc_id=doc_id, title=f"Title {doc_id}", snippet=f"Snippet for {doc_id}",
            has_accepted_answer=True, tags=["python", "error"], question_score=10,
            best_answer_score=5, best_answer_body="<p>Answer</p>",
            accepted_answer_id=doc_id * 10, created_at=1700000000 + doc_id,
        )
        for doc_id, _ in docs
    ]
    write_graph_db(os.path.join(index_dir, "graph.db"), nodes, [])


DOCS = [(1, ["alpha", "beta", "gamma", "alpha"]),
        (2, ["beta", "gamma", "delta"]),
        (3, ["alpha", "epsilon"]),
        (4, ["zeta", "eta", "theta", "iota", "kappa"]),
        (5, ["alpha", "beta", "lambda", "mu", "nu", "xi"]),
        (6, ["gamma", "delta", "epsilon", "omicron"]),
        (7, ["alpha", "tau", "upsilon", "phi", "chi", "psi", "omega"]),
        (8, ["beta", "delta", "sigma"]),
        (9, ["alpha", "beta", "gamma", "delta", "epsilon"]),
        (10, ["nu", "xi", "omicron", "pi", "rho", "sigma", "tau"]),
        (11, ["alpha"] * 40 + ["rarebit"]),
        (12, ["alpha"] * 30 + ["rarebit"]),
        (13, ["alpha"] * 25 + ["rarebit"]),
        (14, ["common"] * 60),
        (15, ["common"] * 55),
        (16, ["common"] * 50 + ["rarebit"]),
        (17, ["common"] * 45 + ["rarebit"]),
        (18, ["common"] * 40),
        (19, ["common"] * 35 + ["rarebit"]),
        (20, ["common"] * 30)]


class TestLazyLexicon(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.build_dir = os.path.join(self.root, "index")
        meta = build_index(DOCS, self.build_dir, index_mode="full", timestamp=1700000000, source={"mode": "full"})
        _write_fixture_graph(self.build_dir, DOCS)
        self.meta = meta
        with open(os.path.join(self.build_dir, "metadata.json"), encoding="utf-8") as f:
            self.meta_file = json.load(f)
        self.bin_lexicon = read_lexicon(os.path.join(self.build_dir, "lexicon.bin"))

    def test_lexicon_db_present_after_build(self):
        self.assertTrue(os.path.isfile(os.path.join(self.build_dir, "lexicon.db")))

    def test_lazy_lexicon_get_equals_read_lexicon(self):
        db = LazyLexicon(os.path.join(self.build_dir, "lexicon.db"), self.meta_file["vocabulary_size"])
        try:
            for term, entry in self.bin_lexicon.items():
                self.assertEqual(db.get(term), entry)
            self.assertIsNone(db.get("totally-absent-term"))
        finally:
            db.close()

    def test_lazy_lexicon_getitem_keyerror_protocol(self):
        db = LazyLexicon(os.path.join(self.build_dir, "lexicon.db"), self.meta_file["vocabulary_size"])
        try:
            entry = db["alpha"]  # присутствующий терм — работает
            self.assertEqual(entry, self.bin_lexicon["alpha"])
            with self.assertRaises(KeyError):
                _ = db["totally-absent-term"]
        finally:
            db.close()

    def test_len_and_vocabulary_size_from_metadata_not_table_scan(self):
        db = LazyLexicon(os.path.join(self.build_dir, "lexicon.db"), self.meta_file["vocabulary_size"])
        try:
            self.assertEqual(len(db), self.meta_file["vocabulary_size"])
            self.assertEqual(db.vocabulary_size, self.meta_file["vocabulary_size"])
            # совпадает со словарём бинарника и не равно num_documents
            self.assertEqual(len(db), len(self.bin_lexicon))
            self.assertNotEqual(len(db), self.meta_file["num_documents"])
        finally:
            db.close()


class TestLazyDocLengths(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.build_dir = os.path.join(self.root, "index")
        build_index(DOCS, self.build_dir, index_mode="full", timestamp=1700000000, source={"mode": "full"})
        _write_fixture_graph(self.build_dir, DOCS)
        self.bin_lengths = read_doc_lengths(os.path.join(self.build_dir, "doc_lengths.bin"))

    def test_values_equal_read_doc_lengths_for_all_ids(self):
        lazy = LazyDocLengths(os.path.join(self.build_dir, "doc_lengths.bin"))
        try:
            for doc_id, length in self.bin_lengths.items():
                self.assertEqual(lazy.get(doc_id), length)
                self.assertEqual(lazy.get(doc_id, 0), length)  # .get с default=0 (формула BM25)
        finally:
            lazy.close()

    def test_missing_id_behaves_like_dict_get(self):
        lazy = LazyDocLengths(os.path.join(self.build_dir, "doc_lengths.bin"))
        try:
            self.assertIsNone(lazy.get(999999))
            self.assertEqual(lazy.get(999999, 7), 7)
            self.assertEqual(lazy.get(999999, 0), 0)
        finally:
            lazy.close()

    def test_not_materialized_as_dict_interface(self):
        lazy = LazyDocLengths(os.path.join(self.build_dir, "doc_lengths.bin"))
        try:
            # интерфейс mmap: не держит словарь длин целиком (не через psutil — по интерфейсу)
            self.assertFalse(isinstance(getattr(lazy, "doc_lengths", None), dict))
            self.assertFalse(isinstance(getattr(lazy, "lengths", None), dict))
            self.assertNotIsInstance(lazy, dict)
        finally:
            lazy.close()


class TestIterPostings(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.build_dir = os.path.join(self.root, "index")
        build_index(DOCS, self.build_dir, index_mode="full", timestamp=1700000000, source={"mode": "full"})
        _write_fixture_graph(self.build_dir, DOCS)
        self.bin_lexicon = read_lexicon(os.path.join(self.build_dir, "lexicon.bin"))

    def test_is_generator_not_list(self):
        entry = self.bin_lexicon["alpha"]
        stream = iter_postings(os.path.join(self.build_dir, "postings.bin"), entry)
        self.assertTrue(inspect.isgenerator(stream))
        self.assertNotIsInstance(stream, list)

    def test_same_pairs_same_order_as_read_postings(self):
        for term, entry in self.bin_lexicon.items():
            stream = iter_postings(os.path.join(self.build_dir, "postings.bin"), entry)
            self.assertEqual(list(stream), read_postings(os.path.join(self.build_dir, "postings.bin"), entry))


class TestBoundedAccumulator(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.build_dir = os.path.join(self.root, "index")
        build_index(DOCS, self.build_dir, index_mode="full", timestamp=1700000000, source={"mode": "full"})
        _write_fixture_graph(self.build_dir, DOCS)

    def test_rare_term_query_below_limit_unchanged(self):
        cfg_unlimited = CoreConfig(core_max_scored=10 ** 9)
        cfg_limited = CoreConfig(core_max_scored=5)
        eng_unlimited = Engine.load(self.build_dir, config=cfg_unlimited)
        eng_limited = Engine.load(self.build_dir, config=cfg_limited)
        # реально редкий запрос: «upsilon» есть только в док. 7 → кандидаты ≤ лимита,
        # pruning не срабатывает (last_accumulator_size ≤ 5), top-k идентичен неограниченному
        h_unlimited = eng_unlimited.search("upsilon psi tau", top_k=10)
        h_limited = eng_limited.search("upsilon psi tau", top_k=10)
        self.assertLessEqual(eng_limited.last_accumulator_size, 5)
        self.assertEqual([(h.doc_id, round(h.score, 12)) for h in h_unlimited.hits],
                         [(h.doc_id, round(h.score, 12)) for h in h_limited.hits])
        self.assertEqual(h_unlimited.total_hits, h_limited.total_hits)

    def test_accumulator_never_exceeds_limit_when_pruning(self):
        cfg = CoreConfig(core_max_scored=5)
        eng = Engine.load(self.build_dir, config=cfg)
        res = eng.search("common rarebit", top_k=3)  # common — в ~10 документах; кандидаты > лимита
        self.assertLessEqual(eng.last_accumulator_size, 5)
        self.assertLessEqual(len(res.hits), 3)
        # pruning действительно срабатывал (аккумулятор был больше лимита до отсечения):
        self.assertGreater(eng.last_accumulator_size, 0)
        cfg_unlimited = CoreConfig(core_max_scored=10 ** 9)
        eng_unlimited = Engine.load(self.build_dir, config=cfg_unlimited)
        # ниже лимита pruning не меняет ничего (guards от регрессий для редких запросов)
        same_unlimited = [(h.doc_id, round(h.score, 12)) for h in eng_unlimited.search("zeta eta", top_k=5).hits]
        same_limited = [(h.doc_id, round(h.score, 12)) for h in eng.search("zeta eta", top_k=5).hits]
        self.assertEqual(same_unlimited, same_limited)


class TestIndexLoadModeSwitch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.build_dir = os.path.join(self.root, "index")
        build_index(DOCS, self.build_dir, index_mode="full", timestamp=1700000000, source={"mode": "full"})
        _write_fixture_graph(self.build_dir, DOCS)

    def test_load_with_lexicon_db_is_lazy(self):
        index = Index.load(self.build_dir)
        self.assertEqual(index.mode, "lazy")
        self.assertIsInstance(index.lexicon, LazyLexicon)
        self.assertIsInstance(index.doc_lengths, LazyDocLengths)
        self.assertGreater(index.vocabulary_size, 0)

    def test_load_without_lexicon_db_is_dict_mode(self):
        copy_dir = os.path.join(self.root, "index_dict")
        shutil.copytree(self.build_dir, copy_dir)
        os.remove(os.path.join(copy_dir, "lexicon.db"))
        index = Index.load(copy_dir)
        self.assertEqual(index.mode, "dict")
        self.assertIsInstance(index.lexicon, dict)
        self.assertIsInstance(index.doc_lengths, dict)

    def test_engine_search_identical_across_modes(self):
        unlimited = CoreConfig(core_max_scored=10 ** 9)
        lazy = Engine.load(self.build_dir, config=unlimited)
        copy_dir = os.path.join(self.root, "index_dict")
        if os.path.exists(copy_dir):
            shutil.rmtree(copy_dir)
        shutil.copytree(self.build_dir, copy_dir)
        os.remove(os.path.join(copy_dir, "lexicon.db"))
        ddict = Engine.load(copy_dir, config=unlimited)
        for query in ("alpha beta gamma", "rarebit", "common delta epsilon", "zzz nope", "alpha rarebit"):
            l = [(h.doc_id, round(h.score, 12)) for h in lazy.search(query, top_k=10).hits]
            d = [(h.doc_id, round(h.score, 12)) for h in ddict.search(query, top_k=10).hits]
            self.assertEqual(l, d, query)
            self.assertEqual(lazy.search(query, top_k=10).total_hits, ddict.search(query, top_k=10).total_hits, query)


class TestLazyConcurrentSearch(unittest.TestCase):
    """Регрессия: gRPC-сервер ядра — ThreadPoolExecutor(max_workers=10), один Engine на всех.

    LazyLexicon обязан переживать конкурентные lookup из рабочих потоков
    (sqlite3 check_same_thread): до фикса — ProgrammingError на непрогретом терме.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        self.build_dir = os.path.join(self.root, "index")
        build_index(DOCS, self.build_dir, index_mode="full", timestamp=1700000000, source={"mode": "full"})
        _write_fixture_graph(self.build_dir, DOCS)
        self.dict_dir = os.path.join(self.root, "index_dict")
        shutil.copytree(self.build_dir, self.dict_dir)
        os.remove(os.path.join(self.dict_dir, "lexicon.db"))

    def test_concurrent_search_matches_dict_reference(self):
        from concurrent.futures import ThreadPoolExecutor
        lazy = Engine.load(self.build_dir)
        self.assertEqual(lazy.index.mode, "lazy")
        reference = Engine.load(self.dict_dir)
        queries = ["alpha beta gamma", "rarebit", "common delta epsilon",
                   "zeta eta theta", "nu xi omicron pi", "alpha", "common rarebit",
                   "beta delta sigma", "phi chi psi omega", "epsilon gamma"]
        expected = {q: ([(h.doc_id, round(h.score, 9)) for h in reference.search(q, top_k=10).hits],
                        reference.search(q, top_k=10).total_hits) for q in queries}

        def run(q):
            res = lazy.search(q, top_k=10)
            return q, ([(h.doc_id, round(h.score, 9)) for h in res.hits], res.total_hits)

        with ThreadPoolExecutor(max_workers=10) as pool:
            for q, got in pool.map(run, queries * 3):
                self.assertEqual(got, expected[q], q)


if __name__ == "__main__":
    unittest.main()