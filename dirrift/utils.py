# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""
General-purpose helpers with no domain knowledge.

``fmt_size``      — bytes → human-readable string  (1.2 MiB, 934.0 B …)
``fmt_mtime``     — epoch float → readable timestamp  (2024-03-15 14:22)
``resolve_workers`` — interprets --jobs value: 0=auto, negative=cpu−N
``on_device``     — stat-based same-filesystem guard for --same-fs walks
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from datetime import datetime

from pathlib import Path


SIZE_UNITS = ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB')
KIB = 1024
SIZE_BASE  = KIB
MIB = KIB * KIB

_TAG_OK = re.compile(r'[^A-Za-z0-9._-]+')

_log = logging.getLogger('dirrift')
_log.addHandler(logging.NullHandler())


def _default_log_path() -> Path:
    log_path_env_var = os.environ.get('DIRRIFT_LOG')
    if log_path_env_var:
        return Path(log_path_env_var).expanduser()
    base = os.environ.get('XDG_STATE_HOME') or (Path.home() / '.local' / 'state')
    return Path(base) / 'dirrift' / f'dirrift-{os.getpid()}.log'


def init_debug_log(path: Path | None = None) -> Path | None:
    """Called once from cli.main.  Never raises: logging is not a feature."""
    p = path or _default_log_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        h = logging.FileHandler(p, mode='w', encoding='utf-8', delay=True)
    except OSError:
        try:
            fd, name = tempfile.mkstemp(prefix='dirrift-', suffix='.log')
            os.close(fd)
            p = Path(name)
            h = logging.FileHandler(p, mode='w', delay=True)
        except OSError:
            return None
    h.setFormatter(logging.Formatter('%(asctime)s %(threadName)-12s %(message)s'))
    _log.addHandler(h)
    _log.setLevel(logging.DEBUG)
    _log.propagate = False
    return p


def dbg(msg: str) -> None:
    _log.debug(msg)


def sanitise_tag(tag: str) -> str:
    """Tags land in filenames; keep them portable (no '/', no ':', no spaces)."""
    clean = _TAG_OK.sub('-', tag).strip('-.')
    return clean or 'X'

def tagged_name(path: Path, tag: str) -> Path:
    """``photos/a.tar.gz`` + ``LEFT`` → ``photos/a.tar.LEFT.gz``."""
    return path.with_name(f'{path.stem}.{tag}{path.suffix}')


def fmt_size(n: int | None) -> str:
    """Human-readable size using binary units."""
    if n is None or n < 0:  # This includes the UNKNOWN_SIZE sentinel, which is -1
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


def resolves_inside(path: Path, root: Path) -> bool:
    """True when *path* fully resolves to a location under *root*."""
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def same_object(a: os.stat_result, b: os.stat_result) -> bool:
    """True when two ``stat`` results describe one object on disk.

    ``(st_dev, st_ino)`` settles it within one mount — this catches the same
    directory given twice, bind mounts and followed symlinks.  Two mounts of
    one NFS export report *different* ``st_dev`` for the same inode, so equal
    inode numbers **and** equal ``st_ctime_ns`` also count: ctime is set by the
    kernel on every change and no copy tool can preserve it, so an independent
    copy that matches both is not a realistic coincidence.  Inode 0 (synthetic,
    some FUSE/SMB filesystems) carries no information and is not compared.

    A false positive only ever *refuses* an action — the safe direction.
    """
    if (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino):
        return True
    return a.st_ino != 0 and a.st_ino == b.st_ino and a.st_ctime_ns == b.st_ctime_ns


def posix_join(prefix: str, name: str) -> str:
    """Join a root-relative directory prefix and an entry name, POSIX-separated."""
    rel = f'{prefix}/{name}' if prefix else name
    return rel.replace(os.sep, '/') if os.sep != '/' else rel


def glob_to_regex(pat: str) -> str:
    """Translate a glob to a regex fragment.

    ``*`` matches within one path segment, ``**`` crosses separators,
    ``?`` matches one non-separator character, ``[…]`` is a character class
    (``!`` or ``^`` negates).  A ``**/`` component is optional, so
    ``a/**/b`` matches ``a/b`` as well as ``a/x/y/b``.
    """
    out: list[str] = []
    i, n = 0, len(pat)
    while i < n:
        c = pat[i]
        if c == '*':
            if pat.startswith('**', i):
                if pat.startswith('/', i + 2):
                    out.append('(?:.*/)?')          # optional component
                    i += 3
                else:
                    out.append('.*')
                    i += 2
            else:
                out.append('[^/]*')
                i += 1
        elif c == '?':
            out.append('[^/]')
            i += 1
        elif c == '[':
            j = i + 1
            if j < n and pat[j] in '!^':
                j += 1
            if j < n and pat[j] == ']':
                j += 1
            while j < n and pat[j] != ']':
                j += 1
            if j >= n:                              # unterminated → literal
                out.append(r'\[')
                i += 1
            else:
                body = pat[i + 1:j].replace('\\', '\\\\')
                if body[:1] in ('!', '^'):
                    body = '^' + body[1:]
                out.append(f'[{body}]')
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    return ''.join(out)

def full_fsync(fd: int) -> None:
    """Flush *fd* to stable storage, including the drive's own write cache.

    On macOS ``fsync()`` only hands the data to the drive, which may keep it in
    its volatile cache: a power cut can still lose it.  ``F_FULLFSYNC`` asks the
    drive to commit.  Filesystems that refuse it (some network mounts) get a
    plain ``fsync``, which is also what every other platform uses.
    """
    try:
        import fcntl
    except ImportError:                      # Windows
        fcntl = None
    if fcntl is not None and hasattr(fcntl, 'F_FULLFSYNC'):
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
        except OSError as exc:
            dbg(f'F_FULLFSYNC refused ({exc}); using fsync')
    os.fsync(fd)


def lock_exclusive(fh) -> bool:
    """Take an advisory exclusive lock on *fh*, if the platform offers one.

    Prevents two dirrift runs from interleaving rows into a shared cache.  It is
    *advisory*: a foreign tool appending to the same file is not blocked, and on
    some NFS configurations locking silently does nothing.  Returns whether a
    lock was actually taken, for diagnostics only — callers proceed either way,
    since refusing to write would be worse than a small race condition.
    """
    try:
        import fcntl
    except ImportError:                      # Windows
        return False
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        return True
    except OSError as exc:
        dbg(f'cache lock unavailable: {exc}')
        return False


def unlock(fh) -> None:
    """Release the advisory lock.  Closing the file would do it too."""
    try:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except (ImportError, OSError):
        pass


HEX_PATTERN = re.compile(r'[0-9a-fA-F]+')

def is_hex_string(s: str) -> bool:
    """Return True if *s* is a non-empty hex string (0-9, a-f, A-F)."""
    return bool(HEX_PATTERN.fullmatch(s))
