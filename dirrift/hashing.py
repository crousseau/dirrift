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
The main object it ``HashCache``, the CSV-backed digest store. However,
 the input CSV is *not* controlled by dirrift, so loading is split by concern:

``CacheSchema``       — which column is path/hash/size/mtime
``CacheCsvReader``    — file → plain columns, tolerating a ragged tail
``RaggedRowRepairer`` — recovers rows a separator-in-a-path broke
``MtimeCodec``        — the source column's time unit and comparison tolerance
``PathKeyer``         — live filesystem path ↔ cache key, honouring --cache-root
``CacheAlgoProber``   — digest width → column name → reproduce-from-disk
``HashCache``         — composes the above; owns the (path, size) → digest map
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
from dirrift.utils import dbg, full_fsync, is_hex_string, MIB, KIB, lock_exclusive, unlock, log_warning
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


def _utf8_encodable(row: Sequence[object]) -> bool:
    """False when a field cannot be written to a UTF-8 file.

    A filename that is not valid UTF-8 (a latin-1 name from an old Samba or
    Windows share) reaches Python as a ``str`` holding lone surrogates;
    encoding it raises ``UnicodeEncodeError``.
    """
    try:
        for value in row:
            str(value).encode('utf-8')
    except UnicodeEncodeError:
        return False
    return True


def _dump_rows(fh, columns: Sequence[str], rows: Iterable[Sequence[object]],
               sep: str, *, header: bool) -> int:
    """Write *rows* to an open handle with dirrift's quoting policy.  Returns count.

    Quoting is not optional: paths legally contain the separator, quotes and
    newlines, and a shared cache is corrupted for every reader if one row splits.

    Rows whose path is not valid UTF-8 are skipped, not written: one such name
    used to abort the whole write after hours of hashing.  A skipped file has no
    cached digest and is simply hashed again on the next run.
    """
    writer = csv.writer(fh, delimiter=sep, lineterminator='\n', quoting=csv.QUOTE_MINIMAL)
    if header:
        writer.writerow(columns)
    n = n_skipped = 0
    for row in rows:
        if not _utf8_encodable(row):
            n_skipped += 1
            dbg(f'cache: not written (name is not valid UTF-8): {row!r}')
            continue
        writer.writerow(row)
        n += 1
    if n_skipped:
        log_warning(f'cache: {n_skipped:,} row(s) skipped, names not valid UTF-8')
    fh.flush()
    full_fsync(fh.fileno())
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


def _repair_trailing_newline(fh, path: Path) -> int:
    """Ensure the file ends with a newline.  Returns its size in bytes.

    A cache exported by another tool may lack a final newline; appending
    blindly would glue our first row onto their last one, destroying both.

    The last byte is read through a separate *binary* handle: seeking one byte
    back in the text handle lands inside a multi-byte character (``café``) and
    the decode raises ``UnicodeDecodeError``.  *fh* is in append mode, so the
    newline it writes still goes to the end of the file.
    """
    size = os.fstat(fh.fileno()).st_size
    if size:
        with open(path, 'rb') as raw:
            raw.seek(-1, os.SEEK_END)
            if raw.read(1) != b'\n':
                fh.write('\n')
    return size


def append_cache_csv(path: Path, columns: Sequence[str],
                     rows: Iterable[Sequence[object]], sep: str) -> int:
    """Append rows to an existing cache under an advisory lock.  Returns rows written."""
    with open(path, 'a+', newline='', encoding='utf-8') as fh:
        lock_exclusive(fh)
        try:
            size = _repair_trailing_newline(fh, path)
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


# ═══════════════════════════════════════════════════════════════════════════
#  Cache loading — schema, mtime units, path keys, ragged-row repair
# ═══════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class CacheSchema:
    """Which column plays which role in one cache CSV.

    Resolved once at load time; every later lookup by name (``_col_path`` and
    friends in the old design) becomes a plain attribute read.
    """
    columns:   tuple[str, ...]
    col_path:  str
    col_hash:  str
    col_size:  str
    col_mtime: str | None
    algo_hint: str | None

    @classmethod
    def sniff(cls, columns: list[str], source: Path, *, quiet: bool = False) -> CacheSchema:
        """Resolve column roles by name.  Raises if path/hash/size is missing."""
        col_path  = _find_column(columns, _PATH_ALIASES)
        col_hash  = _find_column(columns, _HASH_ALIASES)
        col_size  = _find_column(columns, _SIZE_ALIASES)
        col_mtime = _find_column(columns, _MTIME_ALIASES)
        if col_size is None:
            raise CacheFormatError(f'{source}: cannot find a size column in {columns}')
        if col_path is None or col_hash is None:
            raise CacheFormatError(f'{source}: cannot find a path and a hash column in {columns}')
        algo_hint = _algo_from_column_name(col_hash)
        if not quiet:
            dbg(f'HashCache columns: path={col_path!r} hash={col_hash!r} '
                f'size={col_size!r} mtime={col_mtime!r} hint={algo_hint}')
        return cls(tuple(columns), col_path, col_hash, col_size, col_mtime, algo_hint)

    @classmethod
    def empty(cls) -> CacheSchema:
        """Schema for a brand-new, not-yet-loaded writable cache."""
        return cls.sniff(list(CACHE_COLUMNS), source=Path('<new cache>'), quiet=True)

    @property
    def path_index(self) -> int:
        return self.columns.index(self.col_path)

    def pyarrow_types(self) -> dict[str, pa.DataType]:
        """Force every column to string.

        Otherwise Arrow's type inference drops the leading zeros of an
        all-digit xxh64 digest, or trips on a column mixing int- and
        float-looking mtimes.
        """
        return {c: pa.string() for c in self.columns}


@dataclass
class MtimeCodec:
    """Converts between a cache's native mtime representation and ns.

    The comparison tolerance is two-sided: a foreign producer may have rounded
    where dirrift would truncate, so a cache holding whole seconds matches a
    file rewritten within ±1 s at the same size.  ``tolerance_ns == 0`` means
    the cache has no mtime column at all — path and size alone decide a hit.
    """
    scale_ns:     int = 1_000_000_000     # native unit → ns multiplier
    decimals:     int = 1                 # fractional digits to write back
    tolerance_ns: int = 0

    @classmethod
    def unchecked(cls) -> MtimeCodec:
        return cls(tolerance_ns=0)

    @classmethod
    def from_samples(cls, values: list) -> MtimeCodec:
        scale = _mtime_to_ns_scale(values)
        decimals = _mtime_decimals(values)
        return cls(scale_ns=scale, decimals=decimals,
                   tolerance_ns=max(1, scale // (10 ** decimals)))

    def to_ns(self, value) -> int | None:
        return _to_ns(value, self.scale_ns)

    def format(self, mtime_ns: int) -> str:
        """Render ns back into the source column's unit and precision."""
        if self.scale_ns == 1:
            return str(mtime_ns)
        return f'{mtime_ns / self.scale_ns:.{self.decimals}f}'

    def matches(self, a_ns: int, b_ns: int) -> bool:
        return self.tolerance_ns == 0 or abs(a_ns - b_ns) <= self.tolerance_ns


class PathKeyer:
    """Maps a live filesystem path to cache keys, and a cache key back to a path.

    ``--cache-root`` is applied here, at the lookup boundary, never by
    rewriting the loaded rows — doing that once produced
    ``/mnt/nas/mnt/nas/photos``.
    """

    def __init__(self, cache_root: Path | None = None) -> None:
        root = cache_root.resolve() if cache_root else None
        self._root_prefix = str(root).rstrip(os.sep) + os.sep if root is not None else None
        self.paths_absolute = True     # refined by detect_style() once real paths are seen

    @property
    def has_root(self) -> bool:
        return self._root_prefix is not None

    def detect_style(self, files: list[str]) -> None:
        """Infer whether the cache's own paths are absolute, from a sample."""
        sample = list(islice((f for f in files if f), 64))
        if not sample:
            return
        self.paths_absolute = sum(
            1 for f in sample if f.startswith(('/', os.sep)) or (len(f) > 1 and f[1] == ':')
        ) > len(sample) // 2

    def key_paths(self, path: Path) -> tuple[str, ...]:
        """Candidate cache keys for a live absolute path."""
        s = str(path)               # Path caches this after the first call
        if self._root_prefix is not None and s.startswith(self._root_prefix):
            rel = s[len(self._root_prefix):]
            return (s, rel) if self.paths_absolute else (rel, s)
        return (s,)

    def abs_path(self, key_path: str) -> Path:
        """Cache key → absolute path (spot-checks only; not a hot path)."""
        if self._root_prefix is None or key_path.startswith((os.sep, '/')):
            return Path(key_path)
        return Path(self._root_prefix + key_path)


@dataclass
class CacheLoadStats:
    """Row-level outcomes from one load — feeds ``n_bad_rows`` and the debug log."""
    n_ragged_repaired: int = 0
    n_ragged_dropped: int = 0
    n_no_path: int = 0
    n_bad_digest: int = 0
    n_bad_size: int = 0
    n_bad_mtime: int = 0

    @property
    def n_dropped(self) -> int:
        return self.n_ragged_dropped + self.n_no_path + self.n_bad_digest + self.n_bad_size + self.n_bad_mtime


class RaggedRowRepairer:
    """Recovers rows pyarrow rejected as ragged, when the path column is last.

    A stray separator inside the final column (typically the path) makes a row
    parse with too many fields.  Merging the overflow back into that column
    repairs it without shifting any earlier field.  A repaired row is only
    trusted if its digest still looks like the others — a separator in an
    *earlier* column would otherwise smuggle a fragment of that column into
    the hash field, and one bogus digest width is enough to make
    ``check_algo`` declare the whole cache corrupt.
    """

    def __init__(self, schema: CacheSchema) -> None:
        self._schema = schema

    def repair(self, raw_lines: list[str], sep: str,
              files: list, hashes: list, sizes: list, mtimes: list) -> tuple[int, int]:
        n_cols = len(self._schema.columns)
        path_idx = self._schema.path_index
        if path_idx != n_cols - 1:
            return 0, len(raw_lines)          # cannot repair safely; drop them all

        want = self._modal_digest_width(hashes)
        repaired = dropped = 0
        for text in raw_lines:
            row = self._parse_one(text, sep, n_cols, path_idx)
            if row is None:
                dropped += 1
                continue
            digest = _normalise_digest(row.get(self._schema.col_hash))
            if digest is None or (want is not None and len(digest) != want):
                dropped += 1                  # separator was not in the path — do not trust it
                continue
            files.append(row[self._schema.col_path])
            hashes.append(digest)
            sizes.append(row.get(self._schema.col_size))
            mtimes.append(row.get(self._schema.col_mtime) if self._schema.col_mtime else None)
            repaired += 1
        return repaired, dropped

    def _parse_one(self, text: str, sep: str, n_cols: int, path_idx: int) -> dict | None:
        try:
            fields = next(csv.reader([text.rstrip('\r\n')], delimiter=sep))
        except (csv.Error, StopIteration):
            return None
        merged = _merge_overflow(fields, n_cols, path_idx, sep)
        return dict(zip(self._schema.columns, merged)) if merged is not None else None

    @staticmethod
    def _modal_digest_width(hashes: list) -> int | None:
        """Digest width from cleanly-parsed rows — what a repaired row must match."""
        widths = Counter(len(d) for d in (_normalise_digest(h) for h in islice(hashes, 1000)) if d)
        return widths.most_common(1)[0][0] if widths else None


class CacheCsvReader:
    """Parses a cache CSV into plain columns, tolerating a ragged tail.

    Isolated from ``HashCache`` so the whole pipeline — header, schema,
    pyarrow parse, ragged-row repair — can be exercised with a ``StringIO``
    and no cache instance at all.
    """
    MAX_REPAIRABLE = 10_000

    def read(self, path: Path, sep: str) -> tuple[CacheSchema, list, list, list, list, CacheLoadStats]:
        columns = self._read_header(path, sep)
        schema = CacheSchema.sniff(columns, path)
        if schema.col_mtime is None:
            raise CacheFormatError(f'{path}: no modification-time column in {columns}.\n'
                                   f'       Without one, a file edited in place at the same size keeps its old digest\n'
                                   f'       and can be reported identical to a copy it no longer matches.\n'
                                   f'       Rebuild the cache with --make-cache.')
        table, bad_rows = self._parse_table(path, sep, schema)

        files  = table.column(schema.col_path).to_pylist()
        hashes = table.column(schema.col_hash).to_pylist()
        sizes  = table.column(schema.col_size).to_pylist()
        mtimes = table.column(schema.col_mtime).to_pylist() if schema.col_mtime else [None] * len(files)
        del table                      # peak ~2x file size while table and lists briefly coexist

        stats = CacheLoadStats()
        if bad_rows:
            repairer = RaggedRowRepairer(schema)
            stats.n_ragged_repaired, stats.n_ragged_dropped = \
                repairer.repair(bad_rows, sep, files, hashes, sizes, mtimes)

        return schema, files, hashes, sizes, mtimes, stats

    @staticmethod
    def _read_header(path: Path, sep: str) -> list[str]:
        """First line → column names, BOM-stripped.

        ``utf-8-sig`` swallows a leading BOM if present; dirrift never writes
        one, but a foreign export (Excel, some Windows tools) may.
        The explicit ``lstrip`` is belt-and-braces in case the header is re-read
        elsewhere without that codec.
        """
        with open(path, 'r', encoding='utf-8-sig', newline='') as fh:
            header_line = fh.readline()
        columns = [c.lstrip('\ufeff') for c in next(csv.reader([header_line], delimiter=sep), [])]
        if not columns:
            raise CacheFormatError(f'{path}: empty file or missing header line')
        return columns

    def _parse_table(self, path: Path, sep: str, schema: CacheSchema) -> tuple[pa.Table, list[str]]:
        """Parse the CSV with pyarrow.  Ragged rows are collected, never truncated."""
        bad_rows: list[str] = []
        n_invalid = 0

        def _on_invalid_row(row) -> str:
            nonlocal n_invalid
            n_invalid += 1
            if row.text is not None and len(bad_rows) < self.MAX_REPAIRABLE:
                bad_rows.append(row.text)
            return 'skip'

        try:
            table = pacsv.read_csv(str(path), read_options=pacsv.ReadOptions(use_threads=True),
                                   parse_options=pacsv.ParseOptions(delimiter=sep,
                                                                    invalid_row_handler=_on_invalid_row),
                                   convert_options=pacsv.ConvertOptions(column_types=schema.pyarrow_types(),
                                                                        strings_can_be_null=False))
        except (pa.lib.ArrowInvalid, pa.lib.ArrowNotImplementedError, UnicodeDecodeError) as exc:
            raise CacheFormatError(f'{path}: malformed CSV ({exc})') from exc

        if n_invalid > self.MAX_REPAIRABLE:
            raise CacheFormatError(
                f'{path}: {n_invalid:,} malformed rows — wrong --cache-sep, '
                f'or not a {len(schema.columns)}-column CSV')
        return table, bad_rows


def _build_digest_map(files: list, hashes: list, sizes: list, mtimes: list,
                      mtimes_codec: MtimeCodec,
                      stats: CacheLoadStats) -> dict[tuple[str, int], tuple[int, str]]:
    """(path, size) → (mtime_ns, digest), skipping and counting anything unusable."""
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
        ns = mtimes_codec.to_ns(m) if mtimes_codec.tolerance_ns else 0
        if ns is None:
            stats.n_bad_mtime += 1
            continue
        out[(f, size)] = (ns, digest)
    return out


class PendingRows:
    """Thread-safe queue of freshly computed rows awaiting a write-back."""

    def __init__(self) -> None:
        self._rows: list[dict[str, str]] = []
        self._lock = threading.Lock()

    def add(self, row: dict[str, str]) -> None:
        with self._lock:
            self._rows.append(row)

    def consume(self) -> list[dict[str, str]]:
        """Take everything queued and clear the queue.

        Callers must have joined the hashing pool first: anything added after
        this returns is dropped, not written by a later call.
        """
        with self._lock:
            rows, self._rows = self._rows, []
        return rows


# ═══════════════════════════════════════════════════════════════════════════
#  Algorithm forensics
# ═══════════════════════════════════════════════════════════════════════════

class CacheAlgoProber:
    """Determines which hash algorithm produced a cache's digests.

    Three tiers of evidence, weakest to strongest: digest width, the hash
    column's own name, and — if the cached files are still reachable —
    reproducing a handful of digests from disk.  Built on demand by
    ``HashCache.check_algo``; holds no state of its own beyond one call.
    """

    def __init__(self, entries: dict[tuple[str, int], tuple[int, str]],
                algo_hint: str | None, keyer: PathKeyer, mtimes: MtimeCodec) -> None:
        self._entries = entries
        self._algo_hint = algo_hint
        self._keyer = keyer
        self._mtimes = mtimes

    def check(self, algo: str, *, samples: int, max_bytes: int, scan_limit: int) -> AlgoCheck:
        if not self._entries:
            return AlgoCheck('unverifiable', None, 'cache is empty')

        width_result = self._check_width()
        if isinstance(width_result, AlgoCheck):
            return width_result
        possible_algos, installed_algos = width_result

        tried, votes = self._reproduce(installed_algos, samples, max_bytes, scan_limit)
        return self._verdict(algo, possible_algos, installed_algos, tried, votes)

    def _check_width(self) -> AlgoCheck | tuple[tuple[str, ...], tuple[str, ...]]:
        """Digest width (and column name) → ``(possible_algos, installed_algos)``, or a terminal verdict.

        *possible_algos* are the algorithms the digests could have been made with.
        *installed_algos* are those of them that are installed here, so can be tried
        on real files.  Both are returned: only the possible set says whether the
        width alone is conclusive.  32 hex digits are md5 or xxh128 whether or not
        xxhash is installed; filtering first made md5 look certain without it.

        Returns an ``AlgoCheck`` instead when the digests are corrupt, or when none
        of the possible algorithms is installed.
        """
        sample = [digest for _, digest in islice(self._entries.values(), 1000)]
        n = len(sample[0])
        if any(len(d) != n for d in sample):
            return AlgoCheck('corrupt', None,
                             f'mixed digest widths {sorted({len(d) for d in sample})}')
        possible_algos = algos_by_digest_len(sample[0])
        if not possible_algos:
            return AlgoCheck('corrupt', None, f'{n}-char digests match no supported algorithm')
        # A column literally named 'md5' is strong evidence — narrow to it,
        # then stage 2 checks whether the column told the truth.
        if self._algo_hint in possible_algos:
            possible_algos = (self._algo_hint,)
        installed_algos = _available_algo(possible_algos)
        if not installed_algos:
            return AlgoCheck('unverifiable', possible_algos[0] if len(possible_algos) == 1 else None,
                             f'{n}-char digests imply {list(possible_algos)}, none installed here')
        return possible_algos, installed_algos

    def _reproduce(self, installed_algos: tuple[str, ...], samples: int,
                   max_bytes: int, scan_limit: int) -> tuple[int, Counter]:
        """Hash up to *samples* still-unchanged cached files; vote on the algorithm."""
        tried, votes = 0, Counter()
        for (key_path, size), (cached_ns, digest) in islice(self._entries.items(), scan_limit):
            if tried >= samples:
                break
            if not (0 < size <= max_bytes):        # skip empty and huge
                continue
            p = self._keyer.abs_path(key_path)
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size != size or not self._mtimes.matches(st.st_mtime_ns, cached_ns):
                continue                            # changed since cached — no evidence
            tried += 1
            for cand in installed_algos:
                if hash_file(p, cand) == digest:
                    votes[cand] += 1
                    break
        return tried, votes

    def _verdict(self, algo: str, possible_algos: tuple[str, ...], installed_algos: tuple[str, ...],
                tried: int, votes: Counter) -> AlgoCheck:
        if tried == 0:
            hint = 'no cached file could be located on disk'
            if not self._keyer.has_root and not self._keyer.paths_absolute:
                hint += ' — cache paths are relative; pass --cache-root'
            elif self._keyer.has_root:
                hint += ' — check --cache-root'
            if len(possible_algos) == 1:
                verdict = 'confirmed' if possible_algos[0] == algo else 'mismatch'
                source = 'column name' if self._algo_hint else 'digest width'
                return AlgoCheck(verdict, possible_algos[0], f'{source} only: {hint}')
            return AlgoCheck('unverifiable', None, f'{hint}; the digest width allows {list(possible_algos)}')

        winner, n_hits = votes.most_common(1)[0] if votes else (None, 0)
        if winner is None:
            return AlgoCheck('mismatch', None,
                             f'none of {list(installed_algos)} reproduced {tried} sampled digest(s) '
                             f'— cache may be stale or built from different files')
        if winner != algo:
            return AlgoCheck('mismatch', winner,
                             f'{n_hits}/{tried} sampled digests reproduce under {winner}')
        return AlgoCheck('confirmed', algo, f'{n_hits}/{tried} sampled digests verified')


# ═══════════════════════════════════════════════════════════════════════════
#  HashCache — composes the above; owns the digest map
# ═══════════════════════════════════════════════════════════════════════════

class HashCache:
    """Cache of file hashes loaded from CSV.

    A cached digest is returned only when path and size match exactly and
    mtime matches within one tolerance quantum (see ``MtimeCodec``).  Set
    ``writable=True`` to record newly computed digests for later flush via
    ``save_updates()``/``write_all()``.  ``verify_integrity()`` detects
    external modification of the source file.

    This class is deliberately thin: schema resolution, CSV parsing, mtime
    unit conversion, path-key mapping and algorithm forensics each live in
    their own class (see the module docstring).  ``HashCache`` composes them
    and owns exactly one thing they don't: the ``(path, size) → (mtime_ns,
    digest)`` map itself.
    """

    def __init__(self, csv_path: Path | None, sep: str = DEFAULT_CSV_SEP, *,
                 cache_root: Path | None = None, writable: bool = False) -> None:
        self._path = csv_path
        self._sep = sep
        self._writable = writable
        self.n_bad_rows = 0

        self.hits = 0
        self.misses = 0
        self._stat_lock = threading.Lock()
        self._pending = PendingRows()

        self._schema = CacheSchema.empty()
        self._mtimes = MtimeCodec.unchecked()
        self._keys = PathKeyer(cache_root)
        self._map: dict[tuple[str, int], tuple[int, str]] = {}

        self._original_size = 0
        self._original_mtime_ns = 0

        if csv_path and csv_path.exists():
            st = csv_path.stat()
            self._original_size = st.st_size
            self._original_mtime_ns = st.st_mtime_ns
            self._load(csv_path, sep)

    # ── loading ───────────────────────────────────────────────────────────
    def _load(self, path: Path, sep: str) -> None:
        schema, files, hashes, sizes, mtimes, stats = CacheCsvReader().read(path, sep)
        self._schema = schema
        self._mtimes = MtimeCodec.from_samples(mtimes) if schema.col_mtime else MtimeCodec.unchecked()
        self._keys.detect_style(files)
        self._map = _build_digest_map(files, hashes, sizes, mtimes, self._mtimes, stats)
        self.n_bad_rows = stats.n_dropped
        self._log_load_summary(stats)

    def _log_load_summary(self, stats: CacheLoadStats) -> None:
        if stats.n_ragged_repaired or stats.n_ragged_dropped:
            log_warning(f'HashCache: ragged rows — {stats.n_ragged_repaired} repaired '
                f'(separator in path), {stats.n_ragged_dropped} dropped')
        if stats.n_dropped:
            log_warning(f'HashCache: skipped {stats.n_dropped:,} row(s) — '
                f'{stats.n_no_path} no path, {stats.n_bad_digest} bad digest, '
                f'{stats.n_bad_size} bad size, {stats.n_bad_mtime} bad mtime')
        if not self._map:
            log_warning('HashCache: 0 usable entries loaded')
            return
        (kp, sz), (mns, _) = next(iter(self._map.items()))
        dbg(f'HashCache: {len(self._map):,} entries  sample key: ({kp!r}, {sz})  '
            f'mtime_tolerance={self._mtimes.tolerance_ns}ns  absolute={self._keys.paths_absolute}')

    # ── lookup ────────────────────────────────────────────────────────────
    def get(self, path: Path, size: int, mtime_ns: int) -> str | None:
        """Return the cached digest, or None on miss."""
        for key_path in self._keys.key_paths(path):
            rec = self._map.get((key_path, size))
            if rec is None:
                continue
            cached_ns, digest = rec
            if self._mtimes.matches(mtime_ns, cached_ns):
                with self._stat_lock:
                    self.hits += 1
                return digest
        with self._stat_lock:
            self.misses += 1
        return None

    def record(self, path: Path, digest: str, size: int, mtime_ns: int) -> None:
        """Store a freshly computed hash for later ``save_updates()``.

        The map entry is written directly (a single dict assignment is atomic
        under the GIL) so a lookup made moments later by another worker sees
        it immediately; only the write-back queue needs its own lock.
        """
        if not self._writable:
            return
        key_path = self._keys.key_paths(path)[0]
        row = {c: '' for c in self._schema.columns}
        row[self._schema.col_path] = key_path
        row[self._schema.col_hash] = digest
        row[self._schema.col_size] = str(size)
        if self._schema.col_mtime:
            row[self._schema.col_mtime] = self._mtimes.format(mtime_ns)
        self._map[(key_path, size)] = (mtime_ns, digest)
        self._pending.add(row)

    # ── write-back ────────────────────────────────────────────────────────
    def verify_integrity(self) -> str | None:
        """
        Detect external modification to file cache since load.

        Returns
        ------
            error string, or None.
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

    def save_updates(self, csv_path: Path, sep: str | None = None) -> int:
        """Append newly computed digests to *csv_path*.  Returns rows written."""
        pending = self._pending.consume()
        if not pending:
            return 0
        rows = ([row.get(c, '') for c in self._schema.columns] for row in pending)
        n = append_cache_csv(csv_path, self._schema.columns, rows, sep or self._sep)
        self._remember_file_state(csv_path)
        return n

    def write_all(self, csv_path: Path, algo: str, sep: str | None = None) -> int:
        """Write every known digest to *csv_path*, atomically.  Returns rows written.

        The hash column is named after *algo* so the result is self-describing.
        Only dirrift's four columns are emitted: extra columns of a foreign cache
        (owner, atime …) are not carried over, as are rows this loader could not parse.
        """
        self._pending.consume()          # record() already merged them into _map
        rows = ((path, digest, size, mtime_ns)
                for (path, size), (mtime_ns, digest) in self._map.items())
        n = write_cache_csv(csv_path, cache_columns(algo), rows, sep or self._sep)
        self._remember_file_state(csv_path)
        return n

    def _remember_file_state(self, csv_path: Path) -> None:
        try:
            st = csv_path.stat()
        except OSError:
            return
        self._original_size = st.st_size
        self._original_mtime_ns = st.st_mtime_ns

    # ── algorithm verification ────────────────────────────────────────────

    def check_algo(self, algo: str, *, samples: int = 5,
                   max_bytes: int = 4 * MIB, scan_limit: int = 5000) -> AlgoCheck:
        """Validate that this cache's digests were produced by *algo*."""
        prober = CacheAlgoProber(self._map, self._schema.algo_hint, self._keys, self._mtimes)
        return prober.check(algo, samples=samples, max_bytes=max_bytes, scan_limit=scan_limit)

    def __len__(self) -> int:
        return len(self._map)

    def __bool__(self) -> bool:
        # An empty-but-valid cache is still a cache.
        return True
