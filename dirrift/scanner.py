# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""Directory scanning, tree comparison, and cache generation.

Scanning
--------
``scan_directory``    — walk a root, return ``{rel_path: ScannedFile}``.
                        Dot-entries are included by default, except ``patterns.DEFAULT_EXCLUDES``.
``_scan_one``         — lstat one entry and classify it into a ``FileKind``
``_detect_overlap``   — detect when one root is nested inside the other;
                        returns the path to exclude from each side's scan

Three reasons an entry is not walked, deliberately distinguished:

======== ================================== ==========================
category cause                               visibility
======== ================================== ==========================
intent   ``PathRules.skips``                 silent, counted in ``hits``
policy   ``--same-fs``, symlink loop         ``FileKind.SKIPPED`` row
failure  ``OSError``                         ``FileKind.ERROR`` row
======== ================================== ==========================

Policy prunes are recorded rather than dropped because they can be
*asymmetric*: a mount point on one side and a plain directory on the other
would otherwise manufacture thousands of RIGHT_ONLY rows with no explanation.

Comparison
----------
``compare_directories`` — diff two scanned trees; same-size pairs are hashed
                          in parallel via the hashing pipeline
``_pair_status``        — resolve one pair without hashing where possible
``_classify_entries``   — bucket every rel path into IDENTICAL/DIFFERENT/
                          LEFT_ONLY/RIGHT_ONLY; queues same-size pairs for hashing

Cache generation
----------------
``generate_cache``  — standalone mode: scan dirs, hash regular files in
                      parallel, write a CSV cache suitable for ``--cache``
"""
from __future__ import annotations

import csv
import os
import stat
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dirrift.hashing import ERR_PREFIX, HashCache, hash_file, _hash_and_update, NULL, write_cache_csv
from dirrift.model import (CACHE_COLUMNS, FileEntry, FileKind, FileStatus, ScannedFile,
                           Side, STATUS_ORDER, SymlinkMode, UNKNOWN_ST_DEV, UNKNOWN_SIZE, cache_columns)
from dirrift.patterns import PathRules
from dirrift.utils import resolves_inside, dbg, posix_join, MIB

#: kinds that cannot be compared byte-for-byte on either side
_UNCOMPARABLE = (FileKind.ERROR, FileKind.SPECIAL, FileKind.SKIPPED)


def _follows_link(p: Path, mode: SymlinkMode, root: Path) -> bool:
    """Whether *p*, known to be a symlink, should be dereferenced."""
    if mode is SymlinkMode.ALWAYS:
        return True
    if mode is SymlinkMode.NEVER:
        return False
    return resolves_inside(p, root)


# REFACTOR: long and complex; break into smaller functions, esp. the directory loop
def _scan_one(p: Path, *, mode: SymlinkMode = SymlinkMode.NEVER, root: Path | None = None) -> ScannedFile:
    """lstat one entry and classify it.  Dereferences only when *mode* allows.

    ``dev`` carries the device of whichever inode was measured — the target for
    a followed link, the link itself otherwise — so callers never need a second
    stat to answer the ``--same-fs`` question.
    """
    try:
        st = p.lstat()
    except OSError as exc:  # On error, create an empty ScannedFile with kind=ERROR and the error message
        return ScannedFile.unresolved(p, FileKind.ERROR, str(exc))

    if stat.S_ISLNK(st.st_mode):
        follow = (mode is SymlinkMode.ALWAYS
                  or (mode is SymlinkMode.SAFE and root is not None and resolves_inside(p, root)))
        if follow:
            try:
                tst = p.stat()                       # dereference
            except OSError as exc:
                return ScannedFile.unresolved(p, FileKind.ERROR, f'broken link: {exc}')
            if not stat.S_ISREG(tst.st_mode):
                return ScannedFile.unresolved(p, FileKind.SPECIAL, 'link to non-regular file')
            # Success -> Real file, return its size and mtime (not the link's)
            return ScannedFile(p, tst.st_size, tst.st_mtime, tst.st_mtime_ns, FileKind.REGULAR, dev=tst.st_dev)
        try:
            target = os.readlink(p)
        except OSError as exc:
            return ScannedFile.unresolved(p, FileKind.ERROR, str(exc))
        # No content was measured — this link was deliberately not dereferenced.
        # ``kind is SYMLINK`` implies exactly that; the size column says the same.
        # ``_pair_status`` resolves links on ``link_target``, never on size.
        return ScannedFile(p, UNKNOWN_SIZE, st.st_mtime, st.st_mtime_ns, FileKind.SYMLINK,
                           link_target=target, dev=st.st_dev)

    if stat.S_ISREG(st.st_mode):
        return ScannedFile(p, st.st_size, st.st_mtime, st.st_mtime_ns, FileKind.REGULAR, dev=st.st_dev)

    # Still not handled: directories, FIFOs, sockets, device files, etc. -> Unsupported type
    return ScannedFile(p, UNKNOWN_SIZE, st.st_mtime, st.st_mtime_ns, FileKind.SPECIAL,
                       error=f'unsupported type: {stat.filemode(st.st_mode)[0]}',
                       dev=st.st_dev)

class DirScanner:
    """Directory walker.  Configuration is fixed; ``run()`` may be called again.

    Every ``run()`` re-derives per-walk state, including the root's device and
    inode: a rescan exists because the filesystem changed, so a device number
    captured before an unmount must not be trusted.

    Three reasons an entry is not walked, deliberately distinguished:

    ======== ================================= ===========================
    category cause                              visibility
    ======== ================================= ===========================
    intent   ``rules``, overlap ``exclude``     silent, ``n_excluded``
    policy   ``same_fs``, symlink loop          ``SKIPPED`` row, ``n_skipped``
    failure  ``OSError``                        ``ERROR`` row, ``n_errors``
    ======== ================================= ===========================

    Policy prunes are recorded because, unlike the other two, they can fire on
    one side only — a mount point opposite a plain directory would otherwise
    manufacture thousands of unexplained LEFT_ONLY rows.

    ``on_error`` is live feedback; every failure it sees is *also* in the
    returned mapping.  Do not accumulate its arguments into a second list.

    Not thread-safe: one instance, one walk at a time.
    """

    __slots__ = ('root', 'rules', 'symlinks', 'same_fs', 'exclude', 'on_error',
                 'prefix', 'follow_links',
                 'files', 'seen_dirs', 'root_dev',
                 'n_excluded', 'n_skipped', 'n_errors')

    def __init__(self, root: Path, *, same_fs: bool = False, exclude: Path | None = None,
                 rules: PathRules | None = None, symlinks: SymlinkMode = SymlinkMode.NEVER,
                 on_error: Callable[[ScannedFile], None] | None = None) -> None:
        self.root         = root.resolve()
        self.same_fs      = same_fs
        self.exclude      = exclude.resolve() if exclude else None
        self.rules        = rules
        self.symlinks     = SymlinkMode(symlinks)
        self.on_error     = on_error
        self.prefix       = str(self.root).rstrip(os.sep) + os.sep
        self.follow_links = self.symlinks is not SymlinkMode.NEVER
        self._reset()

    def _reset(self) -> None:
        """Per-walk state.  Re-stats the root — mounts change between scans."""
        st = self.root.stat()
        self.root_dev  = st.st_dev if self.same_fs else None
        self.seen_dirs = {(st.st_dev, st.st_ino)}     # seed: root/link -> root
        self.files: dict[str, ScannedFile] = {}
        self.n_excluded = self.n_skipped = self.n_errors = 0

    # ── recording ─────────────────────────────────────────────────────────
    def _notify(self, sf: ScannedFile) -> None:
        dbg(f'scan error: {sf.path}: {sf.error}')
        if self.on_error is not None:
            self.on_error(sf)

    def _record(self, rel: str, sf: ScannedFile) -> None:
        """The only path by which an entry enters the result or moves a counter."""
        if sf.kind is FileKind.ERROR:
            self.n_errors += 1
            self._notify(sf)
        elif sf.kind is FileKind.SKIPPED:
            self.n_skipped += 1
        self.files[rel] = sf

    def _excluded(self, rel: str, name: str, is_dir: bool) -> bool:
        """User intent — silent, but counted per side, unlike ``rules.hits``."""
        if self.rules is not None and self.rules.skips(rel, name, is_dir):
            self.n_excluded += 1
            return True
        return False

    def _rel_of(self, name: str | bytes) -> str | None:
        """Absolute path from an exception → root-relative key, or None if outside."""
        s = os.fsdecode(name)
        if s.startswith(self.prefix):
            return s[len(self.prefix):].replace(os.sep, '/')
        return '.' if Path(s) == self.root else None

    def _on_walk_error(self, exc: OSError) -> None:
        """``os.walk`` could not list a directory — the one failure it cannot return."""
        name = getattr(exc, 'filename', None)
        rel = self._rel_of(name) if name is not None else None
        sf = ScannedFile.unresolved(Path(os.fsdecode(name)) if name else self.root,
                                    FileKind.ERROR, str(exc))
        if rel is None:
            self._notify(sf)          # reportable, but no key that both sides would share
        else:
            self._record(rel, sf)

    # ── decisions ─────────────────────────────────────────────────────────
    def _classify(self, p: Path) -> ScannedFile:
        return _scan_one(p, mode=self.symlinks, root=self.root)

    def _dir_decision(self, p: Path) -> ScannedFile | None:
        """``None`` means descend.  Anything else is a row to record."""
        if p.is_symlink() and not _follows_link(p, self.symlinks, self.root):
            return self._classify(p)                  # record the link, do not descend
        try:
            st = p.stat()
        except OSError as exc:
            return ScannedFile.unresolved(p, FileKind.ERROR, str(exc))
        if self.root_dev is not None and st.st_dev != self.root_dev:
            return ScannedFile.unresolved(p, FileKind.SKIPPED, 'filesystem boundary (--same-fs)')
        ino = (st.st_dev, st.st_ino)
        if ino in self.seen_dirs:
            return ScannedFile.unresolved(p, FileKind.SKIPPED, 'symlink loop')
        self.seen_dirs.add(ino)
        return None

    # ── walk ──────────────────────────────────────────────────────────────
    def run(self) -> dict[str, ScannedFile]:
        """Walk the root, return ``{relative_path: ScannedFile}``."""
        self._reset()
        for dirpath, dirs, files in os.walk(self.root, followlinks=self.follow_links,
                                            onerror=self._on_walk_error):
            dprefix = dirpath[len(self.prefix):] if dirpath.startswith(self.prefix) else ''
            keep: list[str] = []

            # Directories first, so they can be pruned before descent.
            for d in sorted(dirs):
                p, rel = Path(dirpath) / d, posix_join(dprefix, d)
                if self._excluded(rel, d, True):
                    continue                                  # intent — silent
                if self.exclude is not None and p.resolve() == self.exclude:
                    continue                                  # overlap — silent
                record = self._dir_decision(p)
                if record is None:
                    keep.append(d)
                else:
                    self._record(rel, record)
            dirs[:] = keep

            for name in sorted(files):
                p, rel = Path(dirpath) / name, posix_join(dprefix, name)
                if self._excluded(rel, name, False):
                    continue                                  # intent — silent
                sf = self._classify(p)
                # sf.dev is the device of whichever inode _scan_one measured — the
                # target for a followed link, the link itself otherwise.  No second
                # stat, and no gap between the size recorded and the device approved.
                if self.root_dev is not None and sf.dev not in (UNKNOWN_ST_DEV, self.root_dev):
                    sf = ScannedFile.unresolved(p, FileKind.SKIPPED,
                                                'filesystem boundary (--same-fs)')
                self._record(rel, sf)
        return self.files


def scan_directory(root: Path, *, same_fs: bool = False, exclude: Path | None = None,
                   rules: PathRules | None = None, symlinks: SymlinkMode = SymlinkMode.NEVER,
                   on_error: Callable[[ScannedFile], None] | None = None) -> dict[str, ScannedFile]:
    """Walk *root* once.  Use ``DirScan`` directly to keep the counters or rescan."""
    return DirScanner(root, same_fs=same_fs, exclude=exclude, rules=rules,
                      symlinks=symlinks, on_error=on_error).run()

def _detect_overlap(left: Path, right: Path) -> tuple[Path | None, Path | None]:
    """Detect if one dir is inside the other.

    Returns (exclude_from_left_scan, exclude_from_right_scan).
    """
    left_resolved, right_resolved = left.resolve(), right.resolve()
    try:
        right_resolved.relative_to(left_resolved)
        return right_resolved, None  # right is inside left
    except ValueError:
        pass
    try:
        left_resolved.relative_to(right_resolved)
        return None, left_resolved  # left is inside right
    except ValueError:
        pass
    return None, None


# FIXME: check duplicated code
def _pair_status(lf: ScannedFile, rf: ScannedFile) -> tuple[FileStatus, str | None] | None:
    """Resolve a two-sided pair, or return None if hashing is required."""
    if lf.kind in _UNCOMPARABLE or rf.kind in _UNCOMPARABLE:
        return FileStatus.ERROR, lf.error or rf.error or 'not comparable'
    if lf.kind is not rf.kind:
        # a 4-byte symlink and a 4-byte regular file are not the same object
        return FileStatus.DIFFERENT, f'{lf.kind.name.lower()} vs {rf.kind.name.lower()}'
    if lf.kind is FileKind.SYMLINK:
        if lf.link_target == rf.link_target:
            return FileStatus.IDENTICAL, None
        return FileStatus.DIFFERENT, 'link target differs'
    if lf.size != rf.size:
        return FileStatus.DIFFERENT, None      # sizes differ — no hash needed
    return None                                # same-size regular pair → hash


def _classify_entries(left: dict[str, ScannedFile], right: dict[str, ScannedFile]) -> \
        tuple[dict[str, FileEntry], list[tuple[Side, str, ScannedFile]]]:
    """Bucket every relative path; queue same-size regular pairs for hashing."""
    entries: dict[str, FileEntry] = {}
    to_hash: list[tuple[Side, str, ScannedFile]] = []

    for rel in sorted(set(left) | set(right)):
        lf, rf = left.get(rel), right.get(rel)
        note: str | None = None

        if lf and rf:
            resolved = _pair_status(lf, rf)
            if resolved is None:
                # Tentative ERROR, not IDENTICAL: any entry that never receives a
                # digest — cancelled, failed, dropped — must not read as a match.
                status, note = FileStatus.ERROR, 'hash not computed'
                to_hash.extend([(Side.LEFT, rel, lf), (Side.RIGHT, rel, rf)])
            else:
                status, note = resolved
        elif lf:
            status = FileStatus.ERROR if lf.kind is FileKind.ERROR else FileStatus.LEFT_ONLY
            note = lf.error
        else:
            status = FileStatus.ERROR if rf.kind is FileKind.ERROR else FileStatus.RIGHT_ONLY
            note = rf.error

        entry = FileEntry.from_scan(rel, status, lf, rf)
        entry.error = note
        entries[rel] = entry
    return entries, to_hash


def compare_directories(left: dict[str, ScannedFile], right: dict[str, ScannedFile],
                        algo: str, workers: int, chunk: int = MIB,
                        cache: HashCache | None = None,
                        progress_cb: Callable[[int, int, str], None] | None = None,
                        cancel: threading.Event | None = None) -> list[FileEntry]:
    """Compare two scanned trees.  Same-size regular files are hashed in parallel."""
    entries, to_hash = _classify_entries(left, right)
    if to_hash:
        _hash_and_update(entries, to_hash, algo, workers, chunk, cache, progress_cb, cancel)
    return sorted(entries.values(), key=lambda e: (STATUS_ORDER[e.status], e.rel_path))


def generate_cache(dirs: list[Path], output: Path, algo: str, workers: int,
                   chunk: int, sep: str, same_fs: bool,
                   rules: PathRules | None = None,
                   symlinks: SymlinkMode = SymlinkMode.NEVER) -> None:
    """Scan *dirs*, hash regular files in parallel, write a cache CSV to *output*.

    Only ``FileKind.REGULAR`` entries are written.  The hash column is named
    after *algo* so a reader can identify it without re-hashing anything, and
    mtimes are explicit integer nanoseconds.
    """
    all_files: list[ScannedFile] = []
    for d in dirs:
        print(f'Scanning {d} …', file=sys.stderr)
        # One PathRules instance per walk because object mutates
        tree = scan_directory(d, same_fs=same_fs,
                              rules=PathRules(rules.patterns) if rules else None,
                              symlinks=symlinks)
        regular = [sf for sf in tree.values() if sf.kind is FileKind.REGULAR]
        all_files.extend(regular)
        print(f'  {len(regular):,} regular files ({len(tree):,} entries)', file=sys.stderr)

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
        if digest.startswith(NULL):            # any sentinel
            return None
        return str(sf.path), digest, str(sf.size), str(sf.mtime_ns)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = [r for r in pool.map(_task, all_files) if r is not None]

    print(file=sys.stderr)  # newline after progress

    n = write_cache_csv(output, cache_columns(algo), results, sep)
    n_failed = total - n
    failed_detail = f'({n_failed:,} unreadable, omitted)' if n_failed else ''
    print(f'Wrote {n:,} entries → {output}    {failed_detail}', file=sys.stderr)

