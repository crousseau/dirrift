# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import os
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from dirrift.exceptions import DirriftError
from dirrift.hashing import HashCache, load_cache, resolve_cache_algo
from dirrift.model import FileEntry, ScannedFile, SymlinkMode
from dirrift.patterns import PathRules
from dirrift.scanner import DirScanner, _detect_overlap, compare_directories
from dirrift.utils import resolve_workers, same_object, log_info, log_warning


@dataclass(frozen=True)
class Config:
    """Everything a comparison needs.  The only place argparse is read."""
    left: Path
    right: Path
    algo: str
    hash_explicit: bool
    cache_algo: str | None
    jobs: int
    chunk_size: int
    cache: Path | None
    cache_sep: str
    cache_root: Path | None
    cache_out: Path | None
    update_cache: bool
    same_fs: bool
    dry_run: bool
    prune_empty_dirs: bool
    symlinks: SymlinkMode
    patterns: tuple[str, ...]
    tag_left: str
    tag_right: str
    show_identical: bool

    @classmethod
    def from_args(cls, opts) -> Config:
        return cls(
            left=opts.left.resolve(), right=opts.right.resolve(),
            algo=opts.hash, hash_explicit=opts.hash_explicit, cache_algo=opts.cache_algo,
            jobs=opts.jobs, chunk_size=opts.chunk_size,
            cache=opts.cache, cache_sep=opts.cache_sep, cache_root=opts.cache_root,
            cache_out=opts.cache_out_path, update_cache=opts.update_cache,
            same_fs=opts.same_fs, dry_run=opts.dry_run,
            prune_empty_dirs=opts.prune_empty_dirs,
            symlinks=SymlinkMode(opts.symlinks),
            patterns=tuple(opts.patterns_all),
            tag_left=opts.tag_left, tag_right=opts.tag_right,
            show_identical=opts.show_identical,
        )

    @property
    def workers(self) -> int:
        return resolve_workers(self.jobs)

    @property
    def dereference(self) -> bool:
        return self.symlinks is not SymlinkMode.NEVER


def _refuse_same_tree(left: Path, right: Path) -> None:
    """Comparing a directory with itself reports every file IDENTICAL.

    Deleting "the duplicate" then deletes the only copy.  ``resolve()`` already
    folds symlinks and ``..``; ``same_object`` also catches bind mounts and the
    same NFS export mounted twice.  Nested roots are a different, supported case
    (``_detect_overlap``).
    """
    try:
        sl, sr = os.stat(left), os.stat(right)
    except OSError:
        return                       # the scanner reports an unreadable root itself
    if same_object(sl, sr):
        raise DirriftError(f'{left} and {right} are the same directory '
                           f'(same inode — symlink, bind mount or second mount of one share).\n'
                           f'       Comparing it with itself would report every file as identical.')


class ComparisonSession:
    """Cache lifecycle, scanners and comparison. Purely frontend agnostic, no I/O or output formatting."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

        self.algo = cfg.algo
        self._algo_resolved = False

        self.cache: HashCache | None = None
        self.cache_disabled = False        # rejected once → do not reload on rescan

        _refuse_same_tree(cfg.left, cfg.right)
        excl_left, excl_right = _detect_overlap(cfg.left, cfg.right)
        self.excl_left, self.excl_right = excl_left, excl_right
        # One PathRules per scanner: `hits` is mutated during the walk and the
        # two sides may be walked concurrently.  The *patterns* are shared, the
        # object is not.
        self.left_scanner = DirScanner(cfg.left, same_fs=cfg.same_fs, exclude=excl_left,
                                       rules=self._rules(), symlinks=cfg.symlinks)
        self.right_scanner = DirScanner(cfg.right, same_fs=cfg.same_fs, exclude=excl_right,
                                        rules=self._rules(), symlinks=cfg.symlinks)

    def _rules(self) -> PathRules | None:
        return PathRules(self.cfg.patterns) if self.cfg.patterns else None

    # ── cache ────────────────────────────────────────────────────────────
    def open_cache(self) -> None:
        """Load the cache.  Idempotent.

        Raises
        ------
            ``DirriftError`` if cache is unusable.
        """
        if self.cfg.cache is None or self.cache_disabled or self.cache is not None:
            return
        writable = self.cfg.update_cache and not self.cfg.dry_run
        self.cache = load_cache(self.cfg.cache, self.cfg.cache_sep, self.cfg.cache_root, writable=writable)

    def drop_cache(self, reason: str) -> None:
        """Abandon the cache for the rest of this run.  A rescan would fail identically."""
        log_warning(f'cache dropped: {reason}')
        self.cache = None
        self.cache_disabled = True

    def resolve_algo(self) -> str | None:
        """Settle on an algorithm.  Returns a warning, or None.  Raises to abort."""
        algo, warning = resolve_cache_algo(self.cache, self.algo,
                                           explicit=self.cfg.hash_explicit,
                                           asserted=self.cfg.cache_algo)
        if algo != self.algo:
            log_info(f'cache algo: {self.algo} → {algo}')
        self.algo = algo
        self._algo_resolved = True
        return warning

    def flush_cache(self) -> int:
        if not (self.cache and self.cfg.update_cache and self.cfg.cache_out):
            return 0
        same = (self.cfg.cache is not None and self.cfg.cache_out.resolve() == self.cfg.cache.resolve())
        if same:
            return self.cache.save_updates(self.cfg.cache_out, self.cfg.cache_sep)
        return self.cache.write_all(self.cfg.cache_out, self.algo, self.cfg.cache_sep)

    # ── scan / compare ───────────────────────────────────────────────────
    def scan(self) -> tuple[dict[str, ScannedFile], dict[str, ScannedFile]]:
        """Walk both roots concurrently.  Latency-bound: two threads, not `workers`."""
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix='scan') as pool:
            fut_l = pool.submit(self.left_scanner.run)
            fut_r = pool.submit(self.right_scanner.run)
            return fut_l.result(), fut_r.result()

    def compare(self, left, right, progress_cb: Callable[[int, int, str], None] | None = None,
                cancel: threading.Event | None = None) -> list[FileEntry]:
        if self.cache is not None and not self._algo_resolved:
            raise RuntimeError('resolve_algo() must run before compare(): '
                               'cached digests would be read under the wrong algorithm')
        return compare_directories(left, right, self.algo, self.cfg.workers,
                                   self.cfg.chunk_size, cache=self.cache,
                                   progress_cb=progress_cb, cancel=cancel)
