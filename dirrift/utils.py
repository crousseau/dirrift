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


LOG_PATH_ENV_VAR = 'DIRRIFT_LOG'
LOG_LEVELS = {'debug': logging.DEBUG, 'info': logging.INFO, 'warning': logging.WARNING, 'error': logging.ERROR}
DEFAULT_LOG_LEVEL = 'info'
LOG_FORMAT = '%(asctime)s %(levelname)-7s %(process)d %(threadName)-12s %(message)s'   # pid: runs may share a file
LOG_FILE_MODE = 0o600                # the log lists file paths: readable by its owner only


def requested_log_path(log_file: Path | None) -> Path | None:
    """Where the user asked for a log: ``--log-file``, else ``$DIRRIFT_LOG``, else nowhere."""
    if log_file is not None:
        return log_file
    from_env = os.environ.get(LOG_PATH_ENV_VAR)
    return Path(from_env).expanduser() if from_env else None


def _open_private_log(path: Path, banner: str) -> logging.FileHandler:
    """Create *path* readable by its owner only (an existing file keeps its mode), append *banner*."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, LOG_FILE_MODE)
    with os.fdopen(fd, 'a', encoding='utf-8') as fh:
        fh.write(banner)
    return logging.FileHandler(path, mode='a', encoding='utf-8', delay=True)


def init_log(path: Path, level: str = DEFAULT_LOG_LEVEL, banner: str = '') -> Path | None:
    """Start logging to *path*, appending.  Called once from cli.main.

    *banner* is written first, whatever *level* is, so every run is marked in a
    file that several runs append to.  Returns the file actually used: a private
    temporary file when *path* cannot be written, None when neither can.  Never
    raises: logging is not a feature.  Appending keeps the record of earlier runs,
    including what they changed on disk.
    """
    try:
        handler = _open_private_log(path, banner)
    except OSError:
        try:
            fd, name = tempfile.mkstemp(prefix='dirrift-', suffix='.log')     # created with mode 600
            os.close(fd)
            path = Path(name)
            handler = _open_private_log(path, banner)
        except OSError:
            return None
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    _log.addHandler(handler)
    _log.setLevel(LOG_LEVELS[level])
    _log.propagate = False
    return path


def dbg(msg: str) -> None:
    """Detail for troubleshooting: cache keys, fallbacks taken, internal bookkeeping."""
    _log.debug(msg)


def log_info(msg: str) -> None:
    """What happened: scan and cache summaries, every change made on disk."""
    _log.info(msg)


def log_warning(msg: str) -> None:
    """Something was skipped or degraded, but the run carried on correctly."""
    _log.warning(msg)


def log_error(msg: str) -> None:
    """An operation failed, or a check refused to go ahead."""
    _log.error(msg)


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
            log_warning(f'F_FULLFSYNC refused ({exc}); using fsync')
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
        log_warning(f'cache lock unavailable: {exc}')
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
