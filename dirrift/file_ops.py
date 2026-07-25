# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""Disk-mutating file operations.

``FileOps`` is the **only** class allowed to modify the filesystem.
Every mutating method is decorated with ``@_mutates`` which raises
``RuntimeError`` in dry-run mode, making read-only operation trivially
enforceable at the call site.

Operations
----------
``preflight``  — verify a file still exists and hasn't changed since scan
``delete``     — unlink a single file
``copy``       — copy with atomic rename via temp file and optional hash verify
``keep_both``  — rename both conflicting versions with LEFT/RIGHT suffixes
                 and cross-copy, so both sides end up with both versions
"""
from __future__ import annotations

import functools
import shutil
from pathlib import Path

from dirrift.hashing import hash_file


def _mutates(fn):
    """Decorator for FileOps methods that modify disk. Gates on dry_run."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        if self._dry_run:
            raise RuntimeError(f'dry-run mode — {fn.__name__} disabled')
        return fn(self, *args, **kwargs)
    return wrapper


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
        """Copy *src* → *dst*
        - atomically via temp file
        - with optional hash verify.

        .. WARNING::
            DISK MUTATION.
        """
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + '.dirrift_tmp')
        try:
            shutil.copy2(src, tmp)
            src_st, tmp_st = src.stat(), tmp.stat()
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
        Rename both conflicting versions with side suffixes and cross-copy.

        .. HINT::
            Intended for the "I'll deal with this later" case — both sides end up
            with both versions (file.LEFT.ext and file.RIGHT.ext) so the trees
            match and the conflict can be resolved at leisure.

        .. WARNING::
            DISK MUTATION — 2 renames + 2 copies.

        Returns (left_tagged, right_tagged).
        """
        def _suffixed(p: Path, tag: str) -> Path:
            return p.with_name(f'{p.stem}.{tag}{p.suffix}')

        l_tagged = _suffixed(left,  'LEFT')
        r_tagged = _suffixed(right, 'RIGHT')

        # rename originals
        left.rename(l_tagged)
        right.rename(r_tagged)

        # cross-copy so both sides have both versions
        self.copy(l_tagged, r_tagged.parent / l_tagged.name, verify_hash=verify_hash)
        self.copy(r_tagged, l_tagged.parent / r_tagged.name, verify_hash=verify_hash)

        return l_tagged, r_tagged
