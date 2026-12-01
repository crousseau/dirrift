# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""Core domain types, display constants, and the batch task contract.

Types
-----
``Side``        — LEFT or RIGHT tree, carries a human label
``FileStatus``  — IDENTICAL / DIFFERENT / LEFT_ONLY / RIGHT_ONLY
``ScannedFile`` — one file as discovered by the directory walker
``FileEntry``   — one logical file reconciled across both trees;
                  carries paths, sizes and mtimes for both sides,
                  plus side_path/size/mtime accessors and set_side mutator
``DirNode``     — virtual tree-mode row representing a directory with
                  aggregated per-status child counts
``BatchTask``   — unit of parallel work: preflight target, I/O callable,
                  and a main-thread-safe on_success callback

Display constants
-----------------
``STATUS_STYLE / STATUS_ICON / STATUS_ORDER``  — per-status Rich style, glyph, sort priority
``BAR_STYLES / BAR_ORDER / BAR_WIDTH``         — similarity bar rendering
``SORT_KEYS``                                  — (key, label) pairs for the sort cycle
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import NamedTuple

from dirrift.styling import Sty

# ── constants ────────────────────────────────────────────────────────────────
DEFAULT_CSV_SEP = ';'
HASH_ALGOS      = ('xxh64', 'xxh128', 'md5', 'sha1', 'sha256')
DEFAULT_HASH    = 'md5'
CACHE_COLUMNS   = ('file', 'hash', 'size_bytes', 'mtime')
COL_KEYS        = ('col_status', 'col_path', 'col_lsize', 'col_rsize', 'col_lmtime', 'col_rmtime')

UNKNOWN_SIZE = -1
UNKNOWN_ST_DEV = -1

# ── enums ────────────────────────────────────────────────────────────────────

class FileKind(str, Enum):
    REGULAR = 'regular'
    SYMLINK = 'symlink'
    SPECIAL = 'special'      # fifo, socket, device node…
    SKIPPED = 'skipped'     # directory the walk deliberately did not enter
    ERROR   = 'error'        # lstat/readlink failed


class ScannedFile(NamedTuple):
    """One file discovered during a directory walk."""
    path:        Path
    size:        int          # bytes  (-1 on stat error)
    mtime:       float        # epoch seconds   (for display)
    mtime_ns:    int          # epoch nanosecs  (cache key)
    kind:        FileKind   = FileKind.REGULAR
    dev:         int = UNKNOWN_ST_DEV        # st_dev of the inode we measured; -1 if unknown
    link_target: str | None = None
    error:       str | None = None

    @classmethod
    def unresolved(cls, path: Path, kind: FileKind, error: str) -> ScannedFile:
        """An entry with no usable stat data — unreadable, unsupported, or not walked."""
        return cls(path, UNKNOWN_SIZE, 0.0, 0, kind, error=error)


class SymlinkMode(str, Enum):
    NEVER  = 'never'    # default: compare link targets as content
    SAFE   = 'safe'     # follow only links resolving inside the root
    ALWAYS = 'always'   # follow everything (loop-guarded)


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

    @property
    def other(self) -> Side:
        return Side.RIGHT if self is Side.LEFT else Side.LEFT


class FileStatus(Enum):
    IDENTICAL  = 'identical'
    DIFFERENT  = 'different'
    LEFT_ONLY  = 'left_only'
    RIGHT_ONLY = 'right_only'
    ERROR      = 'error'


SUMMARY_GLYPHS = ((FileStatus.ERROR,      '⚠'),
                  (FileStatus.DIFFERENT,  '≠'),
                  (FileStatus.LEFT_ONLY,  '←'),
                  (FileStatus.RIGHT_ONLY, '→'),
                  (FileStatus.IDENTICAL,  '≡'))


# ── status display mappings ──────────────────────────────────────────────────
STATUS_STYLE: dict[FileStatus, Sty] = {
    FileStatus.IDENTICAL:  Sty.ST_SAME,
    FileStatus.DIFFERENT:  Sty.ST_DIFF,
    FileStatus.LEFT_ONLY:  Sty.ST_LEFT,
    FileStatus.RIGHT_ONLY: Sty.ST_RIGHT,
    FileStatus.ERROR:      Sty.ST_ERROR,
}
STATUS_ICON = {
    FileStatus.IDENTICAL:  '≡ SAME ',
    FileStatus.DIFFERENT:  '≠ DIFF ',
    FileStatus.LEFT_ONLY:  '← LEFT ',
    FileStatus.RIGHT_ONLY: '→ RIGHT',
    FileStatus.ERROR:      '✗ ERROR',
}
STATUS_ORDER = {
    FileStatus.DIFFERENT: 0, FileStatus.LEFT_ONLY: 1,
    FileStatus.RIGHT_ONLY: 2, FileStatus.IDENTICAL: 3,
    FileStatus.ERROR: 4,
}

SORT_KEYS = [
    ('status',      'Status'),
    ('path',        'Path'),
    ('left_size',   'L Size'),
    ('right_size',  'R Size'),
    ('left_mtime',  'L mtime'),
    ('right_mtime', 'R mtime'),
]

def cache_columns(algo: str) -> tuple[str, str, str, str]:
    """Header for a dirrift-written cache.

    The hash column is named after the algorithm so that a reader can identify
    it without re-hashing anything (``_algo_from_column_name``), and mtimes are
    integer nanoseconds so no rounding convention has to be guessed.
    """
    return 'file', algo, 'size_bytes', 'mtime_ns'

# ── constants for the similarity bar ─────────────────────────────────────────
BAR_WIDTH = 30
BAR_STYLES: dict[FileStatus, tuple[Sty, str]] = {
    FileStatus.ERROR:      (Sty.ST_ERROR, '█'),
    FileStatus.IDENTICAL:  (Sty.ST_SAME,  '░'),
    FileStatus.DIFFERENT:  (Sty.ST_DIFF,  '█'),
    FileStatus.LEFT_ONLY:  (Sty.ST_LEFT,  '█'),
    FileStatus.RIGHT_ONLY: (Sty.ST_RIGHT, '█'),
}
#: errors first and red; IDENTICAL last, because it takes the remainder —
#: anything not listed here would silently be painted as identical.
BAR_ORDER = (FileStatus.ERROR, FileStatus.DIFFERENT, FileStatus.LEFT_ONLY,
             FileStatus.RIGHT_ONLY, FileStatus.IDENTICAL)

# ── dataclasses ──────────────────────────────────────────────────────────────

@dataclass
class FileEntry:
    """One logical file appearing in at least one of the two trees."""
    rel_path:    str
    status:      FileStatus
    left_path:   Path | None  = None
    error:       str | None  = None
    right_path:  Path | None  = None
    left_size:   int | None   = None
    right_size:  int | None   = None
    left_mtime:  float | None = None
    right_mtime: float | None = None
    left_kind: FileKind | None = None
    right_kind: FileKind | None = None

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

    def side_kind(self, side: Side) -> FileKind | None:
        return self.left_kind if side is Side.LEFT else self.right_kind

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
            left_kind   = left.kind  if left  else None,
            right_kind  = right.kind if right else None,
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


@dataclass(frozen=True)
class MutationRequirement:
    """State a mutation assumes; re-verified immediately before acting.

    *follow_symlinks*: if *path* is a symlink, check the file it points to, as
    the scan measured it, rather than the link itself.
    """
    path:            Path
    size:            int | None   = None
    mtime:           float | None = None
    must_exist:      bool         = True
    follow_symlinks: bool         = False

    @classmethod
    def unchanged_since_scan(cls, entry: FileEntry, side: Side, *,
                             follow_symlinks: bool = False) -> MutationRequirement:
        """The state recorded for one side of *entry* at scan time.

        *follow_symlinks* says the scan followed symlinks (``--symlinks safe`` or
        ``always``).  It only matters for a side the scan recorded as a regular file:
        a link the scan did not follow (kind SYMLINK) was recorded as the link
        itself, and is checked as the link itself.
        """
        path = entry.side_path(side)
        if path is None:
            raise ValueError(f'{entry.rel_path}: no {side.label} path to check')
        scan_measured_the_target = follow_symlinks and entry.side_kind(side) is FileKind.REGULAR
        return cls(path, entry.side_size(side), entry.side_mtime(side),
                   follow_symlinks=scan_measured_the_target)

    @classmethod
    def absent(cls, path: Path) -> MutationRequirement:
        """Nothing must be at *path* — refuse rather than overwrite."""
        return cls(path, must_exist=False)


@dataclass
class BatchTask:
    """One unit of work for _run_batch.  execute() does I/O; on_success() mutates the entry."""
    entry:       FileEntry
    checks:      tuple[MutationRequirement, ...]
    execute:     Callable[[], None]
    on_success:  Callable[[], None]
    label:       str = ''
    prune_from: Path | None = None   # directory that may have been emptied (delete only)
