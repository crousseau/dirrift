# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""File hashing and hash cache.

Hashing
-------
``make_hasher(algo)``     — instantiate a fresh hasher; supports xxhash and stdlib hashlib
``hash_file(path, algo)`` — hash one file in chunked reads; returns hex digest or
                            the ``ERR_PREFIX`` sentinel on I/O failure
``_hash_one``             — cache-aware single-file hash used by the parallel pipeline
``_hash_parallel``        — fan out hashing across a thread pool, returns per-side digests
``_hash_and_update``      — drive the parallel pipeline and settle each pair's status

Sentinels
---------
Digests are opaque hex strings; failures are signalled in-band with a leading
NUL so they cannot collide with a real digest.  ``_hash_and_update`` maps any
sentinel to ``FileStatus.ERROR`` — two cancelled sides must never compare equal.

Cache
-----
``HashCache`` — CSV-backed digest store.  The input format is *not* controlled
by dirrift, so columns are located by name from an alias table (rather than by
position), values are read as text and normalised, and the hash algorithm is
inferred from the column name, then from digest width, then by reproducing a
handful of digests from files still present on disk (``check_algo``).

Keys are ``(path, size)`` mapping to ``(raw ns timestamp, digest)``.  The mtime
quantum is inferred from the source column's unit and decimal precision.
"""
from __future__ import annotations

import csv
import os
import threading
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import hashlib
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Literal, Sequence, Iterable

import pyarrow as pa
import pyarrow.csv as pacsv

from dirrift.model import (CACHE_COLUMNS, DEFAULT_CSV_SEP, ScannedFile, FileEntry,
                           FileStatus, Side, HASH_ALGOS, cache_columns)
from dirrift.utils import dbg, is_hex_string, MIB, KIB, lock_exclusive, unlock
from dirrift.exceptions import DirriftError

#: in-band failure markers — a leading NUL cannot occur in a hex digest
NULL = '\x00'
ERR_PREFIX = '\x00ERR:'
CANCELLED  = '\x00CANCELLED'

MIN_CHUNK = 64 * KIB

_DIGEST_LEN_TO_ALGOS: dict[int, tuple[str, ...]] = {
    16: ('xxh64',),
    32: ('md5', 'xxh128'),  # only size ambiguity
    40: ('sha1',),
    64: ('sha256',),
}


class CacheAlgoError(DirriftError):
    pass


class CacheFormatError(DirriftError):
    pass


@dataclass(frozen=True)
class AlgoCheck:
    status: Literal['confirmed', 'mismatch', 'unverifiable', 'corrupt']
    algo:   str | None       # detected/declared algorithm, if known
    detail: str


def algos_by_digest_len(digest: str) -> tuple[str, ...]:
    """Candidate algorithms consistent with a digest's width."""
    return _DIGEST_LEN_TO_ALGOS.get(len(digest.strip()), ())


def _available_algo(algos: tuple[str, ...]) -> tuple[str, ...]:
    """Drop candidates whose hasher cannot be constructed here."""
    out = []
    for a in algos:
        try:
            make_hasher(a)
        except (ImportError, ValueError, TypeError) as exc:
            dbg(f'algo unavailable locally: {a} ({exc})')
            continue
        out.append(a)
    return tuple(out)


def _merge_overflow(fields: list[str], n_cols: int, path_idx: int, sep: str) -> list[str] | None:
    """Rejoin separator-split fragments of the final column.

    Only valid when the path is the *last* column: every earlier field keeps its
    index, so the digest is read from the right place.  Returns None if the row
    cannot be explained this way.
    """
    if path_idx != n_cols - 1 or len(fields) <= n_cols:
        return None
    return fields[:n_cols - 1] + [sep.join(fields[n_cols - 1:])]


# ── column sniffing ───────────────────────────────────────────────────────
_PATH_ALIASES  = ('path', 'file', 'filepath', 'file_path', 'filename',
                  'file_name', 'fullpath', 'full_path', 'full_filename', 'full_file_name')
_HASH_ALIASES  = ('hash', 'digest', 'checksum', 'sum',
                  'md5', 'sha1', 'sha256', 'xxh64', 'xxh128')
_SIZE_ALIASES  = ('size_bytes', 'size', 'bytes', 'filesize', 'file_size', 'length')
_MTIME_ALIASES = ('mtime_ns', 'mtime', 'mtime_s', 'modified', 'last_modified',
                  'mtime_epoch', 'modification_time')


def _find_column(columns: list[str], aliases: tuple[str, ...]) -> str | None:
    """
    First column whose normalised name matches an alias.

    Alias priority follows the order in *aliases*; the first match is returned.
    Normalisation is case-insensitive and replaces spaces with underscores.
    If no match is found, returns None.
    """
    norm = {c.strip().lower().replace(' ', '_'): c for c in columns}
    for alias in aliases:
        if alias.lower() in norm:
            return norm[alias.lower()]
    # tolerate decorated names: hash_md5, md5_hash, file_sha256 …
    for key, original in norm.items():
        parts = set(key.split('_'))
        for alias in aliases:
            if alias.lower() in parts:
                return original
    return None


def _algo_from_column_name(name: str) -> str | None:
    """'md5', 'hash_sha256', 'SHA1 sum' → the algorithm, if it is named."""
    parts = set(name.strip().lower().replace(' ', '_').split('_'))
    for algo in HASH_ALGOS:
        if algo in parts or f'{algo}sum' in parts:
            return algo
    return None


def resolve_cache_algo(cache: HashCache | None, algo: str, *,
                       explicit: bool, asserted: str | None) -> tuple[str, str | None]:
    """Returns (algo_to_use, warning).  Raises CacheAlgoError to abort."""
    if cache is None or asserted:
        return algo, None
    chk = cache.check_algo(algo)
    if chk.status == 'confirmed':
        return algo, None
    if chk.status == 'corrupt':
        raise CacheAlgoError(f'cache is unusable: {chk.detail}')
    if chk.status == 'mismatch':
        if chk.algo is None:
            raise CacheAlgoError(f'cache algorithm mismatch: {chk.detail}\n'
                                 f'\t\trebuild the cache with --make-cache')
        if explicit:
            raise CacheAlgoError(f'cache algorithm mismatch: {chk.detail}\n'
                                 f'\t\tretry with: -H {chk.algo}')
        return chk.algo, f'cache is {chk.algo} — using -H {chk.algo} ({chk.detail})'
    # unverifiable
    if explicit:
        return algo, f'could not verify cache algorithm ({chk.detail}) — trusting -H {algo}'
    raise CacheAlgoError(f'cannot determine the cache\'s hash algorithm ({chk.detail}).\n'
                         f'       pass -H explicitly, or --cache-algo ALGO to assert it')


def _mtime_to_ns_scale(values: list) -> int:
    """Infer the unit of an mtime column from its magnitude.  Returns ns multiplier."""
    sample = []
    for v in values:
        if v is None:
            continue
        try:
            sample.append(abs(float(v)))
        except (TypeError, ValueError):
            continue
        if len(sample) >= 64:
            break
    if not sample:
        return 1_000_000_000
    sample.sort()
    median = sample[len(sample) // 2]
    if median < 1e11:
        return 1_000_000_000        # seconds
    if median < 1e14:
        return 1_000_000            # milliseconds
    if median < 1e17:
        return 1_000                # microseconds
    return 1                        # nanoseconds


def _mtime_decimals(values: list) -> int:
    """Widest fractional part seen — sets how finely the cache can discriminate."""
    best = 0
    for v in values:
        if v is None:
            continue
        s = str(v)
        if '.' in s:
            best = max(best, len(s.rsplit('.', 1)[1].rstrip()))
        if best >= 9:
            break
    return min(best, 9)


def _to_ns(value, scale: int) -> int | None:
    """Parse one mtime cell to integer nanoseconds.  Integer path avoids float loss."""
    if value is None:
        return None

    s = str(value).strip()
    if not s:
        return None

    # value is not None or empty -> parse
    neg = s[0] == '-'
    s = s.lstrip('+-')
    whole, _, frac = s.partition('.')
    if not whole.isdigit() or (frac and not frac.isdigit()):
        return None

    frac = (frac + '000000000')[:9]
    ns = int(whole) * scale + (int(frac) * scale) // 1_000_000_000
    return -ns if neg else ns


def _normalise_digest(raw: str | None) -> str | None:
    """Cache digest → canonical form, or None if it isn't a digest.

    Hex case is not significant, but ``md5sum``-style tools emit uppercase while
    ``hexdigest()`` emits lowercase — comparing the two raw makes every entry of
    an otherwise-valid cache miss, and ``check_algo`` then reports it as stale.
    """
    if raw is None:
        return None
    digest = raw.strip().lower()
    return digest if is_hex_string(digest) else None


def make_hasher(algo: str):
    """Instantiate a fresh hasher for *algo*.  Raises on missing dependency."""
    if algo.startswith('xxh'):
        import xxhash
        return getattr(xxhash, algo)()
    if algo in ('md5', 'sha1'):
        # dirrift uses these for change detection, not authentication; without
        # this a FIPS-enabled build refuses to construct them at all.
        return hashlib.new(algo, usedforsecurity=False)
    return hashlib.new(algo)


def _dump_rows(fh, columns: Sequence[str], rows: Iterable[Sequence[object]],
               sep: str, *, header: bool) -> int:
    """Write *rows* to an open handle with dirrift's quoting policy.  Returns count.

    Quoting is not optional: paths legally contain the separator, quotes and
    newlines, and a shared cache is corrupted for every reader if one row splits.
    """
    writer = csv.writer(fh, delimiter=sep, lineterminator='\n', quoting=csv.QUOTE_MINIMAL)
    if header:
        writer.writerow(columns)
    n = 0
    for row in rows:
        writer.writerow(row)
        n += 1
    fh.flush()
    os.fsync(fh.fileno())
    return n


def write_cache_csv(path: Path, columns: Sequence[str],
                    rows: Iterable[Sequence[object]], sep: str) -> int:
    """Write a complete cache atomically.  Returns rows written.

    Temp file + ``os.replace`` so an interrupted run never leaves a truncated
    cache where a valid one used to be.
    """
    tmp = path.with_name(path.name + '.dirrift_tmp')
    try:
        with open(tmp, 'w', newline='', encoding='utf-8') as fh:
            n = _dump_rows(fh, columns, rows, sep, header=True)
        os.replace(tmp, path)
        return n
    finally:
        tmp.unlink(missing_ok=True)


def _repair_trailing_newline(fh) -> int:
    """Ensure the file ends with a newline.  Returns its size in characters.

    A cache exported by another tool may lack a final newline; appending
    blindly would glue our first row onto their last one, destroying both.
    """
    fh.seek(0, os.SEEK_END)
    size = fh.tell()
    if size:
        fh.seek(size - 1)
        if fh.read(1) != '\n':
            fh.write('\n')
        fh.seek(0, os.SEEK_END)
    return size


def append_cache_csv(path: Path, columns: Sequence[str],
                     rows: Iterable[Sequence[object]], sep: str) -> int:
    """Append rows to an existing cache under an advisory lock.  Returns rows written."""
    with open(path, 'a+', newline='', encoding='utf-8') as fh:
        lock_exclusive(fh)
        try:
            size = _repair_trailing_newline(fh)
            return _dump_rows(fh, columns, rows, sep, header=(size == 0))
        finally:
            unlock(fh)


def load_cache(cache_path: Path | None, cache_sep: str,
               cache_root: Path | None = None,
               writable: bool = False) -> HashCache | None:
    """Load hash cache from CSV if ``--cache`` was provided."""
    if cache_path is None:
        return None
    if not cache_path.is_file():
        raise CacheFormatError(f'cache file not found: {cache_path}')
    return HashCache(cache_path, cache_sep, cache_root=cache_root, writable=writable)


def hash_file(path: Path, algo: str, chunk: int = MIB) -> str:
    """Hash *path* in *chunk*-byte reads.  Returns hex digest or ``ERR_PREFIX`` sentinel."""
    chunk = max(chunk, MIN_CHUNK)
    h = make_hasher(algo)
    try:
        with open(path, 'rb') as fh:
            buf = fh.read(chunk)
            while buf:
                h.update(buf)
                buf = fh.read(chunk)
        return h.hexdigest()
    except OSError as e:
        return f'{ERR_PREFIX}{e}'


def _hash_one(sf: ScannedFile, algo: str, chunk: int, cache: HashCache | None) -> str:
    """Hash one file, checking *cache* first and recording misses."""
    if cache is not None:
        hit = cache.get(sf.path, sf.size, sf.mtime_ns)
        if hit is not None:
            return hit
    digest = hash_file(sf.path, algo, chunk)
    if cache is not None and not digest.startswith(NULL):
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
            return args[0], args[1], CANCELLED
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


def _digest_problem(digest: str | None) -> str | None:
    """Describe why *digest* is unusable, or None if it is a real hash."""
    if digest is None:
        return 'hash missing'
    if digest == CANCELLED:
        return 'cancelled'
    if digest.startswith(ERR_PREFIX):
        return digest[len(ERR_PREFIX):]
    if digest.startswith(NULL):
        return 'unknown hashing failure'
    return None


def _hash_and_update(entries: dict[str, FileEntry], to_hash: list[tuple[Side, str, ScannedFile]],
                     algo: str, workers: int, chunk: int, cache: HashCache | None,
                     progress_cb: Callable[[int, int, str], None] | None,
                     cancel: threading.Event | None = None) -> None:
    """Hash queued files in parallel and settle each pair's status.

    Two sentinels are *not* a match.
    """
    sides = _hash_parallel(to_hash, algo, workers, chunk, cache, progress_cb, cancel)
    for rel in sides[Side.LEFT].keys() | sides[Side.RIGHT].keys():
        entry = entries.get(rel)
        if entry is None:
            continue
        left  = sides[Side.LEFT].get(rel)
        right = sides[Side.RIGHT].get(rel)
        problem = _digest_problem(left) or _digest_problem(right)
        if problem is not None:
            entry.status, entry.error = FileStatus.ERROR, problem
        elif left == right:
            entry.status, entry.error = FileStatus.IDENTICAL, None
        else:
            entry.status, entry.error = FileStatus.DIFFERENT, None


class HashCacheInfo:
    """Row-level outcomes from one _load() call — used for dbg() and n_bad_rows."""
    n_ragged_repaired: int = 0
    n_ragged_dropped: int = 0
    n_no_path: int = 0
    n_bad_digest: int = 0
    n_bad_size: int = 0
    n_bad_mtime: int = 0

    @property
    def n_dropped(self) -> int:
        return self.n_ragged_dropped + self.n_no_path + self.n_bad_digest + self.n_bad_size + self.n_bad_mtime


class HashCache:
    """Cache of file hashes loaded from CSV.

    Columns are located by name (see the ``*_ALIASES`` tables), not by position:
    the file may have been produced by another tool.  A path column and a hash
    column are required; size and mtime are optional but a cache without them
    can only be trusted if the files never change.

    A cached digest is returned only when path and size match exactly and mtime
    matches within one quantum of the source column's precision.  The tolerance
    is two-sided because a foreign producer may have rounded where we truncate;
    a cache holding whole seconds therefore matches a file rewritten within ±1 s
    at the same size.  Rebuild such caches rather than relying on them across
    active writes.

    Set ``writable=True`` to record newly computed digests for later flush via
    ``save_updates()``.  ``verify_integrity()`` detects external modification.
    """

    def __init__(self, csv_path: Path | None, sep: str = DEFAULT_CSV_SEP, *,
                 cache_root: Path | None = None, writable: bool = False) -> None:
        self._path = csv_path
        self._sep = sep
        self._writable = writable
        self.n_bad_rows = 0

        # (key_path, size) → (quantised mtime, digest)
        self._map: dict[tuple[str, int], tuple[int, str]] = {}
        self._columns: list[str] = list(CACHE_COLUMNS)
        self._col_path  = _find_column(self._columns, _PATH_ALIASES)  or CACHE_COLUMNS[0]
        self._col_hash  = _find_column(self._columns, _HASH_ALIASES)  or CACHE_COLUMNS[1]
        self._col_size  = _find_column(self._columns, _SIZE_ALIASES)
        self._col_mtime = _find_column(self._columns, _MTIME_ALIASES)
        self._algo_hint: str | None = None
        self._paths_absolute = True
        self._mtime_scale = 1_000_000_000       # cache column unit → ns
        self._mtime_tolerance_ns = 0            # 0 = mtime not checked
        self._mtime_dec = 1                     # decimals to write back

        self.hits = 0
        self.misses = 0
        self._stat_lock = threading.Lock()

        self._pending_rows: list[dict[str, str]] = []
        self._pending_lock = threading.Lock()

        self._original_size = 0
        self._original_mtime_ns = 0

        self._set_root(cache_root)
        if csv_path and csv_path.exists():
            st = csv_path.stat()
            self._original_size = st.st_size
            self._original_mtime_ns = st.st_mtime_ns
            self._load(csv_path, sep)

    # ── loading ───────────────────────────────────────────────────────────
    def _set_root(self, cache_root: Path | None) -> None:
        """Precompute the string prefix used to relativise lookup paths."""
        self._cache_root = cache_root.resolve() if cache_root else None
        self._root_prefix = (str(self._cache_root).rstrip(os.sep) + os.sep
                             if self._cache_root is not None else None)

    @staticmethod
    def _read_header(path: Path, sep: str) -> list[str]:
        """First line → column names, BOM-stripped.

        ``utf-8-sig`` swallows a leading BOM if present; dirrift never writes
        one, but a foreign export (Excel, some Windows tools) may.
        """
        with open(path, 'r', encoding='utf-8-sig', newline='') as fh:
            header_line = fh.readline()
        columns = next(csv.reader([header_line], delimiter=sep), [])
        if not columns:
            raise CacheFormatError(f'{path}: empty file or missing header line')
        return columns

    def _locate_columns(self, path: Path) -> None:
        """Resolve column names to roles.  Raises if path/hash/size is missing."""
        self._col_path = _find_column(self._columns, _PATH_ALIASES)
        self._col_hash = _find_column(self._columns, _HASH_ALIASES)
        self._col_size = _find_column(self._columns, _SIZE_ALIASES)
        self._col_mtime = _find_column(self._columns, _MTIME_ALIASES)
        if self._col_size is None:
            raise CacheFormatError(f'{path}: cannot find a size column in {self._columns}')
        if self._col_path is None or self._col_hash is None:
            raise CacheFormatError(f'{path}: cannot find a path and a hash column in {self._columns}')
        self._algo_hint = _algo_from_column_name(self._col_hash)
        dbg(f'HashCache columns: path={self._col_path!r} hash={self._col_hash!r} '
            f'size={self._col_size!r} mtime={self._col_mtime!r} hint={self._algo_hint}')

    def _parse_table(self, path: Path, sep: str) -> tuple[pa.Table, list[str]]:
        """Parse the CSV with pyarrow.  Ragged rows are collected, never truncated."""
        max_repairable = 10_000
        bad_rows: list[str] = []
        n_invalid = 0

        def _on_invalid_row(row) -> str:
            nonlocal n_invalid  # `n_invalid += 1` REBINDS the name → needs nonlocal
            n_invalid += 1
            if row.text is not None and len(bad_rows) < max_repairable:
                bad_rows.append(row.text)  # MUTATES the list → no nonlocal needed
            return 'skip'

        try:
            column_types = {c: pa.string() for c in self._columns}
            table = pacsv.read_csv( str(path), read_options=pacsv.ReadOptions(use_threads=True),
                                    parse_options=pacsv.ParseOptions(delimiter=sep,
                                                                     invalid_row_handler=_on_invalid_row),
                                    convert_options=pacsv.ConvertOptions(column_types=column_types,
                                                                         strings_can_be_null=False))
        except (pa.lib.ArrowInvalid, pa.lib.ArrowNotImplementedError, UnicodeDecodeError) as exc:
            raise CacheFormatError(f'{path}: malformed CSV ({exc})') from exc

        if n_invalid > max_repairable:
            raise CacheFormatError(
                f'{path}: {n_invalid:,} malformed rows — wrong --cache-sep, '
                f'or not a {len(self._columns)}-column CSV')
        return table, bad_rows

    def _columns_from_table(self, table: pa.Table) -> tuple[list, list, list, list]:
        files = table.column(self._col_path).to_pylist()
        hashes = table.column(self._col_hash).to_pylist()
        sizes = table.column(self._col_size).to_pylist()
        mtimes = table.column(self._col_mtime).to_pylist() if self._col_mtime else [None] * len(files)
        return files, hashes, sizes, mtimes

    def _derive_mtime_unit(self, mtimes: list) -> None:
        """Infer the source column's unit and precision, and the lookup tolerance."""
        if not self._col_mtime:
            self._mtime_tolerance_ns = 0
            return
        self._mtime_scale = _mtime_to_ns_scale(mtimes)
        self._mtime_dec = _mtime_decimals(mtimes)
        self._mtime_tolerance_ns = max(1, self._mtime_scale // (10 ** self._mtime_dec))

    def _detect_path_style(self, files: list) -> None:
        sample = list(islice((f for f in files if f), 64))
        self._paths_absolute = sum(
            1 for f in sample if f.startswith(('/', os.sep)) or (len(f) > 1 and f[1] == ':')
        ) > len(sample) // 2

    def _build_map(self, files, hashes, sizes, mtimes, stats: HashCacheInfo) -> dict:
        out: dict[tuple[str, int], tuple[int, str]] = {}
        for f, h, s, m in zip(files, hashes, sizes, mtimes):
            if not f:
                stats.n_no_path += 1
                continue
            digest = _normalise_digest(h)
            if digest is None:
                stats.n_bad_digest += 1
                continue
            try:
                size = int(s)
            except (TypeError, ValueError):
                stats.n_bad_size += 1
                continue
            ns = _to_ns(m, self._mtime_scale) if self._mtime_tolerance_ns else 0
            if ns is None:
                stats.n_bad_mtime += 1
                continue
            out[(f, size)] = (ns, digest)
        return out

    def _log_load_summary(self, stats: HashCacheInfo) -> None:
        if stats.n_ragged_repaired or stats.n_ragged_dropped:
            dbg(f'HashCache: ragged rows — {stats.n_ragged_repaired} repaired '
                f'(separator in path), {stats.n_ragged_dropped} dropped')
        if stats.n_dropped:
            dbg(f'HashCache: skipped {stats.n_dropped:,} row(s) — '
                f'{stats.n_no_path} no path, {stats.n_bad_digest} bad digest, '
                f'{stats.n_bad_size} bad size, {stats.n_bad_mtime} bad mtime')
        if not self._map:
            dbg('HashCache: 0 usable entries loaded')
            return
        (kp, sz), (mns, _) = next(iter(self._map.items()))
        dbg(f'HashCache: {len(self._map):,} entries  sample key: ({kp!r}, {sz})  '
            f'mtime_tolerance={self._mtime_tolerance_ns}ns  absolute={self._paths_absolute}')

    def _load(self, path: Path, sep: str) -> None:
        """Load the cache CSV.  Each phase below does exactly one thing."""
        self._columns = self._read_header(path, sep)
        self._locate_columns(path)

        table, bad_rows = self._parse_table(path, sep)
        files, hashes, sizes, mtimes = self._columns_from_table(table)
        del table  # peak ~2x file size while table and lists briefly coexist

        stats = HashCacheInfo()
        if bad_rows:
            stats.n_ragged_repaired, stats.n_ragged_dropped = \
                self._repair_ragged(bad_rows, sep, files, hashes, sizes, mtimes)

        self._derive_mtime_unit(mtimes)
        self._detect_path_style(files)
        self._map = self._build_map(files, hashes, sizes, mtimes, stats)

        self.n_bad_rows = stats.n_dropped
        self._log_load_summary(stats)

    def _repair_ragged(self, raw: list[str], sep: str,
                       files: list, hashes: list, sizes: list, mtimes: list) -> tuple[int, int]:
        """Re-parse rows pyarrow rejected, merging overflow into the path column.

        A row is only accepted if the resulting digest still looks like a digest:
        a stray separator in an *earlier* column would otherwise shift a fragment
        of that column into the hash field, and one bogus digest width is enough
        to make ``check_algo`` declare the whole cache corrupt.
        """
        n_cols = len(self._columns)
        path_idx = self._columns.index(self._col_path)
        if path_idx != n_cols - 1:
            return 0, len(raw)  # cannot repair safely; drop them all

        # Modal digest width from rows that parsed cleanly.
        widths = Counter(len(d) for d in (_normalise_digest(h) for h in islice(hashes, 1000)) if d)
        want = widths.most_common(1)[0][0] if widths else None

        repaired = dropped = 0
        for text in raw:
            try:
                fields = next(csv.reader([text.rstrip('\r\n')], delimiter=sep))
            except (csv.Error, StopIteration):
                dropped += 1
                continue
            merged = _merge_overflow(fields, n_cols, path_idx, sep)
            if merged is None:
                dropped += 1
                continue
            row = dict(zip(self._columns, merged))
            digest = _normalise_digest(row.get(self._col_hash))
            if digest is None or (want is not None and len(digest) != want):
                dropped += 1  # separator was not in the path — do not trust this row
                continue
            files.append(row[self._col_path])
            hashes.append(digest)
            sizes.append(row.get(self._col_size))
            mtimes.append(row.get(self._col_mtime) if self._col_mtime else None)
            repaired += 1
        return repaired, dropped

    # ── path mapping ──────────────────────────────────────────────────────
    def _key_paths(self, path: Path) -> tuple[str, ...]:
        """Candidate cache keys for a live absolute path.

        ``--cache-root`` is applied at the lookup boundary, never by rewriting
        the loaded rows — doing that once produced ``/mnt/nas/mnt/nas/photos``.
        """
        s = str(path)               # Path caches this after the first call
        if self._root_prefix is not None and s.startswith(self._root_prefix):
            rel = s[len(self._root_prefix):]
            return (s, rel) if self._paths_absolute else (rel, s)
        return (s,)

    def _abs_path(self, key_path: str) -> Path:
        """Cache key → absolute path (spot-checks only; not a hot path)."""
        if self._root_prefix is None or key_path.startswith((os.sep, '/')):
            return Path(key_path)
        return Path(self._root_prefix + key_path)

    def _fmt_mtime(self, mtime_ns: int) -> str:
        """Render ns back into the source column's unit and precision."""
        if self._mtime_scale == 1:
            return str(mtime_ns)
        return f'{mtime_ns / self._mtime_scale:.{self._mtime_dec}f}'

    # ── lookup ────────────────────────────────────────────────────────────
    def get(self, path: Path, size: int, mtime_ns: int) -> str | None:
        """Return the cached digest, or None on miss."""
        for key_path in self._key_paths(path):
            rec = self._map.get((key_path, size))
            if rec is None:
                continue
            cached_ns, digest = rec
            if self._mtime_tolerance_ns == 0 or abs(mtime_ns - cached_ns) <= self._mtime_tolerance_ns:
                with self._stat_lock:
                    self.hits += 1
                return digest
        with self._stat_lock:
            self.misses += 1
        return None

    def record(self, path: Path, digest: str, size: int, mtime_ns: int) -> None:
        """Store a freshly computed hash for later ``save_updates()``."""
        if not self._writable:
            return
        key_path = self._key_paths(path)[0]
        row = {c: '' for c in self._columns}
        row[self._col_path] = key_path
        row[self._col_hash] = digest
        row[self._col_size] = str(size)
        if self._col_mtime:
            row[self._col_mtime] = self._fmt_mtime(mtime_ns)
        with self._pending_lock:
            self._map[(key_path, size)] = (mtime_ns, digest)     # raw ns now, not a bucket
            self._pending_rows.append(row)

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

    def _consume_pending_rows(self) -> list[dict[str, str]]:
        """Take the queued rows and clear the queue.

        Callers must have joined the hashing pool first: anything recorded after
        this returns is dropped, not written by a later call.
        """
        with self._pending_lock:
            pending = list(self._pending_rows)
            self._pending_rows.clear()
        return pending

    def save_updates(self, csv_path: Path, sep: str | None = None) -> int:
        """Append newly computed digests to *csv_path*.  Returns rows written."""
        sep = sep or self._sep
        pending = self._consume_pending_rows()
        if not pending:
            return 0
        rows_gen = ([row.get(c, '') for c in self._columns] for row in pending)
        n = append_cache_csv(csv_path, self._columns, rows_gen, sep)
        self._remember_file_state(csv_path)
        return n


    def _remember_file_state(self, csv_path: Path) -> None:
        try:
            st = csv_path.stat()
        except OSError:
            return
        self._original_size = st.st_size
        self._original_mtime_ns = st.st_mtime_ns

    def write_all(self, csv_path: Path, algo: str, sep: str | None = None) -> int:
        """Write every known digest to *csv_path*, atomically.  Returns rows written.

        The hash column is named after *algo* so the result is self-describing.
        Only dirrift's four columns are emitted: extra columns of a foreign cache
        (owner, atime …) are not carried over, as are rows this loader could not parse.
        """
        self._consume_pending_rows()                 # record() already merged them into _map
        rows = ((path, digest, size, mtime_ns)
                for (path, size), (mtime_ns, digest) in self._map.items())
        n = write_cache_csv(csv_path, cache_columns(algo), rows, sep or self._sep)
        self._remember_file_state(csv_path)
        return n

    # ── algorithm verification ────────────────────────────────────────────

    def check_algo(self, algo: str, *, samples: int = 5,
                   max_bytes: int = 4 * MIB, scan_limit: int = 5000) -> AlgoCheck:
        """Validate that this cache's digests were produced by *algo*."""
        if not self._map:
            return AlgoCheck('unverifiable', None, 'cache is empty')

        # ── stage 1: digest width ────────────────────────────────────────
        sample = [rec[1] for rec in islice(self._map.values(), 1000)]
        lens = {len(d) for d in sample}
        if len(lens) > 1:
            return AlgoCheck('corrupt', None, f'mixed digest widths {sorted(lens)}')
        candidates = algos_by_digest_len(sample[0])
        if not candidates:
            return AlgoCheck('corrupt', None, f'{lens.pop()}-char digests match no supported algorithm')
        # a column literally named 'md5' is strong evidence, now stage 2
        # checks if tables says the truth
        if self._algo_hint in candidates:
            candidates = (self._algo_hint,)
        usable = _available_algo(candidates)
        if not usable:
            return AlgoCheck('unverifiable', candidates[0] if len(candidates) == 1 else None,
                             f'{lens.pop()}-char digests imply {list(candidates)}, '
                             f'none of which is installed here')
        candidates = usable

        # ── stage 2: reproduce a few digests ─────────────────────────────
        tried, votes = self._reproduce_cache_algo_check(candidates, samples, max_bytes, scan_limit)
        if tried == 0:
            hint = 'no cached file could be located on disk'
            if self._root_prefix is None and not self._paths_absolute:
                hint += ' — cache paths are relative; pass --cache-root'
            elif self._root_prefix is not None:
                hint += ' — check --cache-root'
            if len(candidates) == 1:
                verdict = 'confirmed' if candidates[0] == algo else 'mismatch'
                source = 'column name' if self._algo_hint else 'digest width'
                return AlgoCheck(verdict, candidates[0], f'{source} only: {hint}')
            return AlgoCheck('unverifiable', None, hint)

        winner, n_hits = votes.most_common(1)[0] if votes else (None, 0)
        if winner is None:
            return AlgoCheck('mismatch', None,
                             f'none of {list(candidates)} reproduced {tried} sampled digest(s) '
                             f'— cache may be stale or built from different files')
        if winner != algo:
            return AlgoCheck('mismatch', winner, f'{n_hits}/{tried} sampled digests reproduce under {winner}')
        return AlgoCheck('confirmed', algo, f'{n_hits}/{tried} sampled digests verified')

    # FIXME: explicit var names
    def _reproduce_cache_algo_check(self, candidates: tuple[str, ...], samples: int,
                   max_bytes: int, scan_limit: int) -> tuple[int, Counter]:
        """Hash up to *samples* still-unchanged cached files; vote on the algorithm."""
        tried, votes = 0, Counter()
        for (key_path, size), (cached_ns, digest) in islice(self._map.items(), scan_limit):
            if tried >= samples:
                break
            if not (0 < size <= max_bytes):        # skip empty and huge
                continue
            p = self._abs_path(key_path)
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size != size:
                continue
            if self._mtime_tolerance_ns and abs(st.st_mtime_ns - cached_ns) > self._mtime_tolerance_ns:
                continue                            # changed since cached — no evidence
            tried += 1
            for cand in candidates:
                if hash_file(p, cand) == digest:
                    votes[cand] += 1
                    break
        return tried, votes

    def __len__(self) -> int:
        return len(self._map)

    def __bool__(self) -> bool:
        # An empty-but-valid cache is still a cache.
        return True
