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
import csv
import os
import shlex
import sys
from datetime import datetime
from pathlib import Path

from dirrift import __version__
from dirrift.exceptions import DirriftError
from dirrift.file_ops import FileOps
from dirrift.hashing import make_hasher, MIN_CHUNK
from dirrift.model import (DEFAULT_CSV_SEP, HASH_ALGOS, DEFAULT_HASH, FileEntry, FileStatus, SymlinkMode, UNKNOWN_SIZE)
from dirrift.patterns import PathRules, DEFAULT_EXCLUDES, load_exclude_file
from dirrift.scanner import generate_cache
from dirrift.session import ComparisonSession, Config
from dirrift.utils import (resolve_workers, sanitise_tag, MIB, DEFAULT_LOG_LEVEL, LOG_LEVELS, LOG_PATH_ENV_VAR,
                           init_log, requested_log_path)

_FIELDS = ('status','path','left_size','right_size','left_mtime','right_mtime','note')


def _num(v: int | float | None) -> str:
    return '' if v is None or v == UNKNOWN_SIZE else str(v)   # 0 is a real size

def _mtime(v: float | None) -> str:
    return '' if v is None else str(v)


def _size_or_none(v: int | None) -> int | None:
    return None if v is None or v == UNKNOWN_SIZE else v


def _record(e: FileEntry) -> dict:
    return {'status': e.status.value, 'path': e.rel_path,
            'left_size': _size_or_none(e.left_size), 'right_size': _size_or_none(e.right_size),
            'left_mtime': e.left_mtime or None, 'right_mtime': e.right_mtime or None,
            'note': e.error or ''}


def _spell_out_invalid_bytes(text: str) -> str:
    """Write every byte that was not valid UTF-8 as a visible ``\\udcXX`` escape.

    Python keeps such a byte as a placeholder character (0xE9 becomes U+DCE9).
    The placeholder cannot be written to a UTF-8 stream, but its escaped
    spelling is plain ASCII, and is also how JSON writes that character.
    """
    return text.encode('utf-8', errors='backslashreplace').decode('utf-8')


def report(entries: list[FileEntry], fmt='tsv', file=None) -> None:
    """Non-interactive output — one line per file, parseable.

    *file* is resolved at call time: binding ``sys.stdout`` as a default would
    capture whatever stream existed at import.

    A file name that is not valid UTF-8 reaches Python as a ``str`` with lone
    surrogates, and a UTF-8 terminal's ``stdout`` refuses to encode it: the
    report died halfway with exit code 1, which reads as "differences found".
    TSV/CSV now write such a name as its original bytes, as ``ls`` would; JSON
    writes them as ``\\udcXX`` escapes, which stay valid JSON and decode back to
    the same ``str`` (``os.fsencode`` then gives the original bytes).
    """
    file = file if file is not None else sys.stdout

    if fmt == 'json':
        import json
        text = json.dumps([_record(e) for e in entries], ensure_ascii=False, indent=None)
        file.write(_spell_out_invalid_bytes(text) + '\n')
        return
    if hasattr(file, 'reconfigure'):                     # a real text stream, not a StringIO
        file.reconfigure(errors='surrogateescape')
    delimiter = '\t' if fmt == 'tsv' else ','
    w = csv.writer(file, delimiter=delimiter, lineterminator='\n', quoting=csv.QUOTE_MINIMAL)
    w.writerow(_FIELDS)
    for e in entries:
        w.writerow([e.status.value, e.rel_path, _num(e.left_size), _num(e.right_size),
                    _mtime(e.left_mtime), _mtime(e.right_mtime), e.error or ''])


class _PrependExclamationNegation(argparse.Action):
    def __call__(self, parser, ns, value, option_string=None):
        getattr(ns, self.dest).append(f'!{value}')


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    p = argparse.ArgumentParser(prog='dirrift', description='Parallel binary folder diff TUI.')
    p.add_argument('left', type=Path, help='left directory (or target for --make-cache)')
    p.add_argument('right', type=Path, nargs='?', default=None, help='right directory')

    g = p.add_argument_group('keep both')
    g.add_argument('--tag-left', default='LEFT', metavar='TAG',
                   help='filename tag for the left version  (default: LEFT)')
    g.add_argument('--tag-right', default='RIGHT', metavar='TAG',
                   help='filename tag for the right version (default: RIGHT)')
    g.add_argument('--conflict-journal', type=Path, default=None, metavar='FILE',
                   help='write conflicts log to FILE')   # FIXME: wire up to FileOps.journal_conflict

    g = p.add_argument_group('hashing')
    g.add_argument('-H', '--hash', choices=HASH_ALGOS, default=None,
                   help=f'hash algorithm (default: {DEFAULT_HASH})')
    g.add_argument('--cache-algo', choices=HASH_ALGOS, default=None, metavar='ALGO',
                   help='assert the algorithm used to build --cache '
                        '(skips verification; use when the cache is unlabelled '
                        'and its files are not reachable locally)')
    g.add_argument('-j', '--jobs', type=int, default=0,
                   help='worker threads; 0=auto, negative=cpu−N (e.g. -2)')
    g.add_argument('--chunk-size', type=int, default=MIB,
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
    g.add_argument('--cache-out-path', type=Path, default=None, metavar='CSV',
                   help='write updated hashes here instead of appending to --cache '
                        '(append if same path as --cache, full copy otherwise)')

    g = p.add_argument_group('patterns')  # FIXME: add "excluded {n} files" to status bar
    g.add_argument('--exclude', action='append', dest='patterns', default=[], metavar='PATTERN')
    g.add_argument('--include', action=_PrependExclamationNegation, dest='patterns', metavar='PATTERN',
                   help="re-include PATTERN skipped by an earlier --exclude "
                        "(shorthand for --exclude '!PATTERN')")
    g.add_argument('--exclude-from', type=Path, default=None, metavar='FILE',
                   help='read exclude patterns from FILE, one per line')
    g.add_argument('--no-default-excludes', action='store_true',
                   help=f'do not apply the built-in excludes ({", ".join(DEFAULT_EXCLUDES)})')

    g = p.add_argument_group('scanner')
    g.add_argument('-x', '--same-fs', action='store_true',
                   help='stay on same filesystem (like ncdu -x)')
    g.add_argument('-n', '--dry-run', action='store_true',
                   help='read-only — mutations disabled (like ncdu -r)')
    g.add_argument('--symlinks', choices=[m.value for m in SymlinkMode],
                   default=SymlinkMode.NEVER.value,
                   help='never: compare link targets (default); '
                        'safe: follow links that stay inside the scan root; '
                        'always: follow all links')
    g.add_argument('-L', '--follow-symlinks', dest='symlinks',
                   action='store_const', const=SymlinkMode.ALWAYS.value,
                   help='alias for --symlinks always')
    g.add_argument('--prune-empty-dirs', action='store_true',
                   help='after deleting, remove directories left empty (never removes the root)')

    g = p.add_argument_group('display')
    g.add_argument('-i', '--show-identical', action='store_true',
                   help='show identical files on startup')

    g = p.add_argument_group('output')
    g.add_argument('--report', action='store_true',
                   help='non-interactive: print diff to stdout and exit')
    g.add_argument('--report-fmt', choices=('tsv', 'csv', 'json'),
                   default='tsv', help='output format (default: tsv)')

    g = p.add_argument_group('logging')
    g.add_argument('--log-level', choices=tuple(LOG_LEVELS), default=DEFAULT_LOG_LEVEL,
                   help='least severe messages written to the log (default: info, which includes '
                        'every change made on disk; debug adds troubleshooting detail)')
    g.add_argument('--log-file', type=Path, default=None, metavar='FILE',
                   help=f'append a log to FILE (default: ${LOG_PATH_ENV_VAR} if set, else no log).  '
                        'It contains file paths: do not put it somewhere public')

    p.add_argument('--version', action='version', version=f'%(prog)s {__version__}')

    opts = p.parse_args(argv)

    # Defaults and derived values
    opts.hash_explicit = opts.hash is not None
    opts.hash = opts.hash or opts.cache_algo or DEFAULT_HASH
    cache_out_was_explicit = opts.cache_out_path is not None
    if opts.update_cache and opts.cache_out_path is None:
        opts.cache_out_path = opts.cache
    if cache_out_was_explicit and not opts.update_cache:
        opts.update_cache = True  # if we give the path it means we intend to write to it

    opts.tag_left = sanitise_tag(opts.tag_left)
    opts.tag_right = sanitise_tag(opts.tag_right)

    patterns = () if opts.no_default_excludes else DEFAULT_EXCLUDES
    if opts.exclude_from:
        try:
            patterns += load_exclude_file(opts.exclude_from)
        except OSError as exc:
            p.error(f'--exclude-from: {exc}')
    opts.patterns_all = patterns + tuple(opts.patterns)

    opts.rules = PathRules(opts.patterns_all)
    opts.symlinks = SymlinkMode(opts.symlinks)
    # Update opts obj for client code that reads it directly (e.g. DirRift __init__)

    # ── validation ────────────────────────────────────────────────────────
    if opts.tag_left == opts.tag_right:
        p.error(f'--tag-left and --tag-right must differ (both sanitise to {opts.tag_left!r})')

    if opts.cache_out_path is not None and opts.cache is None:
        p.error('--cache-out-path requires --cache  (use --make-cache to build one)')
    if opts.update_cache and not opts.cache:
        p.error('--update-cache requires --cache')
    if opts.update_cache and opts.dry_run:
        p.error('--update-cache writes to disk and cannot be combined with --dry-run')
    if opts.make_cache is None and opts.right is None:
        p.error('two directories required for comparison  (or use --make-cache)')
    if opts.cache_algo and opts.hash_explicit and opts.cache_algo != opts.hash:
        p.error(f'--cache-algo {opts.cache_algo} is unusable with --hash {opts.hash}')

    if opts.chunk_size < MIN_CHUNK:
        p.error(f'--chunk-size must be at least {MIN_CHUNK} bytes')

    if abs(opts.jobs) > 1024:  # 0 = auto, negative = cpu − N
        p.error('--jobs out of range (max = 1024)')

    return opts


def _run_banner(argv: list[str], level: str) -> str:
    """Two lines opening one run in the log: when, which version, which process, and the command."""
    started = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    return (f'######## {started}  dirrift {__version__}  pid {os.getpid()}  level {level} ########\n'
            f'# dirrift {shlex.join(argv)}\n')


def _start_log(log_file: Path | None, level: str, argv: list[str]) -> None:
    """Log only when asked to; say so on stderr when the log lands elsewhere or nowhere."""
    requested = requested_log_path(log_file)
    if requested is None:
        return
    used = init_log(requested, level, banner=_run_banner(argv, level))
    if used is None:
        print(f'warning: cannot write the log to {requested}; running without a log', file=sys.stderr)
    elif used != requested:
        print(f'warning: cannot write the log to {requested}; logging to {used}', file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point.  Returns 0 = identical, 1 = differences found, 2 = error."""
    argv = sys.argv[1:] if argv is None else argv
    opts = parse_args(argv)
    _start_log(opts.log_file, opts.log_level, argv)

    try:
        make_hasher(opts.hash)
    except (ImportError, ValueError) as exc:
        print(f'error: hash algorithm "{opts.hash}" unavailable — {exc}', file=sys.stderr)
        return 2

    workers = resolve_workers(opts.jobs)

    # ── standalone cache generation ───────────────────────────────────────
    if opts.make_cache:
        dirs = [d.resolve() for d in (opts.left, opts.right) if d is not None]
        for d in dirs:
            if not d.is_dir():
                print(f'error: not a directory: {d}', file=sys.stderr)
                return 2
        generate_cache(dirs, opts.make_cache, opts.hash, workers,
                       opts.chunk_size, opts.cache_sep, opts.same_fs,
                       rules=opts.rules, symlinks=opts.symlinks)
        return 0

    # ── validate dirs for all remaining modes ─────────────────────────────
    for d in filter(None, (opts.left, opts.right)):
        if not d.resolve().is_dir():
            print(f'error: not a directory: {d}', file=sys.stderr)
            return 2

    # ── non-interactive (`--report` or not a TTY) ─────────────────────────
    if opts.report or not sys.stdout.isatty():
        try:
            session = ComparisonSession(Config.from_args(opts))
            session.open_cache()
            warning = session.resolve_algo()
        except (DirriftError, OSError, UnicodeError) as exc:   # unusable or unreadable cache
            print(f'error: {exc}', file=sys.stderr)
            return 2
        if warning:
            print(f'warning: {warning}', file=sys.stderr)

        # An uncaught exception exits with 1, which a script reads as "differences
        # found": every failure here must return 2 instead.
        try:
            left, right = session.scan()           # a root unmounted since the start
        except OSError as exc:
            print(f'error: scan failed: {exc}', file=sys.stderr)
            return 2
        entries = session.compare(left, right)
        report(entries, fmt=opts.report_fmt)
        try:
            n = session.flush_cache()
        except (OSError, UnicodeError) as exc:
            print(f'error: cache not written: {exc}', file=sys.stderr)
            return 2
        if n:
            print(f'+{n} hashes → {opts.cache_out_path}', file=sys.stderr)
        return 1 if any(e.status != FileStatus.IDENTICAL for e in entries) else 0

    # ── interactive comparison ────────────────────────────────────────────
    file_ops = FileOps(dry_run=opts.dry_run)
    try:
        session = ComparisonSession(Config.from_args(opts))
    except DirriftError as exc:              # e.g. the same tree given twice
        print(f'error: {exc}', file=sys.stderr)
        return 2
    from dirrift.app import DirRift
    app = DirRift(session=session, file_ops=file_ops)
    app.run()
    return app.return_code or 0


if __name__ == '__main__':
    main()
