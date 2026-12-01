# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.file_ops — the only module allowed to touch disk."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from dirrift.file_ops import FileOps
from dirrift.exceptions import AliasError
from dirrift.model import MutationRequirement, FileEntry, FileKind, FileStatus, Side, UNKNOWN_SIZE


@pytest.fixture
def ops() -> FileOps:
    return FileOps(dry_run=False)


@pytest.fixture
def dry_ops() -> FileOps:
    return FileOps(dry_run=True)


def _file(path: Path, content: bytes = b'x') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


# ── dry_run flag ──────────────────────────────────────────────────────────────

class TestDryRunProperty:
    @pytest.mark.parametrize('dry_run', [True, False])
    def test_reflects_constructor(self, dry_run):
        assert FileOps(dry_run=dry_run).dry_run is dry_run


# ── preflight ─────────────────────────────────────────────────────────────────

class TestPreflight:
    def test_unconstrained_existing_file_ok(self, tmp_path, ops):
        f = _file(tmp_path / 'f.txt')
        assert ops.preflight(MutationRequirement(f)) is None

    def test_missing_required_file_reports_gone(self, tmp_path, ops):
        err = ops.preflight(MutationRequirement(tmp_path / 'nope.txt'))
        assert err and 'gone' in err

    def test_size_match_ok(self, tmp_path, ops):
        f = _file(tmp_path / 'f.txt', b'hello')
        assert ops.preflight(MutationRequirement(f, size=5)) is None

    def test_size_mismatch_reported(self, tmp_path, ops):
        f = _file(tmp_path / 'f.txt', b'hello')
        err = ops.preflight(MutationRequirement(f, size=999))
        assert err and 'size changed' in err

    def test_unknown_size_sentinel_is_not_checked(self, tmp_path, ops):
        """A symlink row carries size == -1; that must not read as a mismatch."""
        f = _file(tmp_path / 'f.txt', b'hello')
        assert ops.preflight(MutationRequirement(f, size=UNKNOWN_SIZE)) is None

    def test_mtime_match_ok(self, tmp_path, ops):
        f = _file(tmp_path / 'f.txt')
        assert ops.preflight(MutationRequirement(f, mtime=f.stat().st_mtime)) is None

    def test_mtime_within_tolerance_ok(self, tmp_path, ops):
        f = _file(tmp_path / 'f.txt')
        assert ops.preflight(MutationRequirement(f, mtime=f.stat().st_mtime + 0.005)) is None

    def test_mtime_mismatch_reported(self, tmp_path, ops):
        f = _file(tmp_path / 'f.txt')
        err = ops.preflight(MutationRequirement(f, mtime=0.0))
        assert err and 'mtime changed' in err

    def test_directory_refused(self, tmp_path, ops):
        d = tmp_path / 'adir'
        d.mkdir()
        err = ops.preflight(MutationRequirement(d))
        assert err and 'is a directory' in err

    def test_unreadable_parent_reported(self, tmp_path, ops, monkeypatch):
        f = tmp_path / 'f.txt'
        monkeypatch.setattr(Path, 'lstat', lambda self: (_ for _ in ()).throw(PermissionError('denied')))
        err = ops.preflight(MutationRequirement(f))
        assert err and 'unreadable' in err

    # ── absent() — the data-loss guard ────────────────────────────────────
    def test_absent_target_missing_is_ok(self, tmp_path, ops):
        assert ops.preflight(MutationRequirement.absent(tmp_path / 'nope.txt')) is None

    def test_absent_target_present_is_refused(self, tmp_path, ops):
        f = _file(tmp_path / 'f.txt')
        err = ops.preflight(MutationRequirement.absent(f))
        assert err and 'destination appeared' in err

    def test_absent_target_dir_is_refused(self, tmp_path, ops):
        d = tmp_path / 'adir'
        d.mkdir()
        assert ops.preflight(MutationRequirement.absent(d)) is not None

    def test_preflight_works_in_dry_run(self, tmp_path, dry_ops):
        """Read-only, so it must not be gated by @_mutates."""
        f = _file(tmp_path / 'f.txt')
        assert dry_ops.preflight(MutationRequirement(f)) is None


class TestPreflightAll:
    def test_empty_tuple_is_ok(self, ops):
        assert ops.preflight_all(()) is None

    def test_all_good_returns_none(self, tmp_path, ops):
        a, b = _file(tmp_path / 'a.txt'), _file(tmp_path / 'b.txt')
        assert ops.preflight_all((MutationRequirement(a), MutationRequirement(b))) is None

    def test_first_failure_wins(self, tmp_path, ops):
        good = _file(tmp_path / 'good.txt')
        err = ops.preflight_all((MutationRequirement(tmp_path / 'gone1.txt'), MutationRequirement(good)))
        assert err and 'gone1.txt' in err

    def test_later_failure_detected(self, tmp_path, ops):
        good = _file(tmp_path / 'good.txt')
        err = ops.preflight_all((MutationRequirement(good), MutationRequirement(tmp_path / 'gone2.txt')))
        assert err and 'gone2.txt' in err


class TestUnchangedSinceScan:
    def _entry(self, tmp_path) -> FileEntry:
        return FileEntry(rel_path='f.txt', status=FileStatus.DIFFERENT,
                         left_path=tmp_path / 'l' / 'f.txt',  left_size=10,  left_mtime=1000.0,
                         right_path=tmp_path / 'r' / 'f.txt', right_size=20, right_mtime=2000.0)

    @pytest.mark.parametrize('side, size, mtime', [(Side.LEFT, 10, 1000.0), (Side.RIGHT, 20, 2000.0)])
    def test_captures_recorded_state(self, tmp_path, side, size, mtime):
        req = MutationRequirement.unchanged_since_scan(self._entry(tmp_path), side)
        assert (req.size, req.mtime, req.must_exist) == (size, mtime, True)

    def test_missing_side_raises(self, tmp_path):
        e = FileEntry(rel_path='f.txt', status=FileStatus.RIGHT_ONLY,
                      right_path=tmp_path / 'r' / 'f.txt', right_size=1, right_mtime=1.0)
        with pytest.raises(ValueError, match='LEFT'):
            MutationRequirement.unchanged_since_scan(e, Side.LEFT)


class TestFollowedSymlinks:
    """``--symlinks safe/always``: the scan recorded the size and mtime of the file a link points to."""

    def _link_entry(self, tmp_path, kind: FileKind = FileKind.REGULAR) -> tuple[FileEntry, Path]:
        target = _file(tmp_path / 'target.txt', b'x' * 1000)
        link = tmp_path / 'link.txt'
        link.symlink_to(target)
        st = target.stat()
        entry = FileEntry(rel_path='link.txt', status=FileStatus.IDENTICAL,
                          left_path=link, left_size=st.st_size, left_mtime=st.st_mtime, left_kind=kind)
        return entry, target

    def test_an_unchanged_target_passes(self, tmp_path, ops):
        entry, _ = self._link_entry(tmp_path)
        assert ops.preflight(MutationRequirement.unchanged_since_scan(entry, Side.LEFT, follow_symlinks=True)) is None

    def test_a_changed_target_is_refused(self, tmp_path, ops):
        entry, target = self._link_entry(tmp_path)
        target.write_bytes(b'y' * 2000)
        err = ops.preflight(MutationRequirement.unchanged_since_scan(entry, Side.LEFT, follow_symlinks=True))
        assert err is not None and 'size changed' in err

    def test_a_dangling_link_is_gone(self, tmp_path, ops):
        entry, target = self._link_entry(tmp_path)
        target.unlink()
        err = ops.preflight(MutationRequirement.unchanged_since_scan(entry, Side.LEFT, follow_symlinks=True))
        assert err is not None and 'gone' in err

    def test_a_link_the_scan_did_not_follow_is_checked_as_a_link(self, tmp_path):
        """--symlinks safe leaves links that point outside the root as links (kind SYMLINK)."""
        entry, _ = self._link_entry(tmp_path, kind=FileKind.SYMLINK)
        req = MutationRequirement.unchanged_since_scan(entry, Side.LEFT, follow_symlinks=True)
        assert req.follow_symlinks is False

    def test_without_follow_the_link_itself_is_compared(self, tmp_path, ops):
        """--symlinks never: a regular file replaced by a link is a change."""
        entry, _ = self._link_entry(tmp_path)
        assert ops.preflight(MutationRequirement.unchanged_since_scan(entry, Side.LEFT)) is not None


# ── delete ────────────────────────────────────────────────────────────────────

class TestDelete:
    def test_removes_file(self, tmp_path, ops):
        f = _file(tmp_path / 'f.txt')
        ops.delete(f)
        assert not f.exists()

    def test_removes_symlink_not_target(self, tmp_path, ops):
        target = _file(tmp_path / 'target.txt')
        link = tmp_path / 'link.txt'
        link.symlink_to(target)
        ops.delete(link)
        assert not link.is_symlink()
        assert target.exists()

    def test_missing_file_raises(self, tmp_path, ops):
        with pytest.raises(OSError):
            ops.delete(tmp_path / 'nope.txt')

    def test_refuses_when_the_other_copy_is_a_symlink_to_this_file(self, tmp_path, ops):
        """--symlinks always: right/f -> left/f compares IDENTICAL, but it is the only copy."""
        f = _file(tmp_path / 'l' / 'f', b'only copy')
        twin = tmp_path / 'r' / 'f'
        twin.parent.mkdir()
        twin.symlink_to(f)
        with pytest.raises(AliasError, match='symlink'):
            ops.delete(f, twin=twin)
        assert f.read_bytes() == b'only copy'

    def test_refuses_when_the_other_copy_reaches_this_file_through_two_links(self, tmp_path, ops):
        f = _file(tmp_path / 'l' / 'f', b'only copy')
        hop = tmp_path / 'elsewhere'
        hop.symlink_to(f)
        twin = tmp_path / 'r' / 'f'
        twin.parent.mkdir()
        twin.symlink_to(hop)
        with pytest.raises(AliasError):
            ops.delete(f, twin=twin)
        assert f.read_bytes() == b'only copy'

    def test_deleting_a_link_to_the_other_copy_removes_only_the_link(self, tmp_path, ops):
        twin = _file(tmp_path / 'r' / 'f', b'data')
        link = tmp_path / 'l' / 'f'
        link.parent.mkdir()
        link.symlink_to(twin)
        ops.delete(link, twin=twin)
        assert not os.path.lexists(link)
        assert twin.read_bytes() == b'data'

    def test_a_hard_link_as_the_other_copy_is_allowed(self, tmp_path, ops):
        f = _file(tmp_path / 'l' / 'f', b'data')
        twin = tmp_path / 'r' / 'f'
        twin.parent.mkdir()
        os.link(f, twin)
        ops.delete(f, twin=twin)
        assert twin.read_bytes() == b'data'

    def test_dry_run_raises_and_keeps_file(self, tmp_path, dry_ops):
        f = _file(tmp_path / 'f.txt')
        with pytest.raises(RuntimeError, match='dry-run'):
            dry_ops.delete(f)
        assert f.exists()


# ── prune_empty_dirs ──────────────────────────────────────────────────────────

class TestPruneEmptyDirs:
    def test_removes_single_empty_dir(self, tmp_path, ops):
        d = tmp_path / 'a'
        d.mkdir()
        assert ops.prune_empty_dirs(d, stop_at=tmp_path) == [d]
        assert not d.exists()

    def test_walks_up_the_chain(self, tmp_path, ops):
        deep = tmp_path / 'a' / 'b' / 'c'
        deep.mkdir(parents=True)
        removed = ops.prune_empty_dirs(deep, stop_at=tmp_path)
        assert removed == [deep, deep.parent, deep.parent.parent]
        assert not (tmp_path / 'a').exists()

    def test_stops_at_non_empty_parent(self, tmp_path, ops):
        deep = tmp_path / 'a' / 'b'
        deep.mkdir(parents=True)
        _file(tmp_path / 'a' / 'keep.txt')
        assert ops.prune_empty_dirs(deep, stop_at=tmp_path) == [deep]
        assert (tmp_path / 'a').exists()

    def test_never_removes_the_root(self, tmp_path, ops):
        d = tmp_path / 'a'
        d.mkdir()
        ops.prune_empty_dirs(d, stop_at=tmp_path)
        assert tmp_path.exists()

    def test_start_equal_to_root_removes_nothing(self, tmp_path, ops):
        assert ops.prune_empty_dirs(tmp_path, stop_at=tmp_path) == []
        assert tmp_path.exists()

    def test_start_outside_root_removes_nothing(self, tmp_path, ops):
        root = tmp_path / 'root'
        outside = tmp_path / 'outside'
        root.mkdir(); outside.mkdir()
        assert ops.prune_empty_dirs(outside, stop_at=root) == []
        assert outside.exists()

    def test_missing_start_is_harmless(self, tmp_path, ops):
        assert ops.prune_empty_dirs(tmp_path / 'nope', stop_at=tmp_path) == []

    def test_non_empty_start_removes_nothing(self, tmp_path, ops):
        d = tmp_path / 'a'
        _file(d / 'keep.txt')
        assert ops.prune_empty_dirs(d, stop_at=tmp_path) == []
        assert d.exists()

    def test_dry_run_raises(self, tmp_path, dry_ops):
        d = tmp_path / 'a'
        d.mkdir()
        with pytest.raises(RuntimeError, match='dry-run'):
            dry_ops.prune_empty_dirs(d, stop_at=tmp_path)
        assert d.exists()


# ── copy ──────────────────────────────────────────────────────────────────────

class TestCopy:
    def test_content_copied(self, tmp_path, ops):
        src, dst = _file(tmp_path / 'src.txt', b'hello world'), tmp_path / 'dst.txt'
        ops.copy(src, dst)
        assert dst.read_bytes() == b'hello world'

    def test_creates_parent_dirs(self, tmp_path, ops):
        src, dst = _file(tmp_path / 'src.txt'), tmp_path / 'a' / 'b' / 'c' / 'dst.txt'
        ops.copy(src, dst)
        assert dst.exists()

    def test_overwrites_an_existing_destination_only_when_told_what_it_replaces(self, tmp_path, ops):
        src = _file(tmp_path / 'src.txt', b'new')
        dst = _file(tmp_path / 'dst.txt', b'old')
        st = dst.stat()
        ops.copy(src, dst, replacing=MutationRequirement(dst, st.st_size, st.st_mtime))
        assert dst.read_bytes() == b'new'

    def test_refuses_an_existing_destination_by_default(self, tmp_path, ops):
        src = _file(tmp_path / 'src.txt', b'new')
        dst = _file(tmp_path / 'dst.txt', b'old')
        with pytest.raises(OSError, match='not overwritten'):
            ops.copy(src, dst)
        assert dst.read_bytes() == b'old'
        assert not (tmp_path / 'dst.txt.dirrift_tmp').exists()

    def test_a_destination_appearing_during_the_copy_is_not_replaced(self, tmp_path, ops, monkeypatch):
        """The preflight ran before a copy that can take minutes; someone wrote dst meanwhile."""
        import shutil
        src, dst = _file(tmp_path / 'src.txt', b'ours'), tmp_path / 'dst.txt'
        real_copy2 = shutil.copy2

        def _copy2_while_someone_writes_dst(a, b, *args, **kwargs):
            dst.write_bytes(b'theirs')
            return real_copy2(a, b, *args, **kwargs)

        monkeypatch.setattr('dirrift.file_ops.shutil.copy2', _copy2_while_someone_writes_dst)
        with pytest.raises(OSError, match='appeared during the copy'):
            ops.copy(src, dst)
        assert dst.read_bytes() == b'theirs'

    def test_an_overwrite_target_modified_during_the_copy_is_not_replaced(self, tmp_path, ops, monkeypatch):
        import shutil
        src = _file(tmp_path / 'src.txt', b'keep this version')
        dst = _file(tmp_path / 'dst.txt', b'old')
        st = dst.stat()
        real_copy2 = shutil.copy2

        def _copy2_while_dst_is_edited(a, b, *args, **kwargs):
            dst.write_bytes(b'edited meanwhile, longer')
            return real_copy2(a, b, *args, **kwargs)

        monkeypatch.setattr('dirrift.file_ops.shutil.copy2', _copy2_while_dst_is_edited)
        with pytest.raises(OSError, match='not overwritten'):
            ops.copy(src, dst, replacing=MutationRequirement(dst, st.st_size, st.st_mtime))
        assert dst.read_bytes() == b'edited meanwhile, longer'

    def test_filesystems_without_hard_links_still_get_the_copy(self, tmp_path, ops, monkeypatch):
        def _no_hard_links(*_args, **_kwargs):
            raise PermissionError(1, 'Operation not permitted')

        monkeypatch.setattr('dirrift.file_ops.os.link', _no_hard_links)
        src, dst = _file(tmp_path / 'src.txt', b'payload'), tmp_path / 'dst.txt'
        ops.copy(src, dst)
        assert dst.read_bytes() == b'payload'
        assert not (tmp_path / 'dst.txt.dirrift_tmp').exists()

    def test_no_tmp_file_left_behind(self, tmp_path, ops):
        src, dst = _file(tmp_path / 'src.txt'), tmp_path / 'dst.txt'
        ops.copy(src, dst)
        assert not (tmp_path / 'dst.txt.dirrift_tmp').exists()

    def test_dotfile_destination(self, tmp_path, ops):
        """with_name, not with_suffix — a leading-dot name has no suffix to extend."""
        src, dst = _file(tmp_path / 'src', b'cfg'), tmp_path / '.hidden'
        ops.copy(src, dst)
        assert dst.read_bytes() == b'cfg'
        assert not (tmp_path / '.hidden.dirrift_tmp').exists()

    def test_multi_suffix_destination(self, tmp_path, ops):
        src, dst = _file(tmp_path / 'src', b'z'), tmp_path / 'a.tar.gz'
        ops.copy(src, dst)
        assert dst.read_bytes() == b'z'

    def test_preserves_mtime(self, tmp_path, ops):
        """copy2 semantics — the FileEntry keeps describing the file afterwards."""
        src, dst = _file(tmp_path / 'src.txt'), tmp_path / 'dst.txt'
        ops.copy(src, dst)
        assert abs(src.stat().st_mtime - dst.stat().st_mtime) < 0.01

    @pytest.mark.parametrize('algo', ['md5', 'sha256'])
    def test_verify_hash_passes(self, tmp_path, ops, algo):
        src, dst = _file(tmp_path / 'src.txt', b'verify me' * 1000), tmp_path / 'dst.txt'
        ops.copy(src, dst, verify_hash=algo)
        assert dst.read_bytes() == src.read_bytes()

    def test_verify_hash_mismatch_aborts_and_cleans_up(self, tmp_path, ops, monkeypatch):
        src, dst = _file(tmp_path / 'src.txt', b'data'), tmp_path / 'dst.txt'
        digests = iter(('aaaa', 'bbbb'))
        monkeypatch.setattr('dirrift.file_ops.hash_file', lambda *a, **k: next(digests))
        with pytest.raises(OSError, match='hash mismatch'):
            ops.copy(src, dst, verify_hash='md5')
        assert not dst.exists()
        assert not (tmp_path / 'dst.txt.dirrift_tmp').exists()

    def test_dry_run_raises_and_creates_nothing(self, tmp_path, dry_ops):
        src, dst = _file(tmp_path / 'src.txt'), tmp_path / 'dst.txt'
        with pytest.raises(RuntimeError, match='dry-run'):
            dry_ops.copy(src, dst)
        assert not dst.exists()

    # ── symlink handling ──────────────────────────────────────────────────
    def test_no_follow_reproduces_the_link(self, tmp_path, ops):
        """Under --symlinks never the compared content IS the target string."""
        target = _file(tmp_path / 'target.txt', b'payload')
        src = tmp_path / 'src_link'
        src.symlink_to(target)
        dst = tmp_path / 'dst_link'
        ops.copy(src, dst, follow_symlinks=False)
        assert dst.is_symlink()
        assert os.readlink(dst) == str(target)

    def test_follow_materialises_the_target(self, tmp_path, ops):
        target = _file(tmp_path / 'target.txt', b'payload')
        src = tmp_path / 'src_link'
        src.symlink_to(target)
        dst = tmp_path / 'dst.txt'
        ops.copy(src, dst, follow_symlinks=True)
        assert not dst.is_symlink()
        assert dst.read_bytes() == b'payload'

    def test_no_follow_on_a_regular_file_is_a_plain_copy(self, tmp_path, ops):
        src, dst = _file(tmp_path / 'src.txt', b'plain'), tmp_path / 'dst.txt'
        ops.copy(src, dst, follow_symlinks=False)
        assert not dst.is_symlink()
        assert dst.read_bytes() == b'plain'

    def test_no_follow_preserves_a_broken_link(self, tmp_path, ops):
        src = tmp_path / 'broken'
        src.symlink_to(tmp_path / 'does_not_exist')
        dst = tmp_path / 'copy_of_broken'
        ops.copy(src, dst, follow_symlinks=False)
        assert dst.is_symlink()


# ── keep_both ─────────────────────────────────────────────────────────────────

class TestKeepBoth:
    @staticmethod
    def _pair(tmp_path, name='report.txt') -> tuple[Path, Path, Path, Path]:
        ld, rd = tmp_path / 'left', tmp_path / 'right'
        ld.mkdir(); rd.mkdir()
        left, right = _file(ld / name, b'left version'), _file(rd / name, b'right version')
        return left, right, ld, rd

    def test_originals_renamed(self, tmp_path, ops):
        left, right, ld, rd = self._pair(tmp_path)
        ops.keep_both(left, right)
        assert not left.exists() and not right.exists()
        assert (ld / 'report.LEFT.txt').exists()
        assert (rd / 'report.RIGHT.txt').exists()

    def test_cross_copies_present(self, tmp_path, ops):
        left, right, ld, rd = self._pair(tmp_path)
        ops.keep_both(left, right)
        assert (ld / 'report.RIGHT.txt').exists()
        assert (rd / 'report.LEFT.txt').exists()

    def test_both_sides_end_identical(self, tmp_path, ops):
        """The whole point: afterwards the two directories agree."""
        left, right, ld, rd = self._pair(tmp_path)
        ops.keep_both(left, right)
        assert {p.name for p in ld.iterdir()} == {p.name for p in rd.iterdir()}

    def test_content_preserved_on_both_sides(self, tmp_path, ops):
        left, right, ld, rd = self._pair(tmp_path)
        ops.keep_both(left, right)
        assert (ld / 'report.LEFT.txt').read_bytes()  == b'left version'
        assert (rd / 'report.LEFT.txt').read_bytes()  == b'left version'
        assert (ld / 'report.RIGHT.txt').read_bytes() == b'right version'
        assert (rd / 'report.RIGHT.txt').read_bytes() == b'right version'

    def test_returns_tagged_paths(self, tmp_path, ops):
        left, right, ld, rd = self._pair(tmp_path)
        assert ops.keep_both(left, right) == (ld / 'report.LEFT.txt', rd / 'report.RIGHT.txt')

    @pytest.mark.parametrize('name, ext', [
        ('data.json', '.json'), ('notes.md', '.md'), ('archive.tar.gz', '.gz'),
    ])
    def test_suffix_inserted_before_extension(self, tmp_path, ops, name, ext):
        """The extension must survive so file associations still work."""
        left, right, *_ = self._pair(tmp_path, name=name)
        l_tag, r_tag = ops.keep_both(left, right)
        assert l_tag.suffix == ext and 'LEFT'  in l_tag.name
        assert r_tag.suffix == ext and 'RIGHT' in r_tag.name

    def test_extensionless_file(self, tmp_path, ops):
        left, right, *_ = self._pair(tmp_path, name='Makefile')
        l_tag, r_tag = ops.keep_both(left, right)
        assert (l_tag.name, r_tag.name) == ('Makefile.LEFT', 'Makefile.RIGHT')

    def test_custom_tags(self, tmp_path, ops):
        left, right, ld, rd = self._pair(tmp_path)
        l_tag, r_tag = ops.keep_both(left, right, tags=('laptop', 'nas'))
        assert l_tag.name == 'report.laptop.txt'
        assert r_tag.name == 'report.nas.txt'
        assert (rd / 'report.laptop.txt').exists()

    @pytest.mark.parametrize('collision', [
        'left/report.LEFT.txt', 'right/report.RIGHT.txt',
        'right/report.LEFT.txt', 'left/report.RIGHT.txt',
    ])
    def test_refuses_when_any_target_exists(self, tmp_path, ops, collision):
        left, right, *_ = self._pair(tmp_path)
        _file(tmp_path / collision, b'in the way')
        with pytest.raises(OSError, match='refusing to overwrite'):
            ops.keep_both(left, right)
        assert left.exists() and right.exists()      # nothing moved

    def test_rolls_back_left_rename_if_right_rename_fails(self, tmp_path, ops, monkeypatch):
        left, right, *_ = self._pair(tmp_path)
        real_rename = Path.rename
        calls = {'n': 0}

        def _flaky(self, target):
            calls['n'] += 1
            if calls['n'] == 2:                       # the right-hand rename
                raise OSError('simulated failure')
            return real_rename(self, target)

        monkeypatch.setattr(Path, 'rename', _flaky)
        with pytest.raises(OSError):
            ops.keep_both(left, right)
        assert left.exists(), 'left rename must be undone'
        assert right.exists()

    def test_dry_run_raises_and_changes_nothing(self, tmp_path, dry_ops):
        left, right, ld, rd = self._pair(tmp_path)
        before = ({p.name for p in ld.iterdir()}, {p.name for p in rd.iterdir()})
        with pytest.raises(RuntimeError, match='dry-run'):
            dry_ops.keep_both(left, right)
        assert ({p.name for p in ld.iterdir()}, {p.name for p in rd.iterdir()}) == before


# ── journal_conflict ──────────────────────────────────────────────────────────

class TestJournalConflict:
    def test_appends_one_json_line(self, tmp_path, ops):
        j = tmp_path / 'conflicts.jsonl'
        ops.journal_conflict({'path': 'a.txt', 'action': 'keep_both'}, j)
        ops.journal_conflict({'path': 'b.txt', 'action': 'keep_both'}, j)
        lines = j.read_text(encoding='utf-8').splitlines()
        assert len(lines) == 2
        assert json.loads(lines[0])['path'] == 'a.txt'

    def test_creates_parent_directory(self, tmp_path, ops):
        j = tmp_path / 'logs' / 'nested' / 'conflicts.jsonl'
        ops.journal_conflict({'x': 1}, j)
        assert j.exists()

    def test_non_ascii_is_not_escaped(self, tmp_path, ops):
        j = tmp_path / 'conflicts.jsonl'
        ops.journal_conflict({'path': 'café/naïve.txt'}, j)
        assert 'café' in j.read_text(encoding='utf-8')

    def test_dry_run_raises(self, tmp_path, dry_ops):
        j = tmp_path / 'conflicts.jsonl'
        with pytest.raises(RuntimeError, match='dry-run'):
            dry_ops.journal_conflict({'x': 1}, j)
        assert not j.exists()


# ── the gate itself ───────────────────────────────────────────────────────────

class TestMutatesDecorator:
    """Every mutating method is gated, and the message names the method."""

    @pytest.mark.parametrize('method, args, kwargs', [
        ('delete',            lambda tp: (tp / 'f.txt',),                {}),
        ('copy',              lambda tp: (tp / 'f.txt', tp / 'g2.txt'),  {}),
        ('keep_both',         lambda tp: (tp / 'f.txt', tp / 'g.txt'),   {}),
        ('prune_empty_dirs',  lambda tp: (tp / 'd',),                    {'stop_at': None}),
        ('journal_conflict',  lambda tp: ({}, tp / 'j.jsonl'),           {}),
    ])
    def test_method_is_gated(self, tmp_path, dry_ops, method, args, kwargs):
        _file(tmp_path / 'f.txt'); _file(tmp_path / 'g.txt')
        (tmp_path / 'd').mkdir()
        if 'stop_at' in kwargs:
            kwargs['stop_at'] = tmp_path
        with pytest.raises(RuntimeError, match=method):
            getattr(dry_ops, method)(*args(tmp_path), **kwargs)

    def test_preflight_is_not_gated(self, tmp_path, dry_ops):
        assert dry_ops.preflight(MutationRequirement(_file(tmp_path / 'f.txt'))) is None


class TestCopyWithoutLinkat:
    """Platforms whose os.link cannot leave a symlink unfollowed (macOS without linkat)."""

    @pytest.fixture
    def no_linkat(self, monkeypatch):
        """os.link as on such a platform: it follows symlinks, and refuses follow_symlinks=False."""
        real_link = os.link

        def _link_without_linkat(src, dst, *, follow_symlinks=True):
            if not follow_symlinks:
                raise NotImplementedError('link: follow_symlinks unavailable on this platform')
            return real_link(os.path.realpath(src), dst)

        monkeypatch.setattr('dirrift.file_ops.os.link', _link_without_linkat)
        monkeypatch.setattr('dirrift.file_ops.os.supports_follow_symlinks', frozenset())

    def test_a_regular_file_is_still_copied(self, tmp_path, ops, no_linkat):
        src, dst = _file(tmp_path / 'src.txt', b'payload'), tmp_path / 'dst.txt'
        ops.copy(src, dst)
        assert dst.read_bytes() == b'payload'

    def test_a_symlink_is_reproduced_not_its_target_hard_linked(self, tmp_path, ops, no_linkat):
        target = _file(tmp_path / 'target.txt', b'payload')
        src = tmp_path / 'src_link'
        src.symlink_to(target)
        dst = tmp_path / 'dst_link'
        ops.copy(src, dst, follow_symlinks=False)
        assert dst.is_symlink() and os.readlink(dst) == str(target)
        assert target.stat().st_nlink == 1                # the target gained no hard link


class TestChangesAreLogged:
    """At the default log level, the log is a record of what dirrift changed on disk."""

    @pytest.fixture
    def records(self, isolated_log, caplog):
        isolated_log.propagate = True
        caplog.set_level('INFO', logger='dirrift')
        return caplog

    def test_delete(self, tmp_path, ops, records):
        f = _file(tmp_path / 'f.txt')
        ops.delete(f)
        assert f'deleted {f}' in records.text

    def test_copy(self, tmp_path, ops, records):
        src = _file(tmp_path / 'src.txt')
        ops.copy(src, tmp_path / 'dst.txt')
        assert f'copied {src}' in records.text

    def test_keep_both_renames(self, tmp_path, ops, records):
        left, right = _file(tmp_path / 'l' / 'f.txt', b'l'), _file(tmp_path / 'r' / 'f.txt', b'r')
        ops.keep_both(left, right)
        assert 'renamed' in records.text and 'f.LEFT.txt' in records.text

    def test_pruned_directories(self, tmp_path, ops, records):
        empty = tmp_path / 'root' / 'a'
        empty.mkdir(parents=True)
        ops.prune_empty_dirs(empty, tmp_path / 'root')
        assert 'removed empty directory' in records.text
