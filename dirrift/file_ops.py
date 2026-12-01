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

import contextlib
import functools
import json
import os
import shutil
import stat
from pathlib import Path

from dirrift.hashing import hash_file
from dirrift.model import MutationRequirement
from dirrift.utils import dbg, full_fsync, same_object, tagged_name, log_info, log_warning, log_error
from dirrift.exceptions import AliasError


@contextlib.contextmanager
def _raw_fd(path: Path, flags: int):
    """``os.open`` as a context manager.  Unlike ``open()``, works on directories."""
    fd = os.open(path, flags)          # outside the try: if this raises there is nothing to close
    try:
        yield fd
    finally:
        os.close(fd)


def _fsync_file(path: Path) -> None:
    """Flush *path*'s data and inode to stable storage.  Raises on failure.

    ``os.replace`` is atomic for the *name*, not for the *data*: on XFS (and
    btrfs, and ext4 with ``noauto_da_alloc``) a crash shortly after the rename
    can leave the new name pointing at a zero-length file.  For an overwrite
    that means the old version is gone and the new one never arrived.

    Read-only on purpose: ``copy2`` has already copied the source's mode, so a
    0444 source gives a 0444 temp file that ``O_RDWR`` could not reopen.
    POSIX fsync does not care how the descriptor was opened.
    """
    if os.name == 'nt':                # FlushFileBuffers needs a writable handle — see above
        return
    with _raw_fd(path, os.O_RDONLY) as fd:
        full_fsync(fd)


def _fsync_dir(path: Path) -> None:
    """Make a rename/create inside *path* durable.  Best effort, never raises.

    By the time this runs the rename has happened; there is nothing to roll
    back, so a failure (some network filesystems refuse) is logged, not fatal.
    """
    if os.name == 'nt':                # directories cannot be opened this way
        return
    try:
        with _raw_fd(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)) as fd:
            full_fsync(fd)
    except OSError as exc:
        log_warning(f'fsync({path}) failed: {exc}')


def _refuse_symlinked_parents(dst: Path, root: Path) -> None:
    """Raise unless every existing directory between *root* and *dst* is a real directory."""
    try:
        rel = dst.parent.relative_to(root)
    except ValueError:
        raise OSError(f'{dst} is outside {root} — not copied') from None
    here = root
    for part in rel.parts:
        here = here / part
        if here.is_symlink():
            raise OSError(f'{here.relative_to(root)} is a symlink — not writing through it: {dst.name}')


def _leads_to_same_file(link: Path, path: Path) -> bool:
    """True when following *link* ends at the file *path* is, or at the file it points to.

    Compared by resolved name and by inode, so a bind mount between the two
    names does not hide it.  A false positive only refuses a delete.
    """
    if os.path.realpath(link) == os.path.realpath(path):
        return True
    return same_object(os.stat(link), os.stat(path))


def _rename_if_destination_free(tmp: Path, dst: Path) -> None:
    """Rename *tmp* to *dst*, but refuse if *dst* already exists.

    A plain rename silently replaces an existing *dst*.  Hard-linking *tmp* as
    *dst* does not: ``os.link`` raises ``FileExistsError``, and does so
    atomically.  The caller removes the *tmp* name afterwards.
    Filesystems without hard links (FAT, some SMB mounts) fall back to
    "check that *dst* is absent, then rename", which leaves a window of
    microseconds instead of the length of the copy.
    """
    try:
        if not tmp.is_symlink():
            os.link(tmp, dst)
        elif os.link in os.supports_follow_symlinks:
            os.link(tmp, dst, follow_symlinks=False)     # link the reproduced symlink itself
        else:
            # Plain link() follows a symlink on macOS (it would hard-link the target),
            # and asking for follow_symlinks=False where linkat() is missing raises
            # NotImplementedError: use the fallback below.
            raise OSError('linkat() unavailable for a symlink')
    except FileExistsError:
        raise OSError(f'destination appeared during the copy — not overwritten: {dst.name}') from None
    except OSError as exc:
        dbg(f'copy: hard link unavailable for {dst} ({exc}); falling back to check + replace')
        if os.path.lexists(dst):
            raise OSError(f'destination appeared during the copy — not overwritten: {dst.name}') from None
        os.replace(tmp, dst)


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

    def preflight(self, req: MutationRequirement) -> str | None:
        """Verify file exists and hasn't changed.  Returns error string or None."""
        try:
            if req.must_exist and req.follow_symlinks:
                st = req.path.stat()        # the file a symlink points to, as the scan saw it
            else:
                st = req.path.lstat()
        except FileNotFoundError:
            return None if not req.must_exist else f'gone: {req.path.name}'
        except OSError as exc:
            return f'unreadable: {req.path.name} ({exc})'
        if not req.must_exist:
            return f'destination appeared: {req.path.name}'          # data-loss guard
        if stat.S_ISDIR(st.st_mode):
            return f'is a directory: {req.path.name}'
        if req.size is not None and req.size >= 0 and st.st_size != req.size:  # size < 0 == "unknown size" sentinel
            return f'size changed: {req.path.name} ({req.size} → {st.st_size})'
        if req.mtime is not None and abs(st.st_mtime - req.mtime) > 0.01:
            return f'mtime changed: {req.path.name}'
        return None

    def preflight_all(self, checks: tuple[MutationRequirement, ...]) -> str | None:
        for req in checks:
            err = self.preflight(req)
            if err is not None:
                return err
        return None

    @_mutates
    def journal_conflict(self, record: dict, journal: Path) -> None:
        """Append one JSON line describing a parked conflict.

        A log of what happened, not a live index: if the files are renamed later
        the journal does not follow them.  Filenames carry the tags precisely so
        that the journal is never load-bearing.
        """
        journal.parent.mkdir(parents=True, exist_ok=True)
        with open(journal, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + '\n')

    @_mutates
    def delete(self, path: Path, twin: Path | None = None) -> None:
        """Unlink *path*.  ⚠ DISK MUTATION.

        *twin* is the copy that justifies the delete — the other side of an
        IDENTICAL pair.  When given, refuse if *path* and *twin* are the same
        directory entry seen twice (bind mount, double NFS mount, followed
        symlink), and verify afterwards that *twin* survived.

        Hard links are fine: two entries in two different directories sharing
        an inode lose nothing when one goes, so the test is on the *parent
        directories*, not on the files.

        A *twin* that is itself a symlink leading to *path* is refused too
        (``--symlinks always``): once *path* is gone, the link leads nowhere.
        When *path* is a symlink to the same file as *twin*, the delete is refused
        as well, although only the link would go: stricter than needed, never unsafe.
        """
        if twin is not None:
            try:
                same_dir = same_object(os.stat(path.parent), os.stat(twin.parent))
                twin_is_a_link_to_path = twin.is_symlink() and _leads_to_same_file(twin, path)
            except OSError as exc:
                raise OSError(f'cannot verify the other copy of {path.name}: {exc}') from exc
            if same_dir:
                raise AliasError(f'{path} and {twin} are the same file seen twice — deleting one would delete both')
            if twin_is_a_link_to_path:
                raise AliasError(f'{twin} is a symlink to {path} — deleting {path.name} would leave no copy')
        path.unlink()
        log_info(f'deleted {path}')
        if twin is not None and not os.path.lexists(twin):
            raise AliasError(f'{twin} disappeared when {path} was deleted — the two trees share storage; batch stopped')

    @_mutates
    def prune_empty_dirs(self, start: Path, stop_at: Path) -> list[Path]:
        """Remove *start*, then its ancestors, while they are empty.

        Stops below ``stop_at`` (the scan root is never removed) and at the first
        non-empty directory.  Uses ``rmdir``, which cannot remove a non-empty
        directory — the safety property is enforced by the kernel, not by us.

        Returns the directories removed, child → parent.
        """
        removed: list[Path] = []
        root = stop_at.resolve()
        current = start
        while True:
            try:
                here = current.resolve()
            except OSError:
                break
            if here == root or not here.is_relative_to(root):  # stop at root or outside of root
                break
            try:
                current.rmdir()  # Try to remove the directory; will fail if not empty
            except OSError:
                break
            removed.append(current)
            log_info(f'removed empty directory {current}')
            current = current.parent
        return removed

    @_mutates
    def copy(self, src: Path, dst: Path, verify_hash: str | None = None, *, follow_symlinks: bool = True,
             replacing: MutationRequirement | None = None, confine_to: Path | None = None) -> None:
        """Copy *src* → *dst* atomically via a temp file, with optional hash verify.

        When *follow_symlinks* is False a symlink is reproduced as a symlink:
        under ``--symlinks never`` the compared content **is** the link target
        string, so materialising the target here would resolve a difference the
        user never saw.

        *replacing* says what may be replaced.  ``None`` (the default): *dst*
        must not exist, and the copy refuses to replace anything that appeared
        while it ran — the copy of a large file takes minutes, and the caller's
        preflight only covered the moment before it started.  A ``MutationRequirement``:
        *dst* is re-checked against it immediately before the replace, so a
        version modified during the copy is not silently destroyed.

        *confine_to* is the root *dst* must stay inside.  With ``--symlinks
        never`` a symlinked directory is not part of the compared tree, yet
        ``mkdir``/``copy2`` would write through it into wherever it points.

        .. WARNING::
            DISK MUTATION.
        """
        if confine_to is not None:
            _refuse_symlinked_parents(dst, confine_to)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + '.dirrift_tmp')   # (WARNING: with_suffix fails on dotfiles)
        # A leftover from a killed run may be a *symlink*; copy2 would write
        # through it to wherever it points.  Our own temp name — always safe to drop.
        tmp.unlink(missing_ok=True)
        try:
            if not follow_symlinks and src.is_symlink():
                target = os.readlink(src)
                os.symlink(target, tmp)           # reproduce the link itself
                if os.readlink(tmp) != target:          # cheap equivalent of hash verify
                    raise OSError('symlink target mismatch after copy')
            else:
                shutil.copy2(src, tmp)
                src_st, tmp_st = src.stat(), tmp.stat()
                if src_st.st_size != tmp_st.st_size:
                    raise OSError(f'size mismatch: src={src_st.st_size} dst={tmp_st.st_size}')
                if verify_hash:
                    src_h = hash_file(src, verify_hash)
                    dst_h = hash_file(tmp, verify_hash)
                    if src_h != dst_h:
                        raise OSError(f'hash mismatch after copy: {src_h} != {dst_h}')
                _fsync_file(tmp)   # data on disk BEFORE the name points at it
            if replacing is None:
                _rename_if_destination_free(tmp, dst)
            else:
                err = self.preflight(replacing)
                if err is not None:
                    raise OSError(f'{err} during the copy — not overwritten')
                os.replace(tmp, dst)   # atomic replace; Path.rename() fails on Windows if dst exists
            _fsync_dir(dst.parent) # …and the rename itself survives a crash
            log_info(f'copied {src} → {dst}' + (' (replaced the previous version)' if replacing else ''))
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError as exc:                       # must not mask the real failure
                log_warning(f'copy: could not remove {tmp}: {exc}')

    @_mutates
    def keep_both(self, left: Path, right: Path, verify_hash: str | None = None, *,
                  tags: tuple[str, str] = ('LEFT', 'RIGHT'),
                  follow_symlinks: bool = True) -> tuple[Path, Path]:
        """
        Rename both conflicting versions with side suffixes and cross-copy.

        .. HINT::
            Intended for the "I'll deal with this later" case — both sides end up
            with both versions (file.LEFT.ext and file.RIGHT.ext) so the trees
            match and the conflict can be resolved at leisure.

        .. WARNING::
            DISK MUTATION — 2 renames + 2 copies.

        Not transactional, by choice:

        - a failed cross-copy leaves the renames in place (both versions are
          still on disk, under their tagged names) and re-raises;
        - the four target names are checked immediately before the renames, but
          ``rename`` itself replaces: a file created under one of those names in
          the microseconds in between would be replaced.  The cross-copies go through
          ``copy()``, which refuses to replace an existing file, so they never overwrite anything.

        Returns (left_tagged, right_tagged).
        """

        l_tag, r_tag = tagged_name(left, tags[0]), tagged_name(right, tags[1])
        for t in (l_tag, r_tag, right.parent / l_tag.name, left.parent / r_tag.name):
            if t.exists() or t.is_symlink():
                raise OSError(f'refusing to overwrite existing {t.name}')
        left.rename(l_tag)
        try:
            right.rename(r_tag)
        except OSError: # rollback left rename on error
            l_tag.rename(left)
            raise
        log_info(f'renamed {left} → {l_tag.name} and {right} → {r_tag.name}')
        try:
            self.copy(l_tag, right.parent / l_tag.name, verify_hash=verify_hash, follow_symlinks=follow_symlinks)
            self.copy(r_tag, left.parent  / r_tag.name, verify_hash=verify_hash, follow_symlinks=follow_symlinks)
        except OSError:
            log_error(f'keep_both: copies failed, tree left with {l_tag.name}/{r_tag.name}')
            raise                          # renames kept on purpose: see the docstring
        _fsync_dir(left.parent)            # the two renames (copies already synced theirs)
        _fsync_dir(right.parent)
        return l_tag, r_tag
