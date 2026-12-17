"""Unit-тесты режима `full` (docs/Tech/03-data.md, п. 4.6; handoff/full-index-lazy-core, T2-T5).

Красные до реализации T3-T5 (функций `in_shard`, `accumulate_blocks`, `finalize_index`,
`run_full`, `merge_shard_graphs` ещё нет) — ожидаемое состояние T2; после T3-T5 все зелёные.
Имена зафиксированы здесь и согласованы с tasks.md (T3: `accumulate_blocks`/`finalize_index`;
T4: `run_full`, `build_shard`, `in_shard` из sampler; T5: `merge_shard_graphs`).

Фикстуры — синтетический XML-дамп во временном каталоге (BOM, CRLF, отступ 2 пробела,
сущности — по образцу tests/unit/test_sampler.py): ~40 постов, K=4.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
SRC = os.path.join(REPO_ROOT, "services", "search_engine_indexer", "src")
sys.path.insert(0, SRC)

from indexer.index_format import read_doc_lengths, read_lexicon, read_postings  # noqa: E402
from indexer.sampler import build_threads, in_shard, parse_row, thread_hash  # noqa: E402
from indexer.spimi import INDEX_FILES, accumulate_blocks, build_index, finalize_index  # noqa: E402
from indexer.full import run_full  # noqa: E402

# Побайтово сравниваемые файлы индекса (lexicon.db исключён из побайтного детерминизма — п. 1.3).
BIN_FILES = ("lexicon.bin", "postings.bin", "doc_lengths.bin")

BOM = "\ufeff"


def _row(**attrs):
    body = " ".join(f'{k}="{v}"' for k, v in attrs.items())
    return f"  <row {body} />"


def _question(qid, accepted=None, score=5, title="Title", body="Body", tags="&lt;python&gt;",
              created="2010-01-01T00:00:00.000"):
    return _row(Id=qid, PostTypeId="1", CreationDate=created, Score=score,
                AcceptedAnswerId=accepted or "", Body=body, Title=title, Tags=tags)


def _answer(aid, parent, score=3, body="Answer", created="2010-01-02T00:00:00.000"):
    return _row(Id=aid, PostTypeId="2", ParentId=parent, CreationDate=created, Score=score, Body=body)


def _link(row_id, post_id, related, link_type=1):
    return f'  <row Id="{row_id}" PostId="{post_id}" RelatedPostId="{related}" LinkTypeId="{link_type}" />'


def write_dump(root, posts, links):
    """Синтетический дамп: Posts.xml/PostLinks.xml/Tags.xml (BOM+CRLF+отступ 2 пробела)."""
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
    return raw


def _parse_rows(raw_dir):
    with open(os.path.join(raw_dir, "Posts.xml"), "rb") as f:
        text = f.read().decode("utf-8")
    return [r for r in (parse_row(line) for line in text.splitlines()) if r]


def _threads_from_dump(raw_dir, min_score=1):
    return build_threads(_parse_rows(raw_dir), min_score)


def _token_docs(threads):
    from indexer.pipeline import document_text
    from indexer.tokenizer import tokenize
    return [(t.doc_id, tokenize(document_text(t))) for t in threads]


def build_config(root, index_dir, shard_count=4, full_workers=1, sample_min_score=1, spimi=10**9):
    from indexer.config import Config
    return Config(
        raw_data_path=os.path.join(root, "raw"),
        index_output_path=index_dir,
        so_dump_archive=None,
        corpus_path=os.path.join(root, "documents.jsonl"),
        sample_denom=100, sample_residue=0, sample_min_score=sample_min_score,
        graph_max_neighbors=20, spimi_block_postings=spimi, sevenzip_bin="7zz",
        shard_count=shard_count, full_workers=full_workers,
    )


def _read(directory, name):
    with open(os.path.join(directory, name), "rb") as f:
        return f.read()


class TestShardSelection(unittest.TestCase):
    """T2: шардовый отбор — чистая функция из sampler (зелёная сразу, имя зафиксировано)."""

    def test_in_shard_matches_thread_hash_formula(self):
        for k in (4, 8, 64):
            for r in range(k):
                for doc_id in range(1, 500):
                    self.assertEqual(in_shard(doc_id, k, r), thread_hash(doc_id) % k == r)

    def test_shards_partition_valid_threads(self):
        d = tempfile.mkdtemp()
        try:
            posts = [_question(10, accepted=11), _answer(11, 10),
                     _question(20, accepted=21, score=2), _answer(21, 20),
                     _question(30, accepted=31), _answer(31, 30),
                     _question(40, accepted=41), _answer(41, 40),
                     _question(50, accepted=51), _answer(51, 50)]
            write_dump(d, posts, [])
            threads = _threads_from_dump(os.path.join(d, "raw"))
        finally:
            import shutil
            shutil.rmtree(d, ignore_errors=True)
        k = 4
        buckets = [set() for _ in range(k)]
        for t in threads:
            buckets[thread_hash(t.doc_id) % k].add(t.doc_id)
        self.assertEqual(len(threads), sum(len(b) for b in buckets))
        all_ids = set()
        for b in buckets:
            self.assertFalse(all_ids & b)
            all_ids |= b
        self.assertEqual(all_ids, {t.doc_id for t in threads})


class TestSpimiRefactor(unittest.TestCase):
    """T3: accumulate_blocks + finalize_index ≡ build_index; lexicon.db ≡ lexicon.bin."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name

    def _dir(self, name):
        return os.path.join(self.root, name)

    def _docs(self):
        return [(10, ["error", "null", "pointer", "error"]), (20, ["null", "exception"]),
                (30, ["error"])]

    def test_accumulate_blocks_finalize_equals_build_index_bytes(self):
        docs = self._docs()
        reference = self._dir("ref")
        build_index(docs, reference, index_mode="full", timestamp=1700000000,
                    source={"mode": "full"}, block_postings=1)

        building = os.path.join(self.root, ".building")
        os.makedirs(building)
        lengths, runs = accumulate_blocks(docs, building, block_postings=1, prefix="s0_")
        self.assertTrue(os.path.isfile(os.path.join(building, "block_s0_000000.run")))
        meta = finalize_index(runs, lengths, building, index_mode="full", timestamp=1700000000,
                              source={"mode": "full"})
        self.assertEqual(meta["num_documents"], 3)
        self.assertEqual(meta["index_mode"], "full")
        for name in BIN_FILES:
            self.assertEqual(_read(reference, name), _read(building, name), name)
        self.assertTrue(os.path.isfile(os.path.join(building, "lexicon.db")))

    def test_lexicon_db_logically_equals_lexicon_bin(self):
        docs = [(1, ["a", "b", "a"]), (2, ["b", "c"])]
        d = self._dir("db")
        build_index(docs, d, index_mode="full", timestamp=0, source={})
        lex = read_lexicon(os.path.join(d, "lexicon.bin"))
        conn = sqlite3.connect(os.path.join(d, "lexicon.db"))
        try:
            rows = conn.execute("SELECT term, df, offset, length FROM lexicon ORDER BY term").fetchall()
        finally:
            conn.close()
        self.assertEqual([tuple(r) for r in rows],
                         [(t, e.df, e.offset, e.length) for t, e in lex.items()])

    def test_accumulate_blocks_returns_lengths_and_runs(self):
        building = os.path.join(self.root, ".building")
        os.makedirs(building)
        docs = [(5, ["x", "x"]), (3, ["x"])]
        lengths, runs = accumulate_blocks(docs, building, block_postings=10, prefix="")
        self.assertEqual(lengths, {5: 2, 3: 1})
        self.assertEqual(len(runs), 1)
        self.assertTrue(os.path.basename(runs[0]).startswith("block_"))


class TestFullEndToEnd(unittest.TestCase):
    """T4/T5: run_full на синтетическом дампе — публикация, эквивалентность, воркеры, возобновление."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        write_dump(self.root, self._posts(), self._links())

    def _posts(self):
        posts = []
        for qid in (10, 20, 30, 40, 50, 60, 70, 80, 90, 100):
            posts.append(_question(qid, accepted=qid + 1, score=5, title=f"Q{qid}", body=f"body {qid}"))
            posts.append(_answer(qid + 1, qid, body=f"answer {qid}"))
        posts.append(_question(11, accepted=12, score=0))
        posts.append(_answer(12, 11))
        posts.append(_question(13))
        posts.append(_answer(14, 13))
        return posts

    def _links(self):
        return [_link(1, 10, 20), _link(2, 20, 999)]

    def _run(self, index_dir, shard_count=4, full_workers=1, spimi=10**9):
        cfg = build_config(self.root, index_dir, shard_count=shard_count, full_workers=full_workers,
                           spimi=spimi)
        manifest = run_full(cfg, log=lambda *a: None, timestamp=1700000000)
        return manifest

    def test_run_full_publishes_full_index_and_manifest(self):
        index_dir = os.path.join(self.root, "index")
        manifest = self._run(index_dir)
        self.assertEqual(manifest["mode"], "full")
        self.assertEqual(manifest["shard_count"], 4)
        listing = os.listdir(index_dir)
        self.assertIn("metadata.json", listing)
        self.assertIn("lexicon.db", listing)
        self.assertIn("graph.db", listing)
        self.assertIn("full_manifest.json", listing)
        with open(os.path.join(index_dir, "metadata.json"), encoding="utf-8") as f:
            meta = json.load(f)
        self.assertEqual(meta["index_mode"], "full")
        self.assertEqual(meta["num_documents"], 10)

    def test_run_full_equals_single_process_build_index_bytes(self):
        threads = _threads_from_dump(os.path.join(self.root, "raw"), min_score=1)
        index_dir = os.path.join(self.root, "index")
        self._run(index_dir, spimi=2)
        ref = os.path.join(self.root, "ref")
        build_index(_token_docs(threads), ref, index_mode="full", timestamp=1700000000,
                    source={"mode": "full"}, block_postings=2)
        for name in BIN_FILES:
            self.assertEqual(_read(index_dir, name), _read(ref, name), name)
        lex = read_lexicon(os.path.join(ref, "lexicon.bin"))
        conn = sqlite3.connect(os.path.join(index_dir, "lexicon.db"))
        try:
            rows = conn.execute("SELECT term, df, offset, length FROM lexicon ORDER BY term").fetchall()
        finally:
            conn.close()
        self.assertEqual([tuple(r) for r in rows],
                         [(t, e.df, e.offset, e.length) for t, e in lex.items()])

    def test_run_full_empty_shard_does_not_break(self):
        # 2 треда: оба попадают в шард 0 при K=4 (thread_hash(10)%4 и thread_hash(20)%4) —
        # пустые шарды (0 блоков, 0 узлов) не должны ломать слияние/публикацию.
        d = tempfile.mkdtemp()
        try:
            write_dump(d, [_question(10, accepted=11), _answer(11, 10),
                           _question(20, accepted=21), _answer(21, 20)], [])
            cfg = build_config(d, os.path.join(d, "index"), shard_count=4, full_workers=1, spimi=2)
            run_full(cfg, log=lambda *a: None, timestamp=1700000000)
        finally:
            import shutil
            shutil.rmtree(d, ignore_errors=True)

    def test_full_workers_1_and_2_byte_equal(self):
        one = os.path.join(self.root, "index1")
        two = os.path.join(self.root, "index2")
        self._run(one, full_workers=1, spimi=3)
        self._run(two, full_workers=2, spimi=3)
        for name in BIN_FILES:
            self.assertEqual(_read(one, name), _read(two, name), name)

    def test_resume_skips_done_shards_and_param_mismatch_errors(self):
        index_dir = os.path.join(self.root, "index")
        self._run(index_dir)
        before = sorted(os.listdir(index_dir))

        # повторный запуск с готовыми шардами: не пересобирает, индекс не меняется
        self._run(index_dir)
        self.assertEqual(sorted(os.listdir(index_dir)), before)

        # несовпадение параметров (K) → ValueError, а не тихая пересборка
        with self.assertRaises(ValueError):
            self._run(index_dir, shard_count=8)

    def test_no_shard_sample_files_and_cleanup_after_publish(self):
        index_dir = os.path.join(self.root, "index")
        self._run(index_dir, spimi=2)
        self.assertFalse(os.path.exists(os.path.join(index_dir, ".building")))
        leftover = [n for n in os.listdir(index_dir)
                    if n.startswith(("block_s", "graph_shard_", "doc_lengths_shard_")) or n.endswith(".tmp")]
        self.assertEqual(leftover, [], leftover)
        self.assertIn("build_state.json", os.listdir(index_dir))

    def test_resume_without_artifacts_errors_not_empty_publish(self):
        # Регрессия: state «все шарды готовы», но артефакты сборки утрачены и индекс
        # не опубликован → ошибка, а не тихая публикация пустого индекса.
        index_dir = os.path.join(self.root, "index")
        self._run(index_dir)
        os.remove(os.path.join(index_dir, "metadata.json"))
        os.remove(os.path.join(index_dir, "full_manifest.json"))
        import shutil
        shutil.rmtree(os.path.join(index_dir, ".building"), ignore_errors=True)
        with self.assertRaises(ValueError):
            self._run(index_dir)
        self.assertFalse(os.path.exists(os.path.join(index_dir, "metadata.json")))

    def test_global_graph_nodes_and_edges_only_valid(self):
        index_dir = os.path.join(self.root, "index")
        self._run(index_dir)
        conn = sqlite3.connect(os.path.join(index_dir, "graph.db"))
        try:
            nodes = {r[0] for r in conn.execute("SELECT doc_id FROM thread_nodes").fetchall()}
            edges = conn.execute("SELECT source_doc_id, target_doc_id FROM thread_links").fetchall()
        finally:
            conn.close()
        self.assertEqual(nodes, {10, 20, 30, 40, 50, 60, 70, 80, 90, 100})
        self.assertEqual(edges, [(10, 20)])


if __name__ == "__main__":
    unittest.main()