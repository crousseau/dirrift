# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""Directory scanning, tree comparison, and cache generation.

Scanning
--------
``scan_directory``    — walk a root, return ``{rel_path: ScannedFile}``
                        skipping dot-entries; honours same-fs and exclude guards
``_detect_overlap``   — detect when one root is nested inside the other;
                        returns the path to exclude from each side's scan

Comparison
----------
``compare_directories`` — diff two scanned trees; same-size pairs are hashed
                          in parallel via the hashing pipeline
``_classify_entries``   — bucket every rel path into IDENTICAL/DIFFERENT/
                          LEFT_ONLY/RIGHT_ONLY; queues same-size pairs for hashing

Cache generation
----------------
``generate_cache``  — standalone mode: scan dirs, hash everything in parallel,
                      write a CSV cache file suitable for ``--cache``
"""
from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dirrift.hashing import HashCache, hash_file, _hash_and_update
from dirrift.model import CACHE_COLUMNS, FileEntry, FileStatus, ScannedFile, Side, STATUS_ORDER
from dirrift.utils import on_device


def scan_directory(root: Path, *, same_fs: bool = False, exclude: Path | None = None) -> dict[str, ScannedFile]:
    """Walk *root*, return ``{relative_path: ScannedFile}``.  Skips dot-entries."""
    root_dev = root.stat().st_dev if same_fs else None
    excl = exclude.resolve() if exclude else None
    out: dict[str, ScannedFile] = {}
    for dirpath, dirs, files in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
        if root_dev is not None:
            dirs[:] = [d for d in dirs if on_device(dp / d, root_dev)]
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


def generate_cache(dirs: list[Path], output: Path, algo: str, workers: int,
                   chunk: int, sep: str, same_fs: bool) -> None:
    """Scan *dirs*, hash all files in parallel, write a cache CSV to *output*."""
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
            print(f'\r  {n:,}/{total:,} ({pct}%)', end='', file=sys.stderr, flush=True)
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