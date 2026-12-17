"""Интеграционный тест режима `full`: `python -m indexer full` на синтетическом мини-дампе
(K=4, ~40 постов, docs/Tech/03-data.md п. 4.6, T5 — волна B).

Проверяет: публикация индекса (metadata.json последним маркером), эталонный BM25 по файлам
индекса совпадает с ожидаемым top-k (тот же расчёт, что в test_indexer_e2e.py — без ядра),
граф: узлы = валидные треды, рёбра только между валидными; повторный запуск с готовым
build_state.json не пересобирает (return code 0, байты индекса не меняются).

Запуск: ``python -m indexer full`` как отдельный процесс (`make index-full` в контейнере —
тот же код пути).
"""
import json
import math
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
SRC = os.path.join(REPO_ROOT, "services", "search_engine_indexer", "src")
K1, B = 1.2, 0.75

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


def run_full_cli(env_extra, cwd):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL", "SYSTEMROOT")}
    env["PYTHONPATH"] = SRC
    env.update(env_extra)
    return subprocess.run([sys.executable, "-m", "indexer", "full"], env=env, cwd=cwd,
                          capture_output=True, text=True, timeout=300)


def _read(directory, name):
    with open(os.path.join(directory, name), "rb") as f:
        return f.read()


def bm25_search(index_dir, query, k=10):
    """Эталонный BM25 (та же формула, что test_indexer_e2e.py) — без ядра и gRPC."""
    from indexer.index_format import read_doc_lengths, read_lexicon, read_postings
    from indexer.tokenizer import tokenize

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


class TestFullCliEndToEnd(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name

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

    def test_full_cli_publishes_index_bm25_matches_reference_graph_valid(self):
        write_dump(self.root, self._posts(), [_link(1, 10, 20), _link(2, 20, 999)])
        index_dir = os.path.join(self.root, "index")
        env = {"RAW_DATA_PATH": os.path.join(self.root, "raw"), "INDEX_OUTPUT_PATH": index_dir,
               "SHARD_COUNT": "4", "FULL_WORKERS": "1", "SPIMI_BLOCK_POSTINGS": "3",
               "SAMPLE_MIN_SCORE": "1", "SAMPLE_DENOM": "100", "GRAPH_MAX_NEIGHBORS": "20",
               "SEVENZIP_BIN": "7zz", "CORPUS_PATH": os.path.join(self.root, "documents.jsonl")}
        result = run_full_cli(env, self.root)
        self.assertEqual(result.returncode, 0, result.stderr)

        self.assertTrue(os.path.isfile(os.path.join(index_dir, "metadata.json")))
        self.assertTrue(os.path.isfile(os.path.join(index_dir, "lexicon.db")))
        self.assertTrue(os.path.isfile(os.path.join(index_dir, "graph.db")))
        self.assertTrue(os.path.isfile(os.path.join(index_dir, "full_manifest.json")))
        with open(os.path.join(index_dir, "metadata.json"), encoding="utf-8") as f:
            meta = json.load(f)
        self.assertEqual(meta["index_mode"], "full")
        self.assertEqual(meta["num_documents"], 10)

        hits = bm25_search(index_dir, "body 30")
        self.assertEqual(hits[0][0], 30)
        hits_q = bm25_search(index_dir, "answer 70 body 70")
        self.assertEqual(hits_q[0][0], 70)
        self.assertEqual(bm25_search(index_dir, "totally absent term"), [])

        conn = sqlite3.connect(os.path.join(index_dir, "graph.db"))
        try:
            nodes = {r[0] for r in conn.execute("SELECT doc_id FROM thread_nodes").fetchall()}
            edges = conn.execute("SELECT source_doc_id, target_doc_id FROM thread_links").fetchall()
        finally:
            conn.close()
        self.assertEqual(nodes, {10, 20, 30, 40, 50, 60, 70, 80, 90, 100})
        self.assertEqual(edges, [(10, 20)])
        self.assertIn("build_state.json", os.listdir(index_dir))

        # повторный запуск с готовым build_state не пересобирает: возврат 0, байты те же
        def snapshot(index_dir):
            return {name: _read(index_dir, name)
                    for name in os.listdir(index_dir) if name != ".building"}

        before = snapshot(index_dir)
        repeat = run_full_cli(env, self.root)
        self.assertEqual(repeat.returncode, 0, repeat.stderr)
        self.assertEqual(before, snapshot(index_dir))

    def test_full_cli_param_mismatch_raises(self):
        write_dump(self.root, self._posts(), [])
        index_dir = os.path.join(self.root, "index")
        env = {"RAW_DATA_PATH": os.path.join(self.root, "raw"), "INDEX_OUTPUT_PATH": index_dir,
               "SHARD_COUNT": "4", "FULL_WORKERS": "1", "SPIMI_BLOCK_POSTINGS": "1000000",
               "SAMPLE_MIN_SCORE": "1", "SEVENZIP_BIN": "7zz",
               "CORPUS_PATH": os.path.join(self.root, "documents.jsonl")}
        first = run_full_cli(env, self.root)
        self.assertEqual(first.returncode, 0, first.stderr)
        bad = dict(env, SHARD_COUNT="8")
        second = run_full_cli(bad, self.root)
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("не совпадают", second.stderr)


if __name__ == "__main__":
    unittest.main()