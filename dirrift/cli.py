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
import sys
from pathlib import Path

from dirrift.file_ops import FileOps
from dirrift.hashing import make_hasher, load_cache
from dirrift.model import (DEFAULT_CSV_SEP, HASH_ALGOS, DEFAULT_HASH, FileEntry, FileStatus)
from dirrift.scanner import scan_directory, _detect_overlap, compare_directories, generate_cache
from dirrift.utils import resolve_workers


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
                   help=f'separator for cache CSV (default: {DEFAULT_CSV_SEP !r})')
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
        print(f'error: hash algorithm "{opts.hash}" unavailable — {exc}', file=sys.stderr)
        sys.exit(2)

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
        sys.exit(0)

    # ── validate dirs for all remaining modes ─────────────────────────────
    for d in filter(None, (opts.left, opts.right)):
        if not d.resolve().is_dir():
            print(f'error: not a directory: {d}', file=sys.stderr)
            sys.exit(2)

    # ── non-interactive (`--report` or not a TTY) ─────────────────────────
    if opts.report or not sys.stdout.isatty():
        lr, rr = opts.left.resolve(), opts.right.resolve()
        excl_left, excl_right = _detect_overlap(lr, rr)
        left  = scan_directory(lr, same_fs=opts.same_fs, exclude=excl_left)
        right = scan_directory(rr, same_fs=opts.same_fs, exclude=excl_right)
        cache = load_cache(opts.cache, opts.cache_sep, opts.cache_root,
                           writable=getattr(opts, 'update_cache', False))
        entries = compare_directories(left, right, opts.hash, workers,
                                      opts.chunk_size, cache=cache)
        report(entries, fmt=opts.report_fmt)
        has_diff = any(e.status != FileStatus.IDENTICAL for e in entries)
        sys.exit(1 if has_diff else 0)

    # ── interactive comparison ────────────────────────────────────────────
    file_ops = FileOps(dry_run=opts.dry_run)
    from dirrift.app import DirRift
    DirRift(opts, file_ops).run()


if __name__ == '__main__':
    main()
