# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""File hashing and hash cache.

Hashing
-------
``make_hasher(algo)``   — instantiate a fresh hasher; supports xxhash and stdlib hashlib
``hash_file(path, algo)`` — hash one file in chunked reads; returns hex digest or
                            ``\\x00ERR:…`` sentinel on I/O failure
``_hash_one``           — cache-aware single-file hash used by the parallel pipeline
``_hash_parallel``      — fan out hashing across a thread pool, returns per-side digests
``_hash_and_update``    — drive the parallel pipeline and flip IDENTICAL→DIFFERENT on mismatch

Cache
-----
``HashCache``  — CSV-backed digest store keyed on (path, size, mtime).
                 Accepts a ``writable`` flag to record new digests for later
                 flush via ``save_updates()``.  Tries several mtime string
                 formats on lookup to tolerate float precision differences.
                 ``verify_integrity()`` detects external modification since load.
"""
from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import hashlib
from pathlib import Path

import polars as pl

from dirrift.model import DEFAULT_CSV_SEP, ScannedFile, FileEntry, FileStatus, Side
from dirrift.utils import dbg


def make_hasher(algo: str):
    """Instantiate a fresh hasher for *algo*.  Raises on missing dependency."""
    if algo.startswith('xxh'):
        import xxhash
        return getattr(xxhash, algo)()
    return hashlib.new(algo)


def load_cache(cache_path: Path | None, cache_sep: str,
               cache_root: Path | None = None,
               writable: bool = False) -> HashCache | None:
    """Load hash cache from CSV if ``--cache`` was provided."""
    if cache_path is None:
        return None
    if not cache_path.is_file():
        sys.exit(f'error: cache file not found: {cache_path}')
    return HashCache(cache_path, cache_sep, cache_root=cache_root, writable=writable)


def hash_file(path: Path, algo: str, chunk: int = 1 << 20) -> str:
    """Hash *path* in *chunk*-byte reads.  Returns hex digest or ``\\x00ERR:…`` sentinel."""
    h = make_hasher(algo)
    try:
        with open(path, 'rb') as fh:
            while buf := fh.read(chunk):
                h.update(buf)
        return h.hexdigest()
    except OSError as e:
        return f'\x00ERR:{e}'


def _hash_one(sf: ScannedFile, algo: str, chunk: int, cache: HashCache | None) -> str:
    """Hash one file, checking *cache* first and recording misses."""
    if cache:
        hit = cache.get(sf.path, sf.size, sf.mtime_ns)
        if hit is not None:
            return hit
    digest = hash_file(sf.path, algo, chunk)
    if cache and not digest.startswith('\x00'):
        cache.record(sf.path, digest, sf.size, sf.mtime_ns)
    return digest


def _hash_parallel(to_hash: list[tuple[Side, str, ScannedFile]], algo: str, workers: int, chunk: int,
                   cache: HashCache | None, progress_cb: Callable[[int, int, str], None] | None,
                   cancel: threading.Event | None = None) -> dict[Side, dict[str, str]]:
    """Hash files in parallel.  Returns ``{Side.LEFT: {rel: digest}, Side.RIGHT: {…}}``."""
    total, done, lock = len(to_hash), [0], threading.Lock()
    sides: dict[Side, dict[str, str]] = {Side.LEFT: {}, Side.RIGHT: {}}

    def _task(args: tuple[Side, str, ScannedFile]) -> tuple[Side, str, str]:
        if cancel and cancel.is_set():
            return args[0], args[1], '\x00CANCELLED'
        side, rel, sf = args
        digest = _hash_one(sf, algo, chunk, cache)
        with lock:
            done[0] += 1
            n = done[0]
        if progress_cb:
            progress_cb(n, total, rel)
        return side, rel, digest

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for side, rel, digest in pool.map(_task, to_hash):
            sides[side][rel] = digest
    return sides


def _hash_and_update(entries: dict[str, FileEntry], to_hash: list[tuple[Side, str, ScannedFile]],
                     algo: str, workers: int, chunk: int, cache: HashCache | None,
                     progress_cb: Callable[[int, int, str], None] | None,
                     cancel: threading.Event | None = None) -> None:
    """Hash queued files in parallel; flip IDENTICAL → DIFFERENT on mismatch."""
    sides = _hash_parallel(to_hash, algo, workers, chunk, cache, progress_cb, cancel)
    for rel, left_digest in sides[Side.LEFT].items():
        right_digest = sides[Side.RIGHT].get(rel, '')
        entries[rel].status = FileStatus.IDENTICAL if left_digest == right_digest else FileStatus.DIFFERENT


class HashCache:
    """Cache of file hashes loaded from CSV.

    The CSV must contain at least: file, hash, size_bytes, mtime.

    A cached hash is returned only when path, size AND mtime match.
    Set ``writable=True`` to record newly computed hashes for later flush
    via ``save_updates()``.

    ⚠ The caller must ensure the cache was built with the same hash algorithm
    that is passed via ``--hash``.
    """

    def __init__(self, csv_path: Path | None, sep: str = DEFAULT_CSV_SEP, *,
                 cache_root: Path | None = None, writable: bool = False) -> None:
        self._path = csv_path
        self._sep = sep
        self._cache_root = cache_root
        self._writable = writable

        self._map: dict[tuple[str, int, str], str] = {}
        self._columns: list[str] = []
        self.hits = 0
        self.misses = 0

        self._new_entries: list[dict[str, str]] = []
        self._new_lock = threading.Lock()
        self._original_size = 0
        self._original_mtime_ns = 0
        if csv_path and csv_path.exists():
            st = csv_path.stat()
            self._original_size = st.st_size
            self._original_mtime_ns = st.st_mtime_ns
            self._load(csv_path, sep)

    def _load(self, path: Path, sep: str) -> None:
        df = pl.read_csv(str(path), separator=sep, truncate_ragged_lines=True,
                         schema_overrides={
                             'FS_name': pl.Utf8, 'hash': pl.Utf8, 'size_bytes': pl.Int64,
                             'mtime': pl.Utf8, 'atime': pl.Utf8, 'owner': pl.Utf8, 'file': pl.Utf8,
                         })
        self._columns = list(df.columns)          # remember full header for updates
        df = df.select(['file', 'hash', 'size_bytes', 'mtime'])

        nulls = df['file'].null_count()
        if nulls:
            dbg(f'HashCache: {nulls} truncated line(s) (semicolon in path)')

        files  = df['file'].to_list()
        sizes  = df['size_bytes'].to_list()
        mtimes = df['mtime'].to_list()
        hashes = df['hash'].to_list()

        if self._cache_root:
            root = str(self._cache_root).rstrip('/')
            files = [f'{root}/{f.lstrip("/")}' for f in files]

        self._map = {(f, s, m): h for f, s, m, h in zip(files, sizes, mtimes, hashes)}

        # diagnostic: print one cache key so path format is immediately visible
        if self._map:
            sample = next(iter(self._map))
            dbg(f'HashCache: {len(self._map):,} entries  sample key: {sample}')
            dbg(f'HashCache key types: {type(sample[0]).__name__}, '
                f'{type(sample[1]).__name__}, {type(sample[2]).__name__}')

    # ── lookup ────────────────────────────────────────────────────────────
    def get(self, path: Path, size: int, mtime_ns: int) -> str | None:
        """Return cached digest or None.  Tries several mtime string formats."""
        p = str(path)
        ts = mtime_ns / 1_000_000_000  # ns → float seconds → "1716976111.0"
        for mtm in (str(ts), f'{ts:.1f}', str(int(ts))):
            hit = self._map.get((p, size, mtm))
            if hit is not None:
                self.hits += 1
                return hit
        self.misses += 1
        return None

    # ── write-back ────────────────────────────────────────────────────────
    def verify_integrity(self) -> str | None:
        """Check if cache file was modified externally since we loaded it.

        Returns error message string, or None if OK.
        """
        if not self._path or not self._path.exists():
            return None
        try:
            st = self._path.stat()
            if st.st_size != self._original_size:
                return f'size changed: {self._original_size} → {st.st_size}'
            if st.st_mtime_ns != self._original_mtime_ns:
                return 'mtime changed'
        except OSError as exc:
            return f'stat failed: {exc}'
        return None

    def record(self, path: Path, digest: str, size: int, mtime_ns: int) -> None:
        """Store a freshly computed hash for later ``save_updates()``."""
        if not self._writable:
            return
        ts = mtime_ns / 1_000_000_000
        mt = f'{ts:.1f}'
        self._map[(str(path), size, mt)] = digest  # immediate availability
        entry = {c: '' for c in self._columns}
        entry.update({'file': str(path), 'hash': digest, 'size_bytes': str(size), 'mtime': mt})
        with self._new_lock:
            self._new_entries.append(entry)

    def save_updates(self, csv_path: Path, sep: str | None = None) -> int:
        """Append recorded entries to *csv_path*.  Returns count written."""
        sep = sep or self._sep
        with self._new_lock:
            pending = list(self._new_entries)
            self._new_entries.clear()
        if not pending:
            return 0
        with open(csv_path, 'a') as fh:
            for entry in pending:
                fh.write(sep.join(entry.get(c, '') for c in self._columns) + '\n')
        return len(pending)

    def __len__(self) -> int:
        return len(self._map)

    def __bool__(self) -> bool:
        return bool(self._map)
