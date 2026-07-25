#!/usr/bin/env python3
# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# All rights reserved.
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This file is part of dirrift.
# Original author: Charly Rousseau (https://github.com/crousseau)
# Repository: https://gitlab.com/icm-institute/renier/public/dirrift
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""dirrift — parallel binary folder diff TUI.

Compare two directory trees side-by-side with parallel checksumming.
Inspired by meld, ncdu and tig.

Usage:
    python dirrift.py [options] <left> <right>
    python dirrift.py --make-cache OUT.csv [options] <dir> [<dir2>]

Options:
    -H, --hash ALGO       hash algorithm: xxh64 xxh128 md5 sha1 sha256
    -n, --dry-run         read-only mode — mutations disabled  (ncdu -r)
    -x, --same-fs         do not cross filesystem boundaries   (ncdu -x)
    -j, --jobs N          worker threads (0=auto, negative=cpu−N)
    --chunk-size N        hash read chunk in bytes (default 1 MiB)
    --cache PATH          CSV with pre-computed hashes (must match --hash algo)
    --cache-sep CHAR      separator for cache CSV (default: ;)
    --cache-root DIR      prepend to file paths in cache CSV
    --update-cache        append newly computed hashes to cache file
    --make-cache OUTFILE  hash directory/ies → write cache CSV, then exit
    -i, --show-identical  show identical files on startup

Keys  (see also: ? in-app):
    j / k / ↑ / ↓   navigate rows
    g / G            jump to top / bottom           (tig)
    space            toggle mark on current row
    Shift+↓ / J      mark + move down               (ranger)
    Shift+↑ / K      mark + move up                 (ranger)
    u                unmark all
    d                delete marked/selected from LEFT
    D                delete marked/selected from RIGHT
    c                copy marked/selected to missing side
    i                toggle identical files
    s / S            cycle sort column / reverse
    r                re-scan both directories        (ncdu)
    ?                help overlay                    (tig)
    q                quit
"""
from __future__ import annotations

import argparse
import difflib
import functools
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
from functools import partial
from pathlib import Path
from typing import NamedTuple

import polars as pl
from rich.syntax import Syntax

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, ScrollableContainer
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Header, Label, Static, Input, LoadingIndicator, ListView, \
    ListItem

__version__   = '0.1.0'
__author__    = 'Charly Rousseau <charly.rousseau@icm-institute.org>'
__copyright__ = 'Copyright (c) 2026 Charly Rousseau'

# ── constants ────────────────────────────────────────────────────────────────
SIZE_UNITS      = ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB')
SIZE_BASE       = 1024
DEFAULT_CSV_SEP = ';'
HASH_ALGOS      = ('xxh64', 'xxh128', 'md5', 'sha1', 'sha256')
DEFAULT_HASH    = 'xxh64'
CACHE_COLUMNS   = ('file', 'hash', 'size_bytes', 'mtime')
COL_KEYS        = ('col_status', 'col_path', 'col_lsize', 'col_rsize', 'col_lmtime', 'col_rmtime')


# ── debug log (survives Textual's stream hijacking) ──────────────────────────
_DBG = open('/tmp/dirrift.log', 'w')

def dbg(msg: str) -> None:
    _DBG.write(msg + '\n')
    _DBG.flush()


# ── semantic styling ─────────────────────────────────────────────────────────
class Sty(Enum):
    """Semantic colour roles — no raw colour strings outside _THEMES."""
    OK = auto(); WARN = auto(); ERR = auto(); INFO = auto()
    MUTED = auto(); ACCENT = auto()
    ST_SAME = auto(); ST_DIFF = auto(); ST_LEFT = auto(); ST_RIGHT = auto()

_THEMES: dict[str, dict[Sty, str]] = {
    'dark': {
        Sty.OK: 'green', Sty.WARN: 'yellow', Sty.ERR: 'red',
        Sty.INFO: 'blue', Sty.MUTED: 'dim', Sty.ACCENT: 'bold',
        Sty.ST_SAME: 'dim', Sty.ST_DIFF: 'bold yellow',
        Sty.ST_LEFT: 'bold cyan', Sty.ST_RIGHT: 'bold medium_purple',
    },
    'light': {
        Sty.OK: 'dark_green', Sty.WARN: 'dark_orange', Sty.ERR: 'red3',
        Sty.INFO: 'dark_blue', Sty.MUTED: 'dim', Sty.ACCENT: 'bold',
        Sty.ST_SAME: 'dim', Sty.ST_DIFF: 'bold dark_orange',
        Sty.ST_LEFT: 'bold dark_cyan', Sty.ST_RIGHT: 'bold purple',
    },
}

_active_theme: dict[Sty, str] = _THEMES['dark']

def set_theme(name: str) -> None:
    global _active_theme
    _active_theme = _THEMES[name]

def sty(role: Sty) -> str:
    """Raw Rich style string for *role* — use with ``Text(style=…)``."""
    return _active_theme[role]

def styled(text: str, role: Sty) -> str:
    """Wrap *text* in Rich markup for the given semantic *role*."""
    s = _active_theme[role]
    return f'[{s}]{text}[/{s}]'

_TEXTUAL_TO_PYGMENTS = {
    'textual-dark':     'ansi_dark',
    'textual-light':    'ansi_light',
    'nord':             'nord',
    'gruvbox':          'gruvbox-dark',
    'dracula':          'dracula',
    'monokai':          'monokai',
    'tokyo-night':      'one-dark',
    'catppuccin-mocha': 'one-dark',
    'solarized-light':  'solarized-light',
    'solarized-dark':   'solarized-dark',
}
_PYGMENTS_FALLBACK = 'ansi_dark'

def _pygments_theme(app: App) -> str:
    name = getattr(app, 'theme', None)
    return _TEXTUAL_TO_PYGMENTS.get(name, _PYGMENTS_FALLBACK)

#############


def _builtin_diff(left: Path, right: Path) -> str:
    """Unified diff using stdlib — no external tools needed."""
    try:
        l_lines = left.read_text(errors='replace').splitlines(keepends=True)
        r_lines = right.read_text(errors='replace').splitlines(keepends=True)
        return ''.join(difflib.unified_diff(l_lines, r_lines, fromfile=str(left), tofile=str(right)))
    except OSError as e:
        return f'read error: {e}'


# ── hash algorithm registry ─────────────────────────────────────────────────
def make_hasher(algo: str):
    """Create a fresh hasher for *algo*.  Raises on missing dependency."""
    if algo.startswith('xxh'):
        import xxhash
        return getattr(xxhash, algo)()
    return hashlib.new(algo)


# ── domain model ─────────────────────────────────────────────────────────────

class ViewMode(str, Enum):
    LIST = 'list'
    TREE = 'tree'

class Side(str, Enum):
    """Which tree a mutation targets."""
    LEFT  = 'left'
    RIGHT = 'right'

    @property
    def label(self) -> str:
        return self.value.upper()


class ScannedFile(NamedTuple):
    """One file discovered during a directory walk."""
    path:     Path
    size:     int    # bytes  (-1 on stat error)
    mtime:    float  # epoch seconds   (st_mtime  — for display)
    mtime_ns: int    # epoch nanosecs  (st_mtime_ns — for cache key)


class FileStatus(Enum):
    IDENTICAL  = 'identical'
    DIFFERENT  = 'different'
    LEFT_ONLY  = 'left_only'
    RIGHT_ONLY = 'right_only'


STATUS_STYLE: dict[FileStatus, Sty] = {
    FileStatus.IDENTICAL:  Sty.ST_SAME,
    FileStatus.DIFFERENT:  Sty.ST_DIFF,
    FileStatus.LEFT_ONLY:  Sty.ST_LEFT,
    FileStatus.RIGHT_ONLY: Sty.ST_RIGHT,
}
STATUS_ICON = {
    FileStatus.IDENTICAL:  '≡ SAME ',
    FileStatus.DIFFERENT:  '≠ DIFF ',
    FileStatus.LEFT_ONLY:  '← LEFT ',
    FileStatus.RIGHT_ONLY: '→ RIGHT',
}
STATUS_ORDER = {
    FileStatus.DIFFERENT: 0, FileStatus.LEFT_ONLY: 1,
    FileStatus.RIGHT_ONLY: 2, FileStatus.IDENTICAL: 3,
}

SORT_KEYS = [
    ('status',      'Status'),
    ('path',        'Path'),
    ('left_size',   'L Size'),
    ('right_size',  'R Size'),
    ('left_mtime',  'L mtime'),
    ('right_mtime', 'R mtime'),
]

# ── constants for the bar ────────────────────────────────────────────
BAR_WIDTH = 30
BAR_STYLES: dict[FileStatus, tuple[Sty, str]] = {
    FileStatus.IDENTICAL:  (Sty.ST_SAME,  '░'),
    FileStatus.DIFFERENT:  (Sty.ST_DIFF,  '█'),
    FileStatus.LEFT_ONLY:  (Sty.ST_LEFT,  '█'),
    FileStatus.RIGHT_ONLY: (Sty.ST_RIGHT, '█'),
}
BAR_ORDER = (FileStatus.DIFFERENT, FileStatus.LEFT_ONLY,
             FileStatus.RIGHT_ONLY, FileStatus.IDENTICAL)

TREE_COLUMNS = [
    ('Name', 60),
    ('Status', 20),
]

DIFF_TOOL_ENV        = 'DIRRIFT_DIFF'
DIFF_TOOL_CANDIDATES = ('delta', 'meld', 'code --diff', 'nvim -d', 'vimdiff', 'diff')
_GUI_PROGS = frozenset({'meld', 'kdiff3', 'bcompare', 'code', 'codium', 'opendiff', 'winmerge', 'p4merge'})
_TUI_PROGS = frozenset({'delta', 'vimdiff', 'nvim', 'vim', 'nvi'})


@dataclass
class FileEntry:
    """One logical file appearing in at least one of the two trees."""
    rel_path:    str
    status:      FileStatus
    left_path:   Path | None  = None
    right_path:  Path | None  = None
    left_size:   int | None   = None
    right_size:  int | None   = None
    left_mtime:  float | None = None
    right_mtime: float | None = None

    def side_path(self, side: Side) -> Path | None:
        return self.left_path if side is Side.LEFT else self.right_path

    def side_size(self, side: Side) -> int | None:
        return self.left_size if side is Side.LEFT else self.right_size

    def side_mtime(self, side: Side) -> float | None:
        return self.left_mtime if side is Side.LEFT else self.right_mtime

    def set_side(self, side: Side, *, path: Path | None = ..., size: int | None = ..., mtime: float | None = ...):
        """Set one side's fields.  Pass only what you want to change (... = keep)."""
        if side is Side.LEFT:
            if path is not ...: self.left_path = path
            if size is not ...: self.left_size = size
            if mtime is not ...: self.left_mtime = mtime
        else:
            if path is not ...: self.right_path = path
            if size is not ...: self.right_size = size
            if mtime is not ...: self.right_mtime = mtime

    @classmethod
    def from_scan(cls, rel: str, status: FileStatus,
                  left: ScannedFile | None = None, right: ScannedFile | None = None) -> FileEntry:
        """Build from optional left/right scan results."""
        return cls(
            rel_path=rel, status=status,
            left_path   = left.path  if left  else None,
            right_path  = right.path if right else None,
            left_size   = left.size  if left  else None,
            right_size  = right.size if right else None,
            left_mtime  = left.mtime if left  else None,
            right_mtime = right.mtime if right else None,
        )

@dataclass
class DirNode:
    """Virtual row representing a directory in tree mode."""
    rel_path: str
    depth: int
    counts: Counter

    @property
    def name(self) -> str:
        return self.rel_path.rsplit('/', 1)[-1] if '/' in self.rel_path else self.rel_path


@dataclass
class BatchTask:
    """One unit of work for _run_batch.  execute() does I/O; on_success() mutates the entry."""
    entry:       FileEntry
    check_path:  Path
    check_size:  int | None
    check_mtime: float | None
    execute:     Callable[[], None]
    on_success:  Callable[[], None]
    label:       str = ''


# ── helpers ──────────────────────────────────────────────────────────────────
def fmt_size(n: int | None) -> str:
    """Human-readable size using binary units."""
    if n is None or n < 0:
        return '-'
    val = float(n)
    for unit in SIZE_UNITS[:-1]:
        if abs(val) < SIZE_BASE:
            return f'{val:.1f} {unit}'
        val /= SIZE_BASE
    return f'{val:.1f} {SIZE_UNITS[-1]}'


def fmt_mtime(ts: float | None) -> str:
    """Human-readable mtime.  Returns '-' for None/zero."""
    if ts is None or ts <= 0:
        return '-'
    return datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M')


def resolve_workers(n: int) -> int:
    """Resolve worker count.  0 = auto, negative = cpu_count − |n|."""
    cpus = os.cpu_count() or 4
    if n < 0:
        return max(cpus + n, 1)
    return cpus if n == 0 else n


def _on_device(path: Path, dev: int) -> bool:
    """True when *path* lives on filesystem device *dev*."""
    try:
        return path.stat().st_dev == dev
    except OSError:
        return False


# ── hash cache ───────────────────────────────────────────────────────────────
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


def _mutates(fn):
    """Decorator for FileOps methods that modify disk. Gates on dry_run."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        if self._dry_run:
            raise RuntimeError(f'dry-run mode — {fn.__name__} disabled')
        return fn(self, *args, **kwargs)
    return wrapper


# ── file operations ( sole class that mutates disk) ─────────────────────
class FileOps:
    """Encapsulates every disk-mutating operation.

    Only methods on this class may delete / move / write files.
    Methods decorated with ``@_mutates`` raise ``RuntimeError`` in dry-run mode.
    """

    def __init__(self, *, dry_run: bool = False):
        self._dry_run = dry_run

    @property
    def dry_run(self) -> bool:
        return self._dry_run

    def preflight(self, path: Path, expected_size: int | None = None,
                  expected_mtime: float | None = None) -> str | None:
        """Verify file exists and hasn't changed.  Returns error string or None."""
        try:
            st = path.stat()
        except OSError:
            return f'gone: {path.name}'
        if expected_size is not None and st.st_size != expected_size:
            return f'size changed: {path.name} ({expected_size} → {st.st_size})'
        if expected_mtime is not None and abs(st.st_mtime - expected_mtime) > 0.01:
            return f'mtime changed: {path.name}'
        return None

    @_mutates
    def delete(self, path: Path) -> None:
        """Unlink *path*.  ⚠ DISK MUTATION."""
        path.unlink()

    @_mutates
    def copy(self, src: Path, dst: Path, verify_hash: str | None = None) -> None:
        """Copy *src* → *dst* with verification.  ⚠ DISK MUTATION."""
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + '.dirrift_tmp')
        try:
            shutil.copy2(src, tmp)
            src_st = src.stat()
            tmp_st = tmp.stat()
            if src_st.st_size != tmp_st.st_size:
                raise OSError(f'size mismatch: src={src_st.st_size} dst={tmp_st.st_size}')
            if verify_hash:
                src_h = hash_file(src, verify_hash)
                dst_h = hash_file(tmp, verify_hash)
                if src_h != dst_h:
                    raise OSError(f'hash mismatch after copy: {src_h} != {dst_h}')
            tmp.rename(dst)
        finally:
            tmp.unlink(missing_ok=True)

    @_mutates
    def keep_both(self, left: Path, right: Path, verify_hash: str | None = None) -> tuple[Path, Path]:
        """
        Rename both versions with side suffixes, copy to both sides.

        .. HINT::
            This is for the I'll deal with this later. Let's first merge so I can
            remove one of the copies kind of situation

        Returns (left_new_name, right_new_name).
        ⚠ DISK MUTATION — 2 renames + 2 copies.
        """
        def _suffixed(p: Path, tag: str) -> Path:
            return p.with_name(f'{p.stem}.{tag}{p.suffix}')

        l_tagged = _suffixed(left, 'LEFT')
        r_tagged = _suffixed(right, 'RIGHT')

        # rename originals
        left.rename(l_tagged)
        right.rename(r_tagged)

        # cross-copy so both sides have both versions
        self.copy(l_tagged, r_tagged.parent / l_tagged.name, verify_hash=verify_hash)
        self.copy(r_tagged, l_tagged.parent / r_tagged.name, verify_hash=verify_hash)

        return l_tagged, r_tagged


# ── hashing (read-only) ─────────────────────────────────────────────────────
def hash_file(path: Path, algo: str, chunk: int = 1 << 20) -> str:
    """Hash *path* in *chunk*-byte reads.  Returns hex digest or error sentinel."""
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

# ── Show diffs ─────────────────────────────────────────────────────

def find_diff_tool() -> str | None:
    """First: env var.  Then: first available candidate."""
    tool = os.environ.get(DIFF_TOOL_ENV)
    if tool:
        return tool
    for t in DIFF_TOOL_CANDIDATES:
        if shutil.which(t.split()[0]):
            return t
    return None

def available_diff_tools() -> list[str]:
    return [t for t in DIFF_TOOL_CANDIDATES if shutil.which(t.split()[0])]


# ── directory scanning (read-only) ───────────────────────────────────────────
def scan_directory(root: Path, *, same_fs: bool = False, exclude: Path | None = None) -> dict[str, ScannedFile]:
    """Walk *root*, return ``{relative_path: ScannedFile}``.  Skips dot-entries."""
    root_dev = root.stat().st_dev if same_fs else None
    excl = exclude.resolve() if exclude else None
    out: dict[str, ScannedFile] = {}
    for dirpath, dirs, files in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
        if root_dev is not None:
            dirs[:] = [d for d in dirs if _on_device(dp / d, root_dev)]
        if excl:
            dirs[:] = [d for d in dirs if (dp / d).resolve() != excl]
        for name in sorted(files):
            if name.startswith('.'):
                continue
            p = dp / name
            rel = str(p.relative_to(root))
            try:
                st = p.stat()
                out[rel] = ScannedFile(p, st.st_size, st.st_mtime, st.st_mtime_ns)
            except OSError:
                out[rel] = ScannedFile(p, -1, 0.0, 0)
    return out


# ── comparison (read-only) ───────────────────────────────────────────────────

def _detect_overlap(left: Path, right: Path) -> tuple[Path | None, Path | None]:
    """Detect if one dir is inside the other.

    Returns (exclude_from_left_scan, exclude_from_right_scan).
    """
    lr, rr = left.resolve(), right.resolve()
    try:
        rr.relative_to(lr)
        return rr, None  # right is inside left
    except ValueError:
        pass
    try:
        lr.relative_to(rr)
        return None, lr  # left is inside right
    except ValueError:
        pass
    return None, None

def compare_directories(left: dict[str, ScannedFile], right: dict[str, ScannedFile],
                        algo: str, workers: int, chunk: int = 1 << 20,
                        cache: HashCache | None = None,
                        progress_cb: Callable[[int, int, str], None] | None = None,
                        cancel: threading.Event | None = None) -> list[FileEntry]:
    """Compare two scanned trees.  Same-size files are hashed in parallel."""
    entries, to_hash = _classify_entries(left, right)
    if to_hash:
        _hash_and_update(entries, to_hash, algo, workers, chunk, cache, progress_cb, cancel)
    return sorted(entries.values(), key=lambda e: (STATUS_ORDER[e.status], e.rel_path))


def _classify_entries(left: dict[str, ScannedFile], right: dict[str, ScannedFile]) -> \
        tuple[dict[str, FileEntry], list[tuple[Side, str, ScannedFile]]]:
    """Bucket every relative path; queue same-size pairs for hashing."""
    entries: dict[str, FileEntry] = {}
    to_hash: list[tuple[Side, str, ScannedFile]] = []

    for rel in sorted(set(left) | set(right)):
        lf, rf = left.get(rel), right.get(rel)

        if lf and rf:
            if lf.size == rf.size:
                status = FileStatus.IDENTICAL      # tentative — hash will confirm
                to_hash.extend([(Side.LEFT, rel, lf), (Side.RIGHT, rel, rf)])
            else:
                status = FileStatus.DIFFERENT       # sizes differ — no hash needed
        elif lf:
            status = FileStatus.LEFT_ONLY
        else:
            status = FileStatus.RIGHT_ONLY

        entries[rel] = FileEntry.from_scan(rel, status, lf, rf)
    return entries, to_hash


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


# ── cache generation (standalone mode) ───────────────────────────────────────
def generate_cache(dirs: list[Path], output: Path, algo: str, workers: int,
                   chunk: int, sep: str, same_fs: bool) -> None:
    """Scan directories, hash all files in parallel, write cache CSV."""
    all_files: list[ScannedFile] = []
    for d in dirs:
        print(f'Scanning {d} …', file=sys.stderr)
        tree = scan_directory(d, same_fs=same_fs)
        all_files.extend(tree.values())
        print(f'  {len(tree):,} files', file=sys.stderr)

    total = len(all_files)
    if not total:
        print('Nothing to hash.', file=sys.stderr)
        return
    print(f'Hashing {total:,} files ({algo}, {workers} threads) …', file=sys.stderr)

    done_n, lock = [0], threading.Lock()

    def _task(sf: ScannedFile) -> tuple[str, ...] | None:
        digest = hash_file(sf.path, algo, chunk)
        with lock:
            done_n[0] += 1
            n = done_n[0]
        if n % 500 == 0 or n == total:
            pct = int(n / total * 100) if total else 100
            print(f'\r  {n:,}/{total:,} ({pct}%)',
                  end='', file=sys.stderr, flush=True)
        if digest.startswith('\x00'):
            return None
        return (str(sf.path), digest, str(sf.size), f'{sf.mtime:.1f}')

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = [r for r in pool.map(_task, all_files) if r is not None]

    print(file=sys.stderr)  # newline after progress

    with open(output, 'w') as fh:
        fh.write(sep.join(CACHE_COLUMNS) + '\n')
        for row in results:
            fh.write(sep.join(row) + '\n')
    print(f'Wrote {len(results):,} entries → {output}', file=sys.stderr)


# ── TUI help text ────────────────────────────────────────────────────────────
HELP_TEXT = '''\
[b]dirrift — Keyboard Reference[/b]

[b]Navigation[/b]
  ↑ / k           move up
  ↓ / j           move down
  g               jump to top
  G               jump to bottom

[b]Selection[/b]
  space           toggle mark on current row
  Shift+↓ / J     mark + move down    (ranger)
  Shift+↑ / K     mark + move up      (ranger)
  u               unmark all

[b]Search & Filter[/b]
  /               search — jump to match         (vim/less)
  n / N           next / previous match
  f               filter — hide non-matching rows (htop)

[b]Actions[/b]  (marked rows, or current if none marked)
  d               delete from LEFT side
  D               delete from RIGHT side
  c               copy to the side where file is missing
  <               resolve: keep RIGHT, overwrite left
  >               resolve: keep LEFT, overwrite right

[b]Display[/b]
  i               toggle hide/show same files
  t               toggle tree / list view
  s               cycle sort column
  S               reverse sort direction

[b]Tree mode[/b]
  ← / left        collapse dir / goto parent
  → / right       expand dir
  E               expand all
  C               collapse all

[b]Other[/b]
  r               re-scan both directories
  ?               this help
  q               quit

Press any key to close.\
'''


# ── TUI — modal screens ─────────────────────────────────────────────────────
class HelpScreen(ModalScreen):
    """Overlay with keybinding reference — press any key to close."""
    DEFAULT_CSS = '''
    HelpScreen { align: center middle; }
    #help-box { background: $surface; border: round $accent; padding: 1 3; width: 56; height: auto; }
    '''

    def compose(self) -> ComposeResult:
        with Vertical(id='help-box'):
            yield Static(HELP_TEXT)

    def on_key(self, _event) -> None:
        self.dismiss()


class ConfirmScreen(ModalScreen):
    """Generic yes/no confirmation dialog for delete, copy, batch ops."""
    DEFAULT_CSS = '''
    ConfirmScreen { align: center middle; }
    #dialog    { background: $surface; border: double $warning; padding: 1 3;
                 width: 90; max-width: 95%; height: auto; max-height: 80vh; }
    #detail    { color: $warning; margin: 1 0; }
    #file-list { height: auto; max-height: 20; border: solid $primary-darken-2;
                 margin: 1 0; padding: 0 1; overflow-y: auto; }
    #file-list Static { color: $text-muted; }
    #buttons   { align-horizontal: right; margin-top: 1; }
    Button     { margin-left: 2; }
    '''

    def __init__(self, title: str, detail: str = '', action: str = 'Confirm', paths: list[str] | None = None) -> None:
        super().__init__()
        self._title = title
        self._detail = detail
        self._action_label = action
        self._paths = paths or []

    def compose(self) -> ComposeResult:
        with Vertical(id='dialog'):
            yield Label(f'⚠  {self._title}')
            if self._detail:
                yield Label(self._detail, id='detail')
            if self._paths:
                with ScrollableContainer(id='file-list'):
                    for p in self._paths:
                        yield Static(str(p))
            with Horizontal(id='buttons'):
                yield Button('Cancel', id='cancel', variant='default')
                yield Button(self._action_label, id='confirm', variant='error')

    @on(Button.Pressed, '#confirm')
    def _yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, '#cancel')
    def _no(self) -> None:
        self.dismiss(False)


class LoadingScreen(ModalScreen):
    """Non-interactive overlay shown during long operations."""
    DEFAULT_CSS = '''
    LoadingScreen { align: center middle; }
    #loading-box  { background: $surface; border: round $accent;
                    padding: 1 3; width: 50; height: auto; text-align: center; }
    #loading-msg  { margin-bottom: 1; }
    LoadingIndicator { height: 3; }
    '''

    def __init__(self, message: str = 'Loading…') -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        with Vertical(id='loading-box'):
            yield Static(f'⏳  {self._message}', id='loading-msg')
            yield LoadingIndicator()

    def update_message(self, msg: str) -> None:
        self.query_one('#loading-msg', Static).update(f'⏳  {msg}')


class InputModal(ModalScreen[str]):
    """Reusable single-line input modal."""
    BINDINGS = [Binding('escape', 'cancel', 'Cancel')]

    DEFAULT_CSS = '''
    InputModal { align: center middle; }
    InputModal > Vertical { width: 60; height: auto; border: thick $accent; padding: 1 2; background: $surface; }
    '''

    def __init__(self, title: str, current: str = '', hint: str = '') -> None:
        super().__init__()
        self._title = title
        self._current = current
        self._hint = hint

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(f'[b]{self._title}[/b]')
            yield Input(value=self._current, placeholder='pattern…', id='modal_input')
            yield Static(f'[dim]{self._hint}[/dim]')

    def on_mount(self) -> None:
        self.query_one('#modal_input', Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(self._current)


class ScanOverlay(Vertical):
    """Semi-transparent overlay shown during scanning."""
    DEFAULT_CSS = '''
    ScanOverlay {display: none; width: 100%; height: 100%; layer: overlay; align: center middle;
                 background: $surface 80%;}
    #scan-box {width: auto; min-width: 70; max-width: 90%; height: auto;
               border: round $accent; background: $surface; padding: 1 3; align: center middle;}
    #scan-title   { text-align: center; width: 100%; margin-bottom: 1; text-style: bold; color: $text; }
    #scan-bar     { text-align: center; width: 100%; color: $text; }
    #scan-detail  { text-align: center; width: 100%; color: $text-muted; }
    #scan-box LoadingIndicator { height: 3; min-height: 3; width: 100%; }
    '''

    def compose(self) -> ComposeResult:
        with Vertical(id='scan-box'):
            yield Static('⏳ Scanning…', id='scan-title')
            yield Static('', id='scan-bar')
            yield Static('', id='scan-detail')
            yield LoadingIndicator()

    def set_phase(self, title: str, bar: str = '', detail: str = '') -> None:
        self.query_one('#scan-title', Static).update(title)
        self.query_one('#scan-bar', Static).update(bar)
        self.query_one('#scan-detail', Static).update(detail)


class DiffToolScreen(ModalScreen[str | None]):
    """Pick or type a diff tool, then launch it against two files."""
    BINDINGS = [Binding('escape', 'action_cancel', 'Cancel')]
    DEFAULT_CSS = '''
    DiffToolScreen { align: center middle; }
    #dt-dialog { background: $surface; border: round $accent; padding: 1 3; width: 70; height: auto; }
    #dt-list   { height: auto; max-height: 8; border: solid $primary-darken-2; margin: 1 0; }
    #buttons   { align-horizontal: right; margin-top: 1; }
    Button     { margin-left: 2; }
    '''

    def __init__(self, left: Path, right: Path) -> None:
        super().__init__()
        self._left  = left
        self._right = right
        self._auto  = find_diff_tool()
        self._tools = available_diff_tools()

    def compose(self) -> ComposeResult:
        auto_label = f'auto: {self._auto}' if self._auto else 'auto (none found)'
        with Vertical(id='dt-dialog'):
            yield Static(f'{styled("Diff:", Sty.ACCENT)} {self._left.name}  ↔  {self._right.name}')
            yield Input(value=self._auto or '', placeholder='diff command…', id='dt-input')
            if self._tools:
                yield Static(styled('Available tools (click to select):', Sty.MUTED))
                yield ListView(ListItem(Label(auto_label), name=self._auto or ''),
                               *[ListItem(Label(t), name=t) for t in self._tools],
                               id='dt-list')
            with Horizontal(id='buttons'):
                yield Button('Cancel', id='cancel', variant='default')
                yield Button('Launch', id='launch', variant='primary')

    def on_mount(self) -> None:
        self.query_one('#dt-input', Input).focus()

    @on(ListView.Selected, '#dt-list')
    @on(ListView.Highlighted, '#dt-list')
    def _pick(self, event: ListView.Selected | ListView.Highlighted) -> None:
        """Update input as list cursor moves; either arrow keys or click."""
        if event.item is None:
            return
        self.query_one('#dt-input', Input).value = event.item.name or ''
    @on(Button.Pressed, '#launch')
    def _launch(self) -> None:
        self.dismiss(self.query_one('#dt-input', Input).value.strip() or None)

    @on(Button.Pressed, '#cancel')
    def action_cancel(self) -> None:
        self.dismiss(None)


class DiffOutputScreen(ModalScreen):
    """Scrollable syntax-highlighted diff output."""
    BINDINGS = [Binding('q', 'dismiss', 'Close'), Binding('escape', 'dismiss', 'Close')]
    DEFAULT_CSS = '''
    DiffOutputScreen { align: center middle; }
    #diff-outer  { width: 95%; height: 85vh; border: round $accent; background: $surface; padding: 0 1; }
    #diff-scroll { height: 1fr; }
    '''

    def __init__(self, content: str, left: Path, right: Path) -> None:
        super().__init__()
        self._content = content
        self._left    = left
        self._right   = right

    def compose(self) -> ComposeResult:
        n_lines = self._content.count('\n')
        header  = (f'{styled(self._left.name, Sty.ST_LEFT)}  ↔  {styled(self._right.name, Sty.ST_RIGHT)}'
                   f'  {styled(f"{n_lines} lines", Sty.MUTED)}')
        syntax = Syntax(self._content, 'diff', theme=_pygments_theme(self.app), line_numbers=True, word_wrap=False)
        with Vertical(id='diff-outer'):
            yield Static(header)
            with ScrollableContainer(id='diff-scroll'):
                yield Static(syntax)
            yield Static(styled('[q] close', Sty.MUTED))


# ── TUI — main app ──────────────────────────────────────────────────────────
class DirRift(App):
    """Textual app for parallel folder comparison with optional deletion.

    All disk mutations are delegated to ``FileOps``.
    """
    TITLE = 'DirRift'
    SUB_TITLE = 'parallel binary diff'

    CSS = '''
    Screen     { layers: base overlay; }
    #info_bar  { height: 2; background: $primary-darken-3; padding: 0 1; }
    #info_bar_paths { height: 1; content-align: left middle; }
    #info_bar_meta  { height: 1; content-align: left middle; background: $primary-darken-2; }
    #summary_bar { height: 1; background: $primary-darken-1; padding: 0 1; content-align: left middle; }
    DataTable  { height: 1fr; }
    '''

    BINDINGS = [
        Binding('d',                 'del_left',            'Del Left'),
        Binding('D',                 'del_right',           'Del Right'),
        Binding('c',                 'copy_missing',        'Copy→Missing'),
        Binding('less_than_sign',    'resolve_right',       '←Overwrite'),
        Binding('greater_than_sign', 'resolve_left',        '→Overwrite'),
        Binding('b',                 'keep_both',           'Keep Both'),
        Binding('o',                 'open_diff',           'Diff'),
        Binding('i',                 'toggle_same',         'Show/Hide ≡'),
        Binding('slash',             'search',              'Search'),
        Binding('f',                 'filter',              'Filter'),
        Binding('n',                 'search_next',         'Next match'),
        Binding('N',                 'search_prev',         'Prev match'),
        Binding('s',                 'sort_next',           'Sort'),
        Binding('r',                 'rescan',              'Rescan'),
        Binding('j',                 'cursor_down',         '↓',        show=False),
        Binding('k',                 'cursor_up',           '↑',        show=False),
        Binding('g',                 'goto_top',            'Top',      show=False),
        Binding('G',                 'goto_bottom',         'Bot',      show=False),
        Binding('J',                 'mark_down',           'Mark↓',    show=False),
        Binding('K',                 'mark_up',             'Mark↑',    show=False),
        Binding('shift+down',        'mark_down',           'Mark↓',    show=False),
        Binding('shift+up',          'mark_up',             'Mark↑',    show=False),
        Binding('S',                 'sort_reverse',        'Sort Rev', show=False),
        Binding('space',             'toggle_mark',         'Mark',     show=False),
        Binding('u',                 'unmark_all',          'Unmark',   show=False),
        Binding('t',                 'toggle_view',         'Tree/list'),
        Binding('left',              'collapse_node',       'Collapse', show=False),
        Binding('right',             'expand_node',         'Expand',   show=False),
        Binding('E',                 'expand_all',          'Expand all', show=False),
        Binding('C',                 'collapse_all',        'Collapse all', show=False),
        Binding('question_mark',     'help',                '?'),
        Binding('q',                 'quit',                'Quit'),
    ]

    # ── init ──────────────────────────────────────────────────────────────
    def __init__(self, opts: argparse.Namespace, file_ops: FileOps) -> None:
        super().__init__()
        self.left_dir      = opts.left.resolve()
        self.right_dir     = opts.right.resolve()
        self._algo         = opts.hash
        self._same_fs      = opts.same_fs
        self._chunk        = opts.chunk_size
        self._n_workers    = resolve_workers(opts.jobs)
        self._show_same    = opts.show_identical
        self._file_ops     = file_ops
        self._cancel       = threading.Event()
        self._update_cache = getattr(opts, 'update_cache', False)
        self._cache_path   = opts.cache
        self._cache_sep    = opts.cache_sep
        self._cache_root   = opts.cache_root
        self._cache: HashCache | None = None

        self._filter_pattern = ''
        self._search_pattern = ''

        self._all:     list[FileEntry] = []
        self._visible: list[DirNode | FileEntry] = []
        self._view_mode = ViewMode.LIST
        self._collapsed: set[str] = set()
        self._marked:  set[str]        = set()    # rel_paths of marked rows
        self._sort_col = 0                         # index into SORT_KEYS
        self._sort_rev = False
        self._excl_left, self._excl_right = _detect_overlap(self.left_dir, self.right_dir)

        dbg(f'init: L={self.left_dir}  R={self.right_dir}  '
            f'algo={self._algo}  workers={self._n_workers}  '
            f'dry_run={self._file_ops.dry_run}  cache={self._cache_path}')

    # ── layout ────────────────────────────────────────────────────────────
    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id='info_bar'):
            yield Static('', id='info_bar_paths')
            yield Static('', id='info_bar_meta')
        yield ScanOverlay(id='scan_overlay')
        yield DataTable(id='table', cursor_type='row', zebra_stripes=True)
        yield Static('Initialising…', id='summary_bar')
        yield Footer()

    # ── theme ─────────────────────────────────────────────────────────────
    def watch_dark(self, dark: bool) -> None:
        """React to Textual dark/light toggle."""
        set_theme('dark' if dark else 'light')
        if self._all:
            self._rebuild_table()
            self._show_summary()

    def _info_bar_paths(self) -> str:
        return f'{styled("L:", Sty.ACCENT)} {self.left_dir}   {styled("R:", Sty.ACCENT)} {self.right_dir}'

    def _info_bar_meta(self) -> str:
        parts = [styled(f'Hash algo: {self._algo}  {self._n_workers} threads', Sty.MUTED)]
        if self._file_ops.dry_run:
            parts.append(styled('DRY-RUN', Sty.ERR))
        if self._same_fs:
            parts.append(styled('SAME-FS', Sty.INFO))
        if self._excl_left or self._excl_right:
            excluded = self._excl_left or self._excl_right
            parts.append(styled(f'OVERLAP (excluding {excluded.name}/)', Sty.WARN))
        if self._cache:
            parts.append(styled(f'CACHE ({len(self._cache):,})', Sty.OK))
        if self._filter_pattern:
            parts.append(styled(f'/{self._filter_pattern}/', Sty.WARN))
        sort_name = SORT_KEYS[self._sort_col][1]
        sort_arrow = '▼' if self._sort_rev else '▲'
        parts.append(styled(f'sort: {sort_name} {sort_arrow}', Sty.MUTED))
        if self._marked:
            parts.append(styled(f'{len(self._marked)} marked', Sty.ACCENT))
        return '   '.join(parts)

    def _refresh_info_bar(self) -> None:
        self.query_one('#info_bar_paths', Static).update(self._info_bar_paths())
        self.query_one('#info_bar_meta', Static).update(self._info_bar_meta())

    def _show_scan_overlay(self, msg: str = '⏳ Scanning…') -> None:
        overlay = self.query_one('#scan_overlay', ScanOverlay)
        overlay.set_phase(msg)
        overlay.styles.display = 'block'

    def _hide_scan_overlay(self) -> None:
        self.query_one('#scan_overlay', ScanOverlay).styles.display = 'none'

    def on_mount(self) -> None:
        self._refresh_info_bar()
        self._setup_columns()
        self._start_scan()

    def _cache_stats(self, rich: bool = True) -> str:
        """Formatted cache hit/miss stats. Used in progress, summary, and debug."""
        if not self._cache:
            return ''
        h, m = self._cache.hits, self._cache.misses
        total = h + m
        if total == 0:
            return 'cache: no lookups'
        pairs = total // 2
        cached = h // 2
        pct = int(h / total * 100)
        if rich:
            return f'cache {styled(f"✓{cached}", Sty.OK)}/{pairs} pairs ({pct}%)'
        return f'cache ✓{cached}/{pairs} pairs ({pct}%)'

    # ── background scan ───────────────────────────────────────────────────
    @work(thread=True, exclusive=True)
    def _start_scan(self) -> None:
        # ── cache loading ─────────────────────────────────────────────
        if self._cache_path and self._cache is None:
            self.call_from_thread(self.push_screen,
                                  LoadingScreen(f'Loading cache: {self._cache_path.name}…'))
            self._cache = HashCache(self._cache_path, self._cache_sep,
                                    cache_root=self._cache_root, writable=self._update_cache)
            dbg(f'cache: {len(self._cache):,} entries')
            if not self._cache:
                dbg('WARNING: cache loaded but empty')
            self.call_from_thread(self._dismiss_loading, f'{len(self._cache):,} cached hashes loaded')

        self.call_from_thread(self._show_scan_overlay, '⏳ Scanning directories…')

        # ── detect overlap ────────────────────────────────────────────
        excl_left, excl_right = _detect_overlap(self.left_dir, self.right_dir)
        if excl_left or excl_right:
            dbg(f'overlap: excl_left={excl_left}  excl_right={excl_right}')

        # ── scan ──────────────────────────────────────────────────────
        self.call_from_thread(self._set_summary, '📁 Scanning left…')
        left = scan_directory(self.left_dir, same_fs=self._same_fs, exclude=excl_left)
        self.call_from_thread(self._set_summary, '📁 Scanning right…')
        right = scan_directory(self.right_dir, same_fs=self._same_fs, exclude=excl_right)
        dbg(f'scanned: L={len(left)}  R={len(right)}')

        # self._probe_cache(left)
        self._report_scan_counts(left, right)

        entries = compare_directories(left, right, self._algo, self._n_workers, self._chunk,
                                      cache=self._cache,
                                      progress_cb=lambda d, t, f='': self.call_from_thread(self._show_progress, d, t, f),
                                      cancel=self._cancel)

        dbg(f'done: {len(entries)} entries  {self._cache_stats(rich=False)}')
        self.call_from_thread(self._on_scan_complete, entries)

    def _probe_cache(self, left: dict[str, ScannedFile]) -> None:
        """Diagnostic: tries 5 cache lookups without contaminating hit/miss counters."""
        if not self._cache:
            return
        probe_hits = 0
        for rel, sf in list(left.items())[:5]:
            p = str(sf.path)
            ts = sf.mtime_ns / 1_000_000_000
            found = any(self._cache._map.get((p, sf.size, fmt)) for fmt in (str(ts), f'{ts:.1f}', str(int(ts))))
            if found:
                probe_hits += 1
            else:
                near = [k for k in list(self._cache._map)[:50_000] if k[0] == p]
                if near:
                    dbg(f'probe MISS: ours=({p!r}, {sf.size}, {f"{ts:.1f}"!r}) cache={near[0]!r}')
        dbg(f'probe: {probe_hits}/5 hits')

    def _dismiss_loading(self, msg: str) -> None:
        """Pop the LoadingScreen and update status bar."""
        if isinstance(self.screen, LoadingScreen):
            self.pop_screen()
        self._set_summary(msg)
        self._refresh_info_bar()

    def _report_scan_counts(self, left, right) -> None:
        n = len(set(left) | set(right))
        nh = sum(1 for r in set(left) & set(right) if left[r].size == right[r].size)
        self.call_from_thread(self._set_summary,
                              f'⚡ {n} paths — hashing {nh * 2} files ({self._algo}, {self._n_workers} threads)…')

    def _show_progress(self, done: int, total: int, current: str = '') -> None:
        pct = int(done / total * 100) if total else 100
        bar = '█' * (pct // 2) + '░' * (50 - pct // 2)
        cache_str = f'  {self._cache_stats()}' if self._cache else ''
        bar_text = f'[{bar}] {pct:3d}%  {done}/{total}{cache_str}'
        self._set_summary(f'⚡ {bar_text}  {styled(current, Sty.MUTED)}')
        self.query_one('#scan_overlay', ScanOverlay).set_phase('⏳ Hashing in progress', bar_text, styled(current, Sty.MUTED))

    def _on_scan_complete(self, entries: list[FileEntry]) -> None:
        self._all = entries
        self._marked.clear()

        if self._cache and not self._update_cache:
            err = self._cache.verify_integrity()
            if err:
                dbg(f'CACHE INTEGRITY FAIL: {err}')
                self._set_summary(styled(f'⚠ Cache modified externally: {err}', Sty.ERR))

        self._hide_scan_overlay()

        self._rebuild_table()
        cache_written = self._flush_cache_updates()
        self._show_summary(cache_written)

    def _flush_cache_updates(self) -> int:
        """Append newly computed hashes to cache file if --update-cache."""
        if not (self._update_cache and self._cache and self._cache_path):
            return 0
        n = self._cache.save_updates(self._cache_path)
        if n:
            dbg(f'flushed {n} new hashes to {self._cache_path}')
        return n

    def _show_summary(self, cache_written: int = 0) -> None:
        c = Counter(e.status for e in self._all)
        total = len(self._all)
        parts: list[str] = []
        if self._file_ops.dry_run:
            parts.append(styled('DRY-RUN', Sty.ERR))
        parts.append(f'{styled(f"{total:,}", Sty.ACCENT)} files:')
        parts.extend([
            styled(f'≠ {c[FileStatus.DIFFERENT]}', Sty.ST_DIFF),
            styled(f'← {c[FileStatus.LEFT_ONLY]}', Sty.ST_LEFT),
            styled(f'→ {c[FileStatus.RIGHT_ONLY]}', Sty.ST_RIGHT),
            styled(f'≡ {c[FileStatus.IDENTICAL]}', Sty.ST_SAME),
        ])
        parts.append(self._similarity_bar(c, total))
        subset = self._subset_relation()
        if subset:
            parts.append(subset)
        if self._cache:
            parts.append(styled(self._cache_stats(), Sty.OK))
        if cache_written:
            parts.append(styled(f'+{cache_written} cached', Sty.OK))
        self._set_summary('  '.join(parts))

    @staticmethod
    def _similarity_bar(counts: Counter, total: int) -> str:
        """Colored proportional bar showing status breakdown."""
        if total == 0:
            return ''
        parts: list[str] = []
        assigned = 0
        for i, status in enumerate(BAR_ORDER):
            n = counts.get(status, 0)
            if i < len(BAR_ORDER) - 1:
                width = round(n / total * BAR_WIDTH)
                assigned += width
            else:
                width = BAR_WIDTH - assigned  # last segment gets remainder
            if width > 0:
                role, char = BAR_STYLES[status]
                parts.append(styled(char * width, role))

        pct = int(counts.get(FileStatus.IDENTICAL, 0) / total * 100) if total else 0
        return ''.join(parts) + f' {pct}%≡'

    # ── table ─────────────────────────────────────────────────────────────
    def _rebuild_table(self) -> None:
        t = self.query_one(DataTable)
        cursor_row = t.cursor_row if t.row_count > 0 else 0
        t.clear()

        if self._view_mode is ViewMode.TREE:
            items = self._build_tree_items()
            self._visible = items
            row_fn = self._tree_row
        else:
            self._visible = [e for e in self._all if self._show_same or e.status != FileStatus.IDENTICAL]
            if self._filter_pattern:
                try:
                    rx = re.compile(self._filter_pattern, re.IGNORECASE)
                    self._visible = [e for e in self._visible if rx.search(e.rel_path)]
                except re.error:
                    # fall back to plain substring
                    needle = self._filter_pattern.lower()
                    self._visible = [e for e in self._visible if needle in e.rel_path.lower()]
            self._sort_visible()
            row_fn = self._entry_row

        for item in self._visible:
            marked = isinstance(item, FileEntry) and item.rel_path in self._marked
            key = f'dir:{item.rel_path}' if isinstance(item, DirNode) else item.rel_path
            t.add_row(*row_fn(item, marked), key=key)

        if self._visible:
            t.move_cursor(row=min(cursor_row, len(self._visible) - 1))
        self._refresh_info_bar()

    def _subset_relation(self) -> str | None:
        """Detect when one tree is a perfect subset of the other."""
        c = Counter(e.status for e in self._all)
        if c[FileStatus.DIFFERENT]:
            return None  # any diff breaks subset relation
        left_only, right_only = c[FileStatus.LEFT_ONLY], c[FileStatus.RIGHT_ONLY]
        if not left_only and not right_only:
            return styled('≡ IDENTICAL TREES', Sty.OK)
        if not left_only:
            return styled(f'L ⊆ R  (left is a subset, {right_only} extra in right)', Sty.ST_RIGHT)
        if not right_only:
            return styled(f'R ⊆ L  (right is a subset, {left_only} extra in left)', Sty.ST_LEFT)
        return None

    def _sort_visible(self) -> None:
        """Sort self._visible according to current sort column and direction."""
        if self._view_mode is ViewMode.TREE:
            return  # tree mode has its own ordering
        key_name = SORT_KEYS[self._sort_col][0]
        key_func = {
            'status':      lambda e: (STATUS_ORDER[e.status], e.rel_path),
            'path':        lambda e: e.rel_path.lower(),
            'left_size':   lambda e: (e.left_size  if e.left_size  is not None else -1),
            'right_size':  lambda e: (e.right_size if e.right_size is not None else -1),
            'left_mtime':  lambda e: (e.left_mtime  or 0.0),
            'right_mtime': lambda e: (e.right_mtime or 0.0),
        }[key_name]
        self._visible.sort(key=key_func, reverse=self._sort_rev)

    @staticmethod
    def _entry_row(entry: FileEntry, marked: bool = False) -> tuple[Text, ...]:
        s = sty(STATUS_STYLE[entry.status])
        if marked:
            s += ' reverse'
        mark = '▸' if marked else ' '
        return (
            Text(f'{mark}{STATUS_ICON[entry.status]}', style=s),
            Text(entry.rel_path, style=s),
            Text(fmt_size(entry.left_size),    justify='right', style=s),
            Text(fmt_size(entry.right_size),   justify='right', style=s),
            Text(fmt_mtime(entry.left_mtime),  style=s),
            Text(fmt_mtime(entry.right_mtime), style=s),
        )

    def _tree_row(self, item: DirNode | FileEntry, marked: bool = False) -> tuple[Text, ...]:
        if isinstance(item, DirNode):
            indent = '  ' * item.depth
            icon = '▶' if item.rel_path in self._collapsed else '▼'
            summary = self._dir_summary_text(item.counts)
            bold = sty(Sty.ACCENT)
            return (Text(summary, style=bold),
                    Text(f'{indent}{icon} {item.name}/', style=bold),
                    Text(''), Text(''), Text(''), Text(''))
        else:  # file
            s = sty(STATUS_STYLE[item.status])
            if marked:
                s += ' reverse'
            mark = '▸' if marked else ' '
            depth = item.rel_path.count('/')
            indent = '  ' * depth
            name = item.rel_path.rsplit('/', 1)[-1]
            icon = STATUS_ICON[item.status]
            return (Text(f'{mark}{icon}', style=s),
                    Text(f'{indent}{name}', style=s),
                    Text(fmt_size(item.left_size),    justify='right', style=s),
                    Text(fmt_size(item.right_size),   justify='right', style=s),
                    Text(fmt_mtime(item.left_mtime),  style=s),
                    Text(fmt_mtime(item.right_mtime), style=s))

    @staticmethod
    def _dir_summary_text(counts: Counter) -> str:
        return ' '.join([f'{symbol}{counts[status]}'
                         for symbol, status in zip(('≠', '←', '→', '≡'), STATUS_ORDER) if counts[status]])

    def _update_row(self, entry: FileEntry) -> None:
        """Update a single row's cells without full table rebuild."""
        t = self.query_one(DataTable)
        marked = entry.rel_path in self._marked
        if self._view_mode is ViewMode.TREE:
            cells = self._tree_row(entry, marked)
        else:
            cells = self._entry_row(entry, marked)
        for key, val in zip(COL_KEYS, cells):
            t.update_cell(entry.rel_path, key, val)

    def _set_summary(self, msg: str) -> None:
        self.query_one('#summary_bar', Static).update(msg)

    def _selected(self) -> FileEntry | None:
        item = self._current_item()
        return item if isinstance(item, FileEntry) else None

    def _get_action_target_entries(self) -> list[FileEntry]:
        """Return marked entries, or children of selected dir, or single selected file."""
        if self._marked:
            return [e for e in self._all if e.rel_path in self._marked]
        item = self._current_item()
        if isinstance(item, DirNode):
            prefix = item.rel_path + '/'
            return [e for e in self._all if e.rel_path.startswith(prefix)]
        if isinstance(item, FileEntry):
            return [item]
        return []

    # ── navigation ────────────────────────────────────────────────────────
    def action_cursor_down(self) -> None:
        if not self._visible:
            return
        t = self.query_one(DataTable)
        t.move_cursor(row=min(t.cursor_row + 1, len(self._visible) - 1))

    def action_cursor_up(self) -> None:
        if not self._visible:
            return
        t = self.query_one(DataTable)
        t.move_cursor(row=max(t.cursor_row - 1, 0))

    def action_goto_top(self) -> None:
        if self._visible:
            self.query_one(DataTable).move_cursor(row=0)

    def action_goto_bottom(self) -> None:
        if self._visible:
            self.query_one(DataTable).move_cursor(row=len(self._visible) - 1)

    # ── marking (selection) ───────────────────────────────────────────────
    def action_toggle_mark(self) -> None:
        """Toggle mark on current row, (or children of dir) then move cursor down."""
        item = self._current_item()
        if item is None:
            return
        if isinstance(item, DirNode):
            prefix = item.rel_path + '/'
            children = {e.rel_path for e in self._all if e.rel_path.startswith(prefix)}
            if children <= self._marked:
                self._marked -= children  # all marked → unmark
            else:
                self._marked |= children  # some/none → mark all
            self._rebuild_table()
            return
        self._marked.symmetric_difference_update({item.rel_path})
        self._update_row(item)
        self._refresh_info_bar()
        self.action_cursor_down()

    def action_mark_down(self) -> None:
        """Mark current row and move cursor down (shift+j / ranger style)."""
        e = self._selected()
        if e is None:
            return
        self._marked.add(e.rel_path)
        self._update_row(e)
        self._refresh_info_bar()
        self.action_cursor_down()

    def action_mark_up(self) -> None:
        """Mark current row and move cursor up (shift+k / ranger style)."""
        e = self._selected()
        if e is None:
            return
        self._marked.add(e.rel_path)
        self._update_row(e)
        self._refresh_info_bar()
        self.action_cursor_up()

    def action_unmark_all(self) -> None:
        """Clear all marks."""
        if not self._marked:
            return
        self._marked.clear()
        self._rebuild_table()

    # ── toggle display mode (tree <-> list) ──────────────────────────────
    def action_toggle_view(self) -> None:
        self._view_mode = ViewMode.TREE if self._view_mode is ViewMode.LIST else ViewMode.LIST
        self._setup_columns()
        self._rebuild_table()

    def _setup_columns(self) -> None:
        t = self.query_one(DataTable)
        t.clear(columns=True)
        t.add_column('Status',  width=10, key='col_status')
        t.add_column('Path',              key='col_path')
        t.add_column('L Size',  width=12, key='col_lsize')
        t.add_column('R Size',  width=12, key='col_rsize')
        t.add_column('L mtime', width=18, key='col_lmtime')
        t.add_column('R mtime', width=18, key='col_rmtime')

    def _build_tree_items(self) -> list[DirNode | FileEntry]:
        """Interleave dir nodes with file entries, respecting collapse state."""
        entries = [e for e in self._all if self._show_same or e.status != FileStatus.IDENTICAL]
        if self._filter_pattern:
            try:
                rx = re.compile(self._filter_pattern, re.IGNORECASE)
                entries = [e for e in entries if rx.search(e.rel_path)]
            except re.error:
                needle = self._filter_pattern.lower()
                entries = [e for e in entries if needle in e.rel_path.lower()]
        entries.sort(key=lambda e: e.rel_path)

        # collect status counts per directory
        dir_counts: dict[str, Counter] = {}
        for e in entries:
            parts = e.rel_path.split('/')
            for i in range(1, len(parts)):
                d = '/'.join(parts[:i])
                if d not in dir_counts:
                    dir_counts[d] = Counter()
                dir_counts[d][e.status] += 1

        result: list[DirNode | FileEntry] = []
        emitted_dirs: set[str] = set()

        for e in entries:
            parts = e.rel_path.split('/')
            hidden = False
            for i in range(1, len(parts)):
                d = '/'.join(parts[:i])
                if d not in emitted_dirs:
                    emitted_dirs.add(d)
                    result.append(DirNode(d, i - 1, dir_counts[d]))
                if d in self._collapsed:
                    hidden = True
                    break
            if not hidden:
                result.append(e)

        return result

    def action_toggle_node(self) -> None:
        item = self._current_item()
        if not isinstance(item, DirNode):
            return
        self._collapsed.symmetric_difference_update({item.rel_path})
        self._rebuild_table()

    def action_expand_node(self) -> None:
        """Expand current dir node."""
        item = self._current_item()
        if isinstance(item, DirNode) and item.rel_path in self._collapsed:
            self._collapsed.discard(item.rel_path)
            self._rebuild_table()

    def action_expand_all(self) -> None:
        self._collapsed.clear()
        self._rebuild_table()

    def action_collapse_node(self) -> None:
        """Collapse current dir, or navigate to parent dir and collapse it."""
        item = self._current_item()
        if isinstance(item, DirNode) and item.rel_path not in self._collapsed:
            self._collapsed.add(item.rel_path)
            self._rebuild_table()
            return
        # file or already-collapsed dir → find parent, collapse it
        path = item.rel_path if item else ''
        if '/' in path:
            parent = path.rsplit('/', 1)[0]
            self._collapsed.add(parent)
            self._rebuild_table()
            # move cursor to the parent dir row
            for i, v in enumerate(self._visible):
                if isinstance(v, DirNode) and v.rel_path == parent:
                    self.query_one(DataTable).move_cursor(row=i)
                    break

    def action_collapse_all(self) -> None:
        self._collapsed = {item.rel_path for item in self._visible if isinstance(item, DirNode)}
        self._rebuild_table()

    def _current_item(self) -> DirNode | FileEntry | None:
        t = self.query_one(DataTable)
        r = t.cursor_row
        return self._visible[r] if 0 <= r < len(self._visible) else None

    # ── sorting ───────────────────────────────────────────────────────────
    def action_sort_next(self) -> None:
        """Cycle to the next sort column; reset direction on column change."""
        prev = self._sort_col
        self._sort_col = (self._sort_col + 1) % len(SORT_KEYS)
        self._sort_rev = not self._sort_rev if self._sort_col == prev else False
        self._rebuild_table()

    def action_sort_reverse(self) -> None:
        """Reverse current sort direction."""
        self._sort_rev = not self._sort_rev
        self._rebuild_table()

    # ── filtering ───────────────────────────────────────────────────────────
    def action_filter(self) -> None:
        self.push_screen(InputModal('Filter', self._filter_pattern,
                                    'Enter → apply  empty → clear  Esc → cancel'),
                         self._apply_filter) # type: ignore[arg-type]

    def _apply_filter(self, pattern: str) -> None:
        self._filter_pattern = pattern
        self._rebuild_table()

    # ── searching ───────────────────────────────────────────────────────────
    def action_search(self) -> None:
        self.push_screen(InputModal('Search', self._search_pattern,
                                    'Enter → jump  n/N → next/prev  Esc → cancel'),
                         self._apply_search) # type: ignore[arg-type]

    def _apply_search(self, pattern: str) -> None:
        self._search_pattern = pattern
        self._jump_to_match(forward=True)

    def action_search_next(self) -> None:
        self._jump_to_match(forward=True)

    def action_search_prev(self) -> None:
        self._jump_to_match(forward=False)

    def _jump_to_match(self, forward: bool) -> None:
        if not self._search_pattern:
            return
        try:
            rx = re.compile(self._search_pattern, re.IGNORECASE)
        except re.error:
            rx = None
        t = self.query_one(DataTable)
        start = t.cursor_row
        rows = list(range(len(self._visible)))
        ordered = rows[start + 1:] + rows[:start + 1] if forward else rows[:start][::-1] + rows[start:][::-1]
        for i in ordered:
            name = self._visible[i].rel_path
            hit = rx.search(name) if rx else self._search_pattern.lower() in name.lower()
            if hit:
                t.move_cursor(row=i)
                return

    # ── toggle / rescan / help / quit ─────────────────────────────────────
    def action_toggle_same(self) -> None:
        self._show_same = not self._show_same
        self._rebuild_table()

    def action_rescan(self) -> None:
        self._all, self._visible = [], []
        self._marked.clear()
        self.query_one(DataTable).clear()
        self._start_scan()

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def action_quit(self) -> None:
        self._cancel.set()  # signal threads to stop
        self.exit()  # Textual restores terminal properly

    # ══════════════════════════════════════════════════════════════════════
    #  PARALLEL BATCH FRAMEWORK — replaces the three _do_*_batch methods
    # ══════════════════════════════════════════════════════════════════════

    @work(thread=True, exclusive=True, group='batch')
    def _run_batch(self, tasks: list[BatchTask], op_name: str, verb_past: str) -> None:
        """Execute *tasks* in parallel with progress overlay.

        I/O (preflight + execute) runs in worker threads.
        State mutations (on_success) are collected and applied on the main thread.
        """
        if not tasks:
            return
        total = len(tasks)
        self.call_from_thread(self._show_scan_overlay, f'⏳ {op_name} {total} file(s)…')

        done_count, lock = [0], threading.Lock()
        STALE = '\x00stale:'

        def _worker(idx_task: tuple[int, BatchTask]) -> tuple[int, bool, str | None]:
            idx, task = idx_task
            err = self._file_ops.preflight(task.check_path, task.check_size, task.check_mtime)
            if err:
                return idx, False, f'{STALE}{err}'
            try:
                task.execute()
                return idx, True, None
            except (OSError, RuntimeError) as exc:
                dbg(f'{op_name} fail: {task.label}: {exc}')
                return idx, False, f'{task.label}: {exc}'

        def _wrapped(idx_task: tuple[int, BatchTask]) -> tuple[int, bool, str | None]:
            result = _worker(idx_task)
            with lock:
                done_count[0] += 1
                n = done_count[0]
            self.call_from_thread(self._show_batch_progress, n, total, op_name, idx_task[1].label)
            return result

        with ThreadPoolExecutor(max_workers=self._n_workers) as pool:
            results = list(pool.map(_wrapped, enumerate(tasks)))

        self.call_from_thread(self._finish_batch, tasks, results, verb_past)

    def _show_batch_progress(self, done: int, total: int, op_name: str, current: str) -> None:
        pct = int(done / total * 100) if total else 100
        bar = '█' * (pct // 2) + '░' * (50 - pct // 2)
        bar_text = f'[{bar}] {pct:3d}%  {done}/{total}'
        self.query_one('#scan_overlay', ScanOverlay).set_phase(
            f'⏳ {op_name}…', bar_text, styled(current, Sty.MUTED))

    def _finish_batch(self, tasks: list[BatchTask],
                      results: list[tuple[int, bool, str | None]], verb_past: str) -> None:
        """Apply on_success callbacks & show summary (main thread only)."""
        ok = fail = stale = 0
        errors: list[str] = []
        for (_, success, error), task in zip(results, tasks):
            if success:
                task.on_success()
                ok += 1
            elif error and error.startswith('\x00stale:'):
                stale += 1
            else:
                fail += 1
                if error:
                    errors.append(error)

        # prune entries where both sides are now gone
        self._all = [e for e in self._all if e.left_path is not None or e.right_path is not None]
        self._marked.clear()
        self._hide_scan_overlay()
        self._rebuild_table()

        msg = styled(f'✓ {ok} {verb_past}', Sty.OK)
        if stale:
            msg += '  ' + styled(f'⚠ {stale} changed — skipped', Sty.WARN)
        if fail:
            msg += '  ' + styled(f'✗ {fail} failed', Sty.ERR)
        self._set_summary(msg)
        if errors:
            self.push_screen(ConfirmScreen(f'{fail} operation(s) failed', '\n'.join(errors[:20]), action='OK'))

    # ── on_success helpers (main thread only) ─────────────────────────────

    def _clear_side(self, entry: FileEntry, side: Side) -> None:
        """Null out the deleted side and recompute file status."""
        entry.set_side(side, path=None, size=None, mtime=None)
        if entry.left_path:
            entry.status = FileStatus.LEFT_ONLY
        elif entry.right_path:
            entry.status = FileStatus.RIGHT_ONLY

    def _copy_on_success(self, entry: FileEntry, dst: Path, src_side: Side) -> None:
        """After successful copy: fill the missing side from the source side."""
        dst_side = Side.RIGHT if src_side is Side.LEFT else Side.LEFT
        entry.set_side(dst_side, path=dst, size=entry.side_size(src_side), mtime=entry.side_mtime(src_side))
        entry.status = FileStatus.IDENTICAL

    def _resolve_on_success(self, entry: FileEntry, keep: Side) -> None:
        """After successful resolve: equalise both sides from *keep*."""
        lose = Side.RIGHT if keep is Side.LEFT else Side.LEFT
        entry.set_side(lose, size=entry.side_size(keep), mtime=entry.side_mtime(keep))
        entry.status = FileStatus.IDENTICAL

    def _keep_both_on_success(self, entry: FileEntry) -> None:
        """Replace one DIFFERENT entry with two IDENTICAL entries."""
        self._all.remove(entry)
        base = Path(entry.rel_path)
        for tag in ('LEFT', 'RIGHT'):
            new_name = f'{base.stem}.{tag}{base.suffix}'
            rel = str(base.parent / new_name) if str(base.parent) != '.' else new_name
            l_path = self.left_dir / rel
            r_path = self.right_dir / rel
            try:
                st = l_path.stat()
                sz, mt = st.st_size, st.st_mtime
            except OSError:
                sz, mt = None, None
            self._all.append(FileEntry(
                rel_path=rel, status=FileStatus.IDENTICAL,
                left_path=l_path, right_path=r_path,
                left_size=sz, right_size=sz,
                left_mtime=mt, right_mtime=mt,
            ))

    # ══════════════════════════════════════════════════════════════════════
    #  ACTIONS → build BatchTask lists → _run_batch
    # ══════════════════════════════════════════════════════════════════════

    def _format_transfers(self, items: list[tuple[FileEntry, Path, Path]]) -> list[str]:
        return [f'{src}  →  {dst}' for _, src, dst in items]

    def _guard_dry_run(self, action: str) -> bool:
        """Show dry-run warning and return True if mutations are blocked."""
        if self._file_ops.dry_run:
            self._set_summary(styled(f'dry-run mode — {action} disabled', Sty.WARN))
            return True
        return False

    # ── delete ────────────────────────────────────────────────────────────
    def action_del_left(self) -> None:
        self._request_delete(Side.LEFT)

    def action_del_right(self) -> None:
        self._request_delete(Side.RIGHT)

    def _request_delete(self, side: Side) -> None:
        if self._guard_dry_run('deletion'):
            return
        targets = self._get_action_target_entries()
        deletable = [(e, p) for e in targets if (p := e.side_path(side)) is not None]
        if not deletable:
            return
        paths = [str(p) for _, p in deletable]
        title = f'Permanently delete {len(paths)} file(s) from {styled(side.label, Sty.ACCENT)}?'
        self.push_screen(ConfirmScreen(title, action='Delete', paths=paths),
                         callback=lambda ok: ok and self._do_delete(deletable, side))

    def _do_delete(self, items: list[tuple[FileEntry, Path]], side: Side) -> None:
        tasks = [BatchTask(
            entry=e, check_path=p, check_size=e.side_size(side), check_mtime=e.side_mtime(side),
            execute=partial(self._file_ops.delete, p),
            on_success=partial(self._clear_side, e, side),
            label=p.name,
        ) for e, p in items]
        self._run_batch(tasks, f'Deleting from {side.label}', 'deleted')

    # ── copy missing ──────────────────────────────────────────────────────
    def action_copy_missing(self) -> None:
        """Copy file(s) to whichever side is missing."""
        if self._guard_dry_run('copy'):
            return
        targets = self._get_action_target_entries()
        copyable: list[tuple[FileEntry, Path, Path, Side]] = []
        for e in targets:
            if e.status == FileStatus.LEFT_ONLY and e.left_path:
                copyable.append((e, e.left_path, self.right_dir / e.rel_path, Side.LEFT))
            elif e.status == FileStatus.RIGHT_ONLY and e.right_path:
                copyable.append((e, e.right_path, self.left_dir / e.rel_path, Side.RIGHT))
        if not copyable:
            if any(e.status == FileStatus.DIFFERENT for e in targets):
                self._set_summary(styled('both sides differ — use < or > to resolve', Sty.WARN))
            return
        transfer_items = [(e, src, dst) for e, src, dst, _ in copyable]
        paths = self._format_transfers(transfer_items)
        self.push_screen(ConfirmScreen(f'Copy {len(paths)} file(s) to missing side?', action='Copy', paths=paths),
                         callback=lambda ok: ok and self._do_copy(copyable))

    def _do_copy(self, items: list[tuple[FileEntry, Path, Path, Side]]) -> None:
        tasks = [BatchTask(
            entry=e, check_path=src, check_size=e.side_size(src_side), check_mtime=e.side_mtime(src_side),
            execute=partial(self._file_ops.copy, src, dst, verify_hash=self._algo),
            on_success=partial(self._copy_on_success, e, dst, src_side),
            label=src.name,
        ) for e, src, dst, src_side in items]
        self._run_batch(tasks, 'Copying', 'copied')

    # Display diffs

    def action_open_diff(self) -> None:
        e = self._selected()
        if e is None or e.status != FileStatus.DIFFERENT:
            self._set_summary(styled('select a DIFFERENT file to open in diff tool', Sty.WARN))
            return
        left, right = e.left_path, e.right_path  # capture before dismiss
        self.push_screen(DiffToolScreen(left, right),
                         lambda cmd: cmd and self._launch_diff(cmd, left, right))

    def _launch_diff(self, cmd: str, left: Path, right: Path) -> None:
        if not left or not right:
            self._set_summary(styled('both sides needed for diff', Sty.WARN))
            return
        for p in (left, right):
            if not p.exists():
                self._set_summary(styled(f'file gone: {p.name}', Sty.ERR))
                return

        argv = shlex.split(cmd) + [str(left), str(right)]
        prog = Path(argv[0]).stem

        try:
            if prog in _TUI_PROGS:     # give back the terminal, run in foreground, resume TUI after
                with self.suspend():
                    subprocess.run(argv)

            elif prog in _GUI_PROGS:   # launch detached, poll briefly to catch early death
                proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                try:
                    proc.wait(timeout=1.5)  # exited already → probably an error
                    if proc.returncode:
                        err = proc.stderr.read().decode(errors='replace').strip()
                        hint = '  (try: xhost +local:)' if 'Authorization' in err else ''
                        self._set_summary(styled(f'{prog} failed ({proc.returncode}): {err[:120]}{hint}', Sty.ERR))
                        return
                except subprocess.TimeoutExpired:
                    pass  # still running → GUI opened fine
                self._set_summary(styled(f'Opened in {prog}', Sty.OK))

            else:                      # CLI tools: capture output and show in scrollable dialog
                if prog == 'diff':  # optimise output
                    content = _builtin_diff(left, right)
                else:
                    r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
                    content = r.stdout or r.stderr or '(no output)'
                self.push_screen(DiffOutputScreen(content, left, right))

        except FileNotFoundError:
            self._set_summary(styled(f'command not found: {argv[0]}', Sty.ERR))
        except subprocess.TimeoutExpired:
            self._set_summary(styled(f'{prog} timed out (30s)', Sty.WARN))
        except OSError as exc:
            self._set_summary(styled(f'launch failed: {exc}', Sty.ERR))

    # ── resolve (overwrite one side or keep both) ──────────────────────────────────────
    def action_resolve_left(self) -> None:
        """Keep LEFT version — overwrite right with left."""
        self._request_resolve(Side.LEFT)

    def action_resolve_right(self) -> None:
        """Keep RIGHT version — overwrite left with right."""
        self._request_resolve(Side.RIGHT)

    def _request_resolve(self, keep: Side) -> None:
        """Overwrite the other side with *keep* side's version."""
        if self._guard_dry_run('resolve'):
            return
        lose = Side.RIGHT if keep is Side.LEFT else Side.LEFT
        targets = self._get_action_target_entries()
        resolvable: list[tuple[FileEntry, Path, Path]] = []
        for e in targets:
            if e.status != FileStatus.DIFFERENT:
                continue
            src, dst = e.side_path(keep), e.side_path(lose)
            if src and dst:
                resolvable.append((e, src, dst))
        if not resolvable:
            return
        paths = self._format_transfers(resolvable)
        title = f'Keep {styled(keep.label, Sty.ACCENT)}, overwrite {lose.label} ({len(paths)} file(s))?'
        self.push_screen(ConfirmScreen(title, action='Overwrite', paths=paths),
                         callback=lambda ok: ok and self._do_resolve(resolvable, keep))

    def _do_resolve(self, items: list[tuple[FileEntry, Path, Path]], keep: Side) -> None:
        tasks = [BatchTask(
            entry=e, check_path=src, check_size=e.side_size(keep), check_mtime=e.side_mtime(keep),
            execute=partial(self._file_ops.copy, src, dst, verify_hash=self._algo),
            on_success=partial(self._resolve_on_success, e, keep),
            label=src.name,
        ) for e, src, dst in items]
        self._run_batch(tasks, f'Resolving → {keep.label}', f'resolved → {keep.label}')

    def action_keep_both(self) -> None:
        """Park conflicts: suffix with LEFT/RIGHT, copy both to both sides."""
        if self._guard_dry_run('keep-both'):
            return
        targets = self._get_action_target_entries()
        resolvable = [(e, e.left_path, e.right_path)
                      for e in targets if e.status == FileStatus.DIFFERENT and e.left_path and e.right_path]
        if not resolvable:
            return
        preview = [f'{e.rel_path}  →  .LEFT{e.left_path.suffix} + .RIGHT{e.right_path.suffix}'
                   for e, _, _ in resolvable]
        self.push_screen(
            ConfirmScreen(f'Keep both versions for {len(resolvable)} file(s)?',
                          'Renames originals and cross-copies so both sides match.',
                          action='Keep Both', paths=preview),
            callback=lambda ok: ok and self._do_keep_both(resolvable))

    def _do_keep_both(self, items: list[tuple[FileEntry, Path, Path]]) -> None:
        tasks = [BatchTask(
            entry=e, check_path=src, check_size=e.side_size(Side.LEFT), check_mtime=e.side_mtime(Side.LEFT),
            execute=partial(self._file_ops.keep_both, src, dst, verify_hash=self._algo),
            on_success=partial(self._keep_both_on_success, e),
            label=e.rel_path,
        ) for e, src, dst in items]
        self._run_batch(tasks, 'Keeping both', 'parked')


# ── CLI ──────────────────────────────────────────────────────────────────────
def _load_cache(opts: argparse.Namespace) -> HashCache | None:
    """Load hash cache from CSV if ``--cache`` was provided."""
    if opts.cache is None:
        return None
    if not opts.cache.is_file():
        sys.exit(f'error: cache file not found: {opts.cache}')
    return HashCache(opts.cache, opts.cache_sep, cache_root=opts.cache_root,
                     writable=getattr(opts, 'update_cache', False))


def report(entries: list[FileEntry], fmt: str = 'tsv', file=sys.stdout) -> None:
    """Non-interactive output — one line per file, parseable."""
    sep = '\t' if fmt == 'tsv' else ','
    hdr = sep.join(('status', 'path', 'left_size', 'right_size', 'left_mtime', 'right_mtime'))
    print(hdr, file=file)
    for e in entries:
        print(sep.join((
            e.status.value,
            e.rel_path,
            str(e.left_size  or ''),
            str(e.right_size or ''),
            str(e.left_mtime or ''),
            str(e.right_mtime or ''),
        )), file=file)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    p = argparse.ArgumentParser(prog='dirrift', description='Parallel binary folder diff TUI.')
    p.add_argument('left', type=Path, help='left directory (or target for --make-cache)')
    p.add_argument('right', type=Path, nargs='?', default=None, help='right directory')

    g = p.add_argument_group('hashing')
    g.add_argument('-H', '--hash', choices=HASH_ALGOS, default=DEFAULT_HASH,
                   help=f'hash algorithm (default: {DEFAULT_HASH})')
    g.add_argument('-j', '--jobs', type=int, default=0,
                   help='worker threads; 0=auto, negative=cpu−N (e.g. -2)')
    g.add_argument('--chunk-size', type=int, default=1 << 20,
                   help='hash read chunk in bytes (default: 1 MiB)')

    g = p.add_argument_group('cache')
    g.add_argument('--cache', type=Path, default=None, metavar='CSV',
                   help='CSV with pre-computed hashes (must match --hash algo)')
    g.add_argument('--cache-sep', default=DEFAULT_CSV_SEP, metavar='CHAR',
                   help=f'separator for cache CSV (default: {DEFAULT_CSV_SEP!r})')
    g.add_argument('--cache-root', type=Path, default=None, metavar='DIR',
                   help='prepend this directory to all file paths in the cache CSV '
                        '(use when the cache was built from a different mount point)')
    g.add_argument('--update-cache', action='store_true', default=False,
                   help='append newly computed hashes to cache file '
                        '(requires --cache)')
    g.add_argument('--make-cache', type=Path, default=None, metavar='OUTFILE',
                   help='hash directory/ies → write cache CSV, then exit')

    g = p.add_argument_group('display')
    g.add_argument('-n', '--dry-run', action='store_true',
                   help='read-only — mutations disabled (like ncdu -r)')
    g.add_argument('-x', '--same-fs', action='store_true',
                   help='stay on same filesystem (like ncdu -x)')
    g.add_argument('-i', '--show-identical', action='store_true',
                   help='show identical files on startup')

    g = p.add_argument_group('output')
    g.add_argument('--report', action='store_true',
                   help='non-interactive: print diff to stdout and exit')
    g.add_argument('--report-fmt', choices=('tsv', 'csv', 'json'),
                   default='tsv', help='output format (default: tsv)')

    opts = p.parse_args(argv)

    # ── validation ────────────────────────────────────────────────────────
    if opts.update_cache and not opts.cache:
        p.error('--update-cache requires --cache')
    if opts.make_cache is None and opts.right is None:
        p.error('two directories required for comparison  (or use --make-cache)')
    return opts


def main(argv: list[str] | None = None) -> None:
    """CLI entry point."""
    opts = parse_args(argv)

    try:
        make_hasher(opts.hash)
    except (ImportError, ValueError) as exc:
        sys.exit(f'error: hash algorithm "{opts.hash}" unavailable — {exc}')

    workers = resolve_workers(opts.jobs)

    # ── standalone cache generation ───────────────────────────────────────
    if opts.make_cache:
        dirs = [opts.left] + ([opts.right] if opts.right else [])
        for d in dirs:
            d = d.resolve()
            if not d.is_dir():
                sys.exit(f'error: not a directory: {d}')
        generate_cache(dirs, opts.make_cache, opts.hash, workers,
                       opts.chunk_size, opts.cache_sep, opts.same_fs)
        return

    # ── non-interactive (`--report` or not a TTY) ─────────────────────────────
    if opts.report or not sys.stdout.isatty():
        lr, rr = opts.left.resolve(), opts.right.resolve()
        excl_left, excl_right = _detect_overlap(lr, rr)
        left  = scan_directory(lr, same_fs=opts.same_fs, exclude=excl_left)
        right = scan_directory(rr, same_fs=opts.same_fs, exclude=excl_right)
        cache = _load_cache(opts)
        entries = compare_directories(left, right, opts.hash, workers,
                                      opts.chunk_size, cache=cache)
        report(entries, fmt=opts.report_fmt)
        return

    # ── interactive comparison ────────────────────────────────────────────
    for d in (opts.left, opts.right):
        d = d.resolve()
        if not d.is_dir():
            sys.exit(f'error: not a directory: {d}')

    file_ops = FileOps(dry_run=opts.dry_run)
    DirRift(opts, file_ops).run()


if __name__ == '__main__':
    main()
