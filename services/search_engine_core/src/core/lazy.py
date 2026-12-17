"""Ленивые структуры индекса (docs/Tech/03-data.md п. 1.4, T7): словарь и длины читаются порциями,
постинги — потоком.

- ``LazyLexicon`` — SQLite sidecar ``lexicon.db`` read-only (``file:...?mode=ro``), точечный lookup
  по терму; ``len()``/``vocabulary_size`` берут число из ``metadata["vocabulary_size"]`` (без
  сканирования таблицы — таблица счётчика не хранит). Опциональный LRU-кэш горячих термов ≤ 10000
  (по умолчанию включён; не обязателен по спеке, оставлен для горячих запросов).
- ``LazyDocLengths`` — mmap по ``doc_lengths.bin`` + bisect по записям ``<II`` (8 байт; файл уже
  отсортован по ``doc_id`` — ``_write_doc_lengths``/``write_doc_lengths_shard`` пишут sorted).
  Отсутствующий ``doc_id`` → поведение ``dict.get`` (0 для формулы BM25). Файл целиком в RAM не
  грузится (проверка по интерфейсу, не psutil — T6).
- ``iter_postings`` — потоковый varint-декод постингов терма без материализации списка
  (переиспользует ``decode_varint`` из index_format). Совместим по парам/порядку с ``read_postings``
  (T6); ``read_postings`` остаётся в index_format для обратной совместимости.

Только стандартная библиотека (ADR-008). Готовых поисковых библиотек нет (ADR-001).
"""
import bisect
import mmap
import os
import sqlite3
import struct
import threading
from collections import OrderedDict
from typing import Dict, Iterator, List, Optional, Tuple

from indexer.index_format import DOC_LENGTHS_HEADER, DOC_LENGTHS_MAGIC, FORMAT_VERSION, LexiconEntry, decode_varint

_RECORD = struct.Struct("<II")
_MAX_HOT_CACHE = 10000
_MISSING = object()


class LazyLexicon:
    """SQLite-словарь sidecar ``lexicon.db`` с точечным lookup по терму (п. 1.4, T7).

    ``len()``/``vocabulary_size`` берутся из метаданных (не из таблицы — таблица счётчик не хранит).
    Потокобезопасен: gRPC-сервер ядра работает в пуле потоков (один Engine на всех), поэтому
    соединение открывается с ``check_same_thread=False``, а lookup и LRU-кэш защищены локом.
    ``close()`` закрывает соединение.
    """

    def __init__(self, db_path: str, vocabulary_size: int, hot_cache_max: int = _MAX_HOT_CACHE) -> None:
        if not os.path.isfile(db_path):
            raise FileNotFoundError(f"lexicon.db не найден: {db_path}")
        if vocabulary_size < 0:
            raise ValueError("vocabulary_size должен быть >= 0")
        self._db_path = db_path
        self._vocabulary_size = vocabulary_size
        self._hot_cache_max = max(0, hot_cache_max)
        self._conn = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True,
                                     check_same_thread=False)
        self._lock = threading.Lock()
        self._hot_cache: "OrderedDict[str, Optional[LexiconEntry]]" = OrderedDict()

    def get(self, term: str, default=None) -> Optional[LexiconEntry]:
        with self._lock:
            cached = self._hot_cache.get(term, _MISSING)
            if cached is not _MISSING:
                if self._hot_cache_max:
                    self._hot_cache.move_to_end(term)
                return cached
            row = self._conn.execute("SELECT df, offset, length FROM lexicon WHERE term = ?", (term,)).fetchone()
            entry = LexiconEntry(*row) if row is not None else default
            if self._hot_cache_max:
                self._hot_cache[term] = entry
                if len(self._hot_cache) > self._hot_cache_max:
                    self._hot_cache.popitem(last=False)
            return entry

    def __getitem__(self, term: str) -> LexiconEntry:
        entry = self.get(term)
        if entry is None:
            raise KeyError(term)
        return entry

    def __len__(self) -> int:
        return self._vocabulary_size

    @property
    def vocabulary_size(self) -> int:
        return self._vocabulary_size

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __del__(self):
        self.close()


class LazyDocLengths:
    """mmap + bisect по ``doc_lengths.bin`` (п. 1.4, T7).

    Записи ``<doc_id, length>`` по 8 байт, файл отсортован по doc_id (п. 1.1, T3:
    ``_write_doc_lengths``/``write_doc_lengths_shard`` пишут sorted). ``get(id)``
    ведёт себя как ``dict.get``; ``len()`` — N из заголовка. Файл целиком в RAM не грузится
    (mmap — отображение страниц по требованию ОС; проверка T6 — по интерфейсу, не psutil).
    """

    def __init__(self, path: str) -> None:
        if not os.path.isfile(path):
            raise FileNotFoundError(f"doc_lengths.bin не найден: {path}")
        self._path = path
        size = os.path.getsize(path)
        if size < DOC_LENGTHS_HEADER.size:
            raise ValueError("doc_lengths.bin: файл короче заголовка")
        with open(path, "rb") as f:
            header = f.read(DOC_LENGTHS_HEADER.size)
        magic, version, n = DOC_LENGTHS_HEADER.unpack(header)
        if magic != DOC_LENGTHS_MAGIC or version != FORMAT_VERSION:
            raise ValueError("doc_lengths.bin: неверная сигнатура/версия формата")
        if size != DOC_LENGTHS_HEADER.size + n * _RECORD.size:
            raise ValueError("doc_lengths.bin: размер файла не соответствует N")
        self._count = n
        self._file = open(path, "rb")
        self._map = mmap.mmap(self._file.fileno(), 0, access=mmap.ACCESS_READ)

    def _record_at(self, index: int) -> Tuple[int, int]:
        return _RECORD.unpack_from(self._map, DOC_LENGTHS_HEADER.size + index * _RECORD.size)

    def get(self, doc_id: int, default=None) -> Optional[int]:
        """Бинарный поиск по отсортированному массиву записей; отсутствует → default (dict.get)."""
        if self._count == 0:
            return default
        lo, hi = 0, self._count - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            mid_id, length = self._record_at(mid)
            if mid_id == doc_id:
                return length
            if mid_id < doc_id:
                lo = mid + 1
            else:
                hi = mid - 1
        return default

    def __len__(self) -> int:
        return self._count

    def close(self) -> None:
        try:
            if self._map is not None:
                self._map.close()
        except Exception:
            pass
        try:
            if self._file is not None:
                self._file.close()
        except Exception:
            pass
        self._map = None
        self._file = None

    def __del__(self):
        self.close()