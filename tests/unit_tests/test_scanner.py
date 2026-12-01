# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.scanner — walking, classification, comparison, cache generation.

The scanner's central promise is that the three reasons an entry is not walked
stay distinguishable: user *intent* is silent, *policy* leaves a SKIPPED row, and
*failure* leaves an ERROR row.  Collapsing any two of those is what turns an
unmounted share into thousands of unexplained LEFT_ONLY rows.
"""
from __future__ import annotations

import csv
import os
import stat as stat_mod
from pathlib import Path

import pytest

from dirrift.model import (FileKind, FileStatus, ScannedFile, Side, SymlinkMode,
                           UNKNOWN_SIZE, UNKNOWN_ST_DEV, cache_columns)
from dirrift.patterns import PathRules
from dirrift.scanner import (DirScanner, _classify_entries, _detect_overlap, _follows_link,
                             _pair_status, _scan_one, compare_directories, generate_cache,
                             scan_directory)


# ── helpers ───────────────────────────────────────────────────────────────────

def write(path: Path, content: bytes | str = b'x') -> Path:
    """Create *path* with content, making parents as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        path.write_text(content, encoding='utf-8')
    else:
        path.write_bytes(content)
    return path


def sf_of(path: Path, **overrides) -> ScannedFile:
    """A REGULAR ScannedFile describing a real file, with optional overrides."""
    st = path.stat()
    base = ScannedFile(path, st.st_size, st.st_mtime, st.st_mtime_ns,
                       FileKind.REGULAR, dev=st.st_dev)
    return base._replace(**overrides) if overrides else base


def fake_sf(name: str = '/x', *, kind: FileKind = FileKind.REGULAR, size: int = 10,
            link_target: str | None = None, error: str | None = None) -> ScannedFile:
    """A synthetic ScannedFile — for pure classification tests, no disk involved."""
    return ScannedFile(Path(name), size, 1000.0, 1_000_000_000_000, kind,
                       link_target=link_target, error=error)


def force_dev(monkeypatch, predicate, dev: int) -> None:
    """Make every path satisfying *predicate* report ``st_dev == dev``.

    ``--same-fs`` cannot be exercised honestly without a second filesystem, and
    a test that needs ``mount`` is a test that never runs in CI.

    Both ``stat`` and ``lstat`` are patched:
      - ``_scan_one`` reads ``lstat`` for files
      - ``_dir_decision`` reads ``stat`` for directories.
    """
    real_stat, real_lstat = Path.stat, Path.lstat

    def _spoof(st: os.stat_result) -> os.stat_result:
        fields = list(st)
        fields[2] = dev                       # st_dev
        return os.stat_result(fields)

    def _stat(self, *args, **kwargs):
        st = real_stat(self, *args, **kwargs)
        return _spoof(st) if predicate(self) else st

    def _lstat(self, *args, **kwargs):
        st = real_lstat(self, *args, **kwargs)
        return _spoof(st) if predicate(self) else st

    monkeypatch.setattr(Path, 'stat', _stat)
    monkeypatch.setattr(Path, 'lstat', _lstat)

needs_symlinks = pytest.mark.skipif(
    not hasattr(os, 'symlink'), reason='platform has no symlink support')
needs_fifo = pytest.mark.skipif(
    not hasattr(os, 'mkfifo'), reason='platform has no mkfifo')
not_as_root = pytest.mark.skipif(
    hasattr(os, 'geteuid') and os.geteuid() == 0, reason='root ignores permission bits')


# ══════════════════════════════════════════════════════════════════════════════
#  _scan_one — one entry, one FileKind
# ══════════════════════════════════════════════════════════════════════════════

class TestScanOneRegular:
    def test_kind_is_regular(self, tmp_path):
        assert _scan_one(write(tmp_path / 'f.txt', b'hello')).kind is FileKind.REGULAR

    def test_size_and_mtime_recorded(self, tmp_path):
        f = write(tmp_path / 'f.txt', b'hello')
        sf = _scan_one(f)
        assert sf.size == 5
        assert sf.mtime_ns == f.stat().st_mtime_ns

    def test_no_error(self, tmp_path):
        assert _scan_one(write(tmp_path / 'f.txt')).error is None

    def test_device_recorded(self, tmp_path):
        """--same-fs is answered from this; a second stat would be a second race."""
        f = write(tmp_path / 'f.txt')
        assert _scan_one(f).dev == f.stat().st_dev

    def test_empty_file(self, tmp_path):
        sf = _scan_one(write(tmp_path / 'empty.txt', b''))
        assert sf.kind is FileKind.REGULAR and sf.size == 0


class TestScanOneMissing:
    def test_kind_is_error(self, tmp_path):
        assert _scan_one(tmp_path / 'nope.txt').kind is FileKind.ERROR

    def test_error_message_present(self, tmp_path):
        assert _scan_one(tmp_path / 'nope.txt').error

    def test_size_is_the_unknown_sentinel(self, tmp_path):
        assert _scan_one(tmp_path / 'nope.txt').size == UNKNOWN_SIZE

    def test_device_is_unknown(self, tmp_path):
        assert _scan_one(tmp_path / 'nope.txt').dev == UNKNOWN_ST_DEV


@needs_symlinks
class TestScanOneSymlinkNever:
    """Default mode: the link *is* the content, so we never dereference."""

    def test_kind_is_symlink(self, tmp_path):
        target = write(tmp_path / 'target.txt', b'payload')
        link = tmp_path / 'link'
        link.symlink_to(target)
        assert _scan_one(link, mode=SymlinkMode.NEVER).kind is FileKind.SYMLINK

    def test_link_target_captured(self, tmp_path):
        target = write(tmp_path / 'target.txt', b'payload')
        link = tmp_path / 'link'
        link.symlink_to(target)
        assert _scan_one(link, mode=SymlinkMode.NEVER).link_target == str(target)

    def test_size_is_unknown_not_the_targets_size(self, tmp_path):
        """No content was measured — the size column must not imply otherwise."""
        target = write(tmp_path / 'target.txt', b'payload')
        link = tmp_path / 'link'
        link.symlink_to(target)
        assert _scan_one(link, mode=SymlinkMode.NEVER).size == UNKNOWN_SIZE

    def test_broken_link_is_still_a_symlink(self, tmp_path):
        """Nothing is dereferenced, so a dangling target is not an error."""
        link = tmp_path / 'broken'
        link.symlink_to(tmp_path / 'does_not_exist')
        sf = _scan_one(link, mode=SymlinkMode.NEVER)
        assert sf.kind is FileKind.SYMLINK and sf.error is None

    def test_relative_target_kept_verbatim(self, tmp_path):
        write(tmp_path / 'target.txt', b'x')
        link = tmp_path / 'link'
        link.symlink_to('target.txt')
        assert _scan_one(link, mode=SymlinkMode.NEVER).link_target == 'target.txt'


@needs_symlinks
class TestScanOneSymlinkAlways:
    def test_becomes_regular(self, tmp_path):
        target = write(tmp_path / 'target.txt', b'payload')
        link = tmp_path / 'link'
        link.symlink_to(target)
        assert _scan_one(link, mode=SymlinkMode.ALWAYS).kind is FileKind.REGULAR

    def test_reports_the_targets_size(self, tmp_path):
        target = write(tmp_path / 'target.txt', b'payload')
        link = tmp_path / 'link'
        link.symlink_to(target)
        assert _scan_one(link, mode=SymlinkMode.ALWAYS).size == len(b'payload')

    def test_broken_link_becomes_an_error(self, tmp_path):
        link = tmp_path / 'broken'
        link.symlink_to(tmp_path / 'does_not_exist')
        sf = _scan_one(link, mode=SymlinkMode.ALWAYS)
        assert sf.kind is FileKind.ERROR and 'broken link' in sf.error

    @needs_fifo
    def test_link_to_non_regular_is_special(self, tmp_path):
        fifo = tmp_path / 'pipe'
        os.mkfifo(fifo)
        link = tmp_path / 'link'
        link.symlink_to(fifo)
        sf = _scan_one(link, mode=SymlinkMode.ALWAYS)
        assert sf.kind is FileKind.SPECIAL and 'non-regular' in sf.error


@needs_symlinks
class TestScanOneSymlinkSafe:
    def test_follows_a_link_staying_inside_the_root(self, tmp_path):
        target = write(tmp_path / 'sub' / 'target.txt', b'payload')
        link = tmp_path / 'link'
        link.symlink_to(target)
        assert _scan_one(link, mode=SymlinkMode.SAFE, root=tmp_path).kind is FileKind.REGULAR

    def test_does_not_follow_a_link_escaping_the_root(self, tmp_path):
        """The point of 'safe': content outside the compared tree stays out of it."""
        root, outside = tmp_path / 'root', tmp_path / 'outside'
        root.mkdir()
        target = write(outside / 'target.txt', b'payload')
        link = root / 'escape'
        link.symlink_to(target)
        assert _scan_one(link, mode=SymlinkMode.SAFE, root=root).kind is FileKind.SYMLINK

    def test_without_a_root_behaves_as_never(self, tmp_path):
        target = write(tmp_path / 'target.txt', b'payload')
        link = tmp_path / 'link'
        link.symlink_to(target)
        assert _scan_one(link, mode=SymlinkMode.SAFE, root=None).kind is FileKind.SYMLINK


@needs_fifo
class TestScanOneSpecial:
    def test_fifo_is_special(self, tmp_path):
        fifo = tmp_path / 'pipe'
        os.mkfifo(fifo)
        assert _scan_one(fifo).kind is FileKind.SPECIAL

    def test_error_names_the_type(self, tmp_path):
        fifo = tmp_path / 'pipe'
        os.mkfifo(fifo)
        assert 'unsupported type' in _scan_one(fifo).error

    def test_size_is_unknown(self, tmp_path):
        fifo = tmp_path / 'pipe'
        os.mkfifo(fifo)
        assert _scan_one(fifo).size == UNKNOWN_SIZE


class TestFollowsLink:
    @needs_symlinks
    @pytest.mark.parametrize('mode, expected', [
        (SymlinkMode.NEVER,  False),
        (SymlinkMode.ALWAYS, True),
        (SymlinkMode.SAFE,   True),
    ])
    def test_inside_root(self, tmp_path, mode, expected):
        target = write(tmp_path / 'sub' / 't.txt')
        link = tmp_path / 'link'
        link.symlink_to(target)
        assert _follows_link(link, mode, tmp_path) is expected

    @needs_symlinks
    @pytest.mark.parametrize('mode, expected', [
        (SymlinkMode.NEVER,  False),
        (SymlinkMode.ALWAYS, True),
        (SymlinkMode.SAFE,   False),
    ])
    def test_outside_root(self, tmp_path, mode, expected):
        root, outside = tmp_path / 'root', tmp_path / 'out'
        root.mkdir()
        target = write(outside / 't.txt')
        link = root / 'escape'
        link.symlink_to(target)
        assert _follows_link(link, mode, root) is expected


# ══════════════════════════════════════════════════════════════════════════════
#  DirScanner — the walk
# ══════════════════════════════════════════════════════════════════════════════

class TestDirScannerBasics:
    def test_empty_directory(self, tmp_path):
        assert DirScanner(tmp_path).run() == {}

    def test_finds_a_file(self, tmp_path):
        write(tmp_path / 'a.txt')
        assert 'a.txt' in DirScanner(tmp_path).run()

    def test_finds_nested_files(self, tmp_path):
        write(tmp_path / 'sub' / 'deep' / 'b.txt')
        assert 'sub/deep/b.txt' in DirScanner(tmp_path).run()

    def test_keys_use_forward_slashes(self, tmp_path):
        """Keys are compared across both sides; the host separator must not leak in."""
        write(tmp_path / 'sub' / 'b.txt')
        assert all('\\' not in k for k in DirScanner(tmp_path).run())

    def test_directories_are_not_entries(self, tmp_path):
        write(tmp_path / 'sub' / 'b.txt')
        assert 'sub' not in DirScanner(tmp_path).run()

    def test_dotfiles_are_included_by_default(self, tmp_path):
        """Only DEFAULT_EXCLUDES removes dot-entries — a bare scan keeps .gitignore."""
        write(tmp_path / '.gitignore')
        assert '.gitignore' in DirScanner(tmp_path).run()

    def test_dot_directories_are_traversed(self, tmp_path):
        write(tmp_path / '.config' / 'settings.ini')
        assert '.config/settings.ini' in DirScanner(tmp_path).run()

    def test_entry_carries_real_stat_data(self, tmp_path):
        f = write(tmp_path / 'a.txt', b'hello')
        sf = DirScanner(tmp_path).run()['a.txt']
        assert (sf.path, sf.size, sf.kind) == (f, 5, FileKind.REGULAR)

    def test_counters_start_at_zero(self, tmp_path):
        write(tmp_path / 'a.txt')
        sc = DirScanner(tmp_path)
        sc.run()
        assert (sc.n_excluded, sc.n_skipped, sc.n_errors) == (0, 0, 0)

    def test_root_is_resolved(self, tmp_path):
        write(tmp_path / 'a.txt')
        sc = DirScanner(tmp_path / 'sub' / '..')
        assert sc.root == tmp_path.resolve()


class TestDirScannerExcludes:
    def test_excluded_file_is_absent(self, tmp_path):
        write(tmp_path / 'keep.txt')
        write(tmp_path / 'drop.log')
        out = DirScanner(tmp_path, rules=PathRules(('*.log',))).run()
        assert 'keep.txt' in out and 'drop.log' not in out

    def test_excluded_file_is_counted(self, tmp_path):
        write(tmp_path / 'drop.log')
        sc = DirScanner(tmp_path, rules=PathRules(('*.log',)))
        sc.run()
        assert sc.n_excluded == 1

    def test_excluded_directory_is_not_descended(self, tmp_path):
        write(tmp_path / 'build' / 'a.o')
        write(tmp_path / 'build' / 'deep' / 'b.o')
        write(tmp_path / 'src' / 'main.c')
        out = DirScanner(tmp_path, rules=PathRules(('build/',))).run()
        assert list(out) == ['src/main.c']

    def test_exclusion_leaves_no_row(self, tmp_path):
        """Intent is silent — unlike policy, which must stay visible."""
        write(tmp_path / 'drop.log')
        sc = DirScanner(tmp_path, rules=PathRules(('*.log',)))
        assert sc.run() == {}
        assert sc.n_skipped == 0

    def test_negation_reincludes(self, tmp_path):
        write(tmp_path / 'drop.log')
        write(tmp_path / 'keep.log')
        out = DirScanner(tmp_path, rules=PathRules(('*.log', '!keep.log'))).run()
        assert list(out) == ['keep.log']

    def test_anchored_rule_only_bites_at_the_root(self, tmp_path):
        write(tmp_path / 'build' / 'a.o')
        write(tmp_path / 'src' / 'build' / 'b.o')
        out = DirScanner(tmp_path, rules=PathRules(('/build/',))).run()
        assert list(out) == ['src/build/b.o']

    def test_no_rules_excludes_nothing(self, tmp_path):
        write(tmp_path / 'a.txt')
        sc = DirScanner(tmp_path, rules=None)
        assert len(sc.run()) == 1 and sc.n_excluded == 0


class TestDirScannerOverlapExclude:
    def test_nested_root_is_skipped(self, tmp_path):
        """Comparing /data with /data/backup must not compare backup against itself."""
        write(tmp_path / 'a.txt')
        nested = tmp_path / 'backup'
        write(nested / 'b.txt')
        out = DirScanner(tmp_path, exclude=nested).run()
        assert list(out) == ['a.txt']

    def test_exclusion_is_silent(self, tmp_path):
        nested = tmp_path / 'backup'
        write(nested / 'b.txt')
        sc = DirScanner(tmp_path, exclude=nested)
        sc.run()
        assert sc.n_skipped == 0 and sc.n_errors == 0

    def test_only_the_named_directory_is_excluded(self, tmp_path):
        write(tmp_path / 'backup' / 'b.txt')
        write(tmp_path / 'backup2' / 'c.txt')
        out = DirScanner(tmp_path, exclude=tmp_path / 'backup').run()
        assert list(out) == ['backup2/c.txt']


@needs_symlinks
class TestDirScannerSymlinks:
    def test_never_records_the_link_itself(self, tmp_path):
        target = write(tmp_path / 'target.txt', b'payload')
        (tmp_path / 'link').symlink_to(target)
        out = DirScanner(tmp_path, symlinks=SymlinkMode.NEVER).run()
        assert out['link'].kind is FileKind.SYMLINK

    def test_always_records_the_target_content(self, tmp_path):
        target = write(tmp_path / 'target.txt', b'payload')
        (tmp_path / 'link').symlink_to(target)
        out = DirScanner(tmp_path, symlinks=SymlinkMode.ALWAYS).run()
        assert out['link'].kind is FileKind.REGULAR and out['link'].size == 7

    def test_never_does_not_descend_a_linked_directory(self, tmp_path):
        write(tmp_path / 'real' / 'inner.txt')
        (tmp_path / 'link').symlink_to(tmp_path / 'real', target_is_directory=True)
        out = DirScanner(tmp_path, symlinks=SymlinkMode.NEVER).run()
        assert 'link/inner.txt' not in out
        assert out['link'].kind is FileKind.SYMLINK

    def test_always_descends_a_linked_directory(self, tmp_path):
        write(tmp_path / 'real' / 'inner.txt')
        (tmp_path / 'link').symlink_to(tmp_path / 'real', target_is_directory=True)
        out = DirScanner(tmp_path, symlinks=SymlinkMode.ALWAYS).run()
        assert 'link/inner.txt' in out

    def test_self_referential_loop_is_skipped_not_fatal(self, tmp_path):
        sub = tmp_path / 'sub'
        write(sub / 'a.txt')
        (sub / 'loop').symlink_to(sub, target_is_directory=True)
        sc = DirScanner(tmp_path, symlinks=SymlinkMode.ALWAYS)
        out = sc.run()
        assert sc.n_skipped >= 1
        assert any(v.kind is FileKind.SKIPPED and 'loop' in (v.error or '') for v in out.values())

    def test_loop_row_is_recorded_not_dropped(self, tmp_path):
        """A dropped loop looks identical to a missing directory on the other side."""
        sub = tmp_path / 'sub'
        write(sub / 'a.txt')
        (sub / 'loop').symlink_to(sub, target_is_directory=True)
        out = DirScanner(tmp_path, symlinks=SymlinkMode.ALWAYS).run()
        assert 'sub/loop' in out


class TestDirScannerSameFs:
    def test_file_on_another_device_is_skipped(self, tmp_path, monkeypatch):
        write(tmp_path / 'local.txt')
        foreign = write(tmp_path / 'foreign.txt')
        force_dev(monkeypatch, lambda p: p.name == 'foreign.txt', 99999)
        out = DirScanner(tmp_path, same_fs=True).run()
        assert out['foreign.txt'].kind is FileKind.SKIPPED

    def test_skipped_row_explains_itself(self, tmp_path, monkeypatch):
        write(tmp_path / 'foreign.txt')
        force_dev(monkeypatch, lambda p: p.name == 'foreign.txt', 99999)
        out = DirScanner(tmp_path, same_fs=True).run()
        assert '--same-fs' in out['foreign.txt'].error

    def test_skip_is_counted(self, tmp_path, monkeypatch):
        write(tmp_path / 'foreign.txt')
        force_dev(monkeypatch, lambda p: p.name == 'foreign.txt', 99999)
        sc = DirScanner(tmp_path, same_fs=True)
        sc.run()
        assert sc.n_skipped == 1

    def test_mount_point_directory_is_not_descended(self, tmp_path, monkeypatch):
        write(tmp_path / 'mnt' / 'remote.txt')
        write(tmp_path / 'local.txt')
        force_dev(monkeypatch, lambda p: p.name == 'mnt', 99999)
        out = DirScanner(tmp_path, same_fs=True).run()
        assert 'mnt/remote.txt' not in out
        assert out['mnt'].kind is FileKind.SKIPPED

    def test_disabled_by_default(self, tmp_path, monkeypatch):
        write(tmp_path / 'foreign.txt')
        force_dev(monkeypatch, lambda p: p.name == 'foreign.txt', 99999)
        out = DirScanner(tmp_path, same_fs=False).run()
        assert out['foreign.txt'].kind is FileKind.REGULAR


class TestDirScannerErrors:
    def test_error_row_recorded_for_a_vanishing_file(self, tmp_path, monkeypatch):
        """A file removed between listdir and lstat is a normal race, not a crash."""
        write(tmp_path / 'a.txt')
        real = _scan_one

        def _boom(p, **kw):
            if p.name == 'a.txt':
                return ScannedFile.unresolved(p, FileKind.ERROR, 'No such file or directory')
            return real(p, **kw)

        monkeypatch.setattr('dirrift.scanner._scan_one', _boom)
        sc = DirScanner(tmp_path)
        out = sc.run()
        assert out['a.txt'].kind is FileKind.ERROR and sc.n_errors == 1

    def test_on_error_callback_receives_the_entry(self, tmp_path, monkeypatch):
        write(tmp_path / 'a.txt')
        monkeypatch.setattr('dirrift.scanner._scan_one',
                            lambda p, **kw: ScannedFile.unresolved(p, FileKind.ERROR, 'boom'))
        seen: list[ScannedFile] = []
        DirScanner(tmp_path, on_error=seen.append).run()
        assert len(seen) == 1 and seen[0].error == 'boom'

    def test_callback_entries_are_also_in_the_result(self, tmp_path, monkeypatch):
        """on_error is live feedback, not a separate channel — never accumulate it."""
        write(tmp_path / 'a.txt')
        monkeypatch.setattr('dirrift.scanner._scan_one',
                            lambda p, **kw: ScannedFile.unresolved(p, FileKind.ERROR, 'boom'))
        seen: list[ScannedFile] = []
        out = DirScanner(tmp_path, on_error=seen.append).run()
        assert len(out) == len(seen) == 1

    @not_as_root
    def test_unreadable_directory_is_recorded(self, tmp_path):
        locked = tmp_path / 'locked'
        write(locked / 'hidden.txt')
        write(tmp_path / 'visible.txt')
        locked.chmod(0o000)
        try:
            sc = DirScanner(tmp_path)
            out = sc.run()
            assert 'visible.txt' in out
            assert sc.n_errors >= 1
        finally:
            locked.chmod(0o755)

    def test_missing_root_raises(self, tmp_path):
        """The caller must learn immediately that a share is gone."""
        with pytest.raises(OSError):
            DirScanner(tmp_path / 'nope').run()


class TestDirScannerRerun:
    def test_counters_reset_between_runs(self, tmp_path):
        write(tmp_path / 'drop.log')
        sc = DirScanner(tmp_path, rules=PathRules(('*.log',)))
        sc.run()
        sc.run()
        assert sc.n_excluded == 1

    def test_results_reflect_the_current_tree(self, tmp_path):
        write(tmp_path / 'a.txt')
        sc = DirScanner(tmp_path)
        assert list(sc.run()) == ['a.txt']
        write(tmp_path / 'b.txt')
        assert sorted(sc.run()) == ['a.txt', 'b.txt']

    def test_previous_results_are_not_carried_over(self, tmp_path):
        f = write(tmp_path / 'a.txt')
        sc = DirScanner(tmp_path)
        sc.run()
        f.unlink()
        assert sc.run() == {}

    def test_root_device_is_restatted(self, tmp_path, monkeypatch):
        """A rescan exists because the filesystem changed — a stale st_dev is a bug."""
        write(tmp_path / 'a.txt')
        sc = DirScanner(tmp_path, same_fs=True)
        sc.run()
        remounted_dev = sc.root_dev + 1
        force_dev(monkeypatch, lambda p: p == tmp_path, remounted_dev)    # the root is now another mount
        sc.run()
        assert sc.root_dev == remounted_dev


class TestScanDirectoryHelper:
    def test_returns_the_same_mapping(self, tmp_path):
        write(tmp_path / 'a.txt')
        assert scan_directory(tmp_path) == DirScanner(tmp_path).run()

    def test_forwards_rules(self, tmp_path):
        write(tmp_path / 'a.log')
        assert scan_directory(tmp_path, rules=PathRules(('*.log',))) == {}

    def test_forwards_exclude(self, tmp_path):
        write(tmp_path / 'keep.txt')
        write(tmp_path / 'skip' / 'x.txt')
        assert list(scan_directory(tmp_path, exclude=tmp_path / 'skip')) == ['keep.txt']

    @needs_symlinks
    def test_forwards_symlink_mode(self, tmp_path):
        target = write(tmp_path / 't.txt', b'payload')
        (tmp_path / 'link').symlink_to(target)
        out = scan_directory(tmp_path, symlinks=SymlinkMode.ALWAYS)
        assert out['link'].kind is FileKind.REGULAR


# ══════════════════════════════════════════════════════════════════════════════
#  _detect_overlap
# ══════════════════════════════════════════════════════════════════════════════

class TestDetectOverlap:
    def test_disjoint_trees(self, tmp_path):
        left, right = tmp_path / 'l', tmp_path / 'r'
        left.mkdir(); right.mkdir()
        assert _detect_overlap(left, right) == (None, None)

    def test_right_inside_left(self, tmp_path):
        left = tmp_path / 'l'
        right = left / 'backup'
        right.mkdir(parents=True)
        assert _detect_overlap(left, right) == (right.resolve(), None)

    def test_left_inside_right(self, tmp_path):
        right = tmp_path / 'r'
        left = right / 'nested'
        left.mkdir(parents=True)
        assert _detect_overlap(left, right) == (None, left.resolve())

    def test_deeply_nested(self, tmp_path):
        left = tmp_path / 'l'
        right = left / 'a' / 'b' / 'c'
        right.mkdir(parents=True)
        assert _detect_overlap(left, right)[0] == right.resolve()

    def test_same_path_is_reported_as_overlap(self, tmp_path):
        excl_left, excl_right = _detect_overlap(tmp_path, tmp_path)
        assert excl_left is not None or excl_right is not None

    def test_sibling_with_a_shared_prefix_is_not_nested(self, tmp_path):
        """'/data2' is not inside '/data' — a string prefix test would get this wrong."""
        left, right = tmp_path / 'data', tmp_path / 'data2'
        left.mkdir(); right.mkdir()
        assert _detect_overlap(left, right) == (None, None)

    def test_resolved_through_a_relative_path(self, tmp_path):
        left = tmp_path / 'l'
        right = left / 'backup'
        right.mkdir(parents=True)
        assert _detect_overlap(left, left / 'x' / '..' / 'backup')[0] == right.resolve()


# ══════════════════════════════════════════════════════════════════════════════
#  _pair_status — resolving a pair without hashing where possible
# ══════════════════════════════════════════════════════════════════════════════

class TestPairStatusUncomparable:
    @pytest.mark.parametrize('bad_kind', [FileKind.ERROR, FileKind.SPECIAL, FileKind.SKIPPED])
    @pytest.mark.parametrize('side', ['left', 'right'])
    def test_either_side_uncomparable_is_an_error(self, bad_kind, side):
        good = fake_sf(kind=FileKind.REGULAR)
        bad = fake_sf(kind=bad_kind, error='reason')
        lf, rf = (bad, good) if side == 'left' else (good, bad)
        status, note = _pair_status(lf, rf)
        assert status is FileStatus.ERROR

    def test_error_message_is_propagated(self):
        bad = fake_sf(kind=FileKind.ERROR, error='Permission denied')
        assert _pair_status(bad, fake_sf())[1] == 'Permission denied'

    def test_falls_back_to_a_generic_note(self):
        bad = fake_sf(kind=FileKind.SPECIAL, error=None)
        assert _pair_status(bad, fake_sf())[1] == 'not comparable'


class TestPairStatusKindMismatch:
    def test_symlink_versus_regular_is_different(self):
        """A 4-byte link and a 4-byte file are not the same object."""
        lf = fake_sf(kind=FileKind.SYMLINK, size=UNKNOWN_SIZE, link_target='abcd')
        rf = fake_sf(kind=FileKind.REGULAR, size=4)
        status, note = _pair_status(lf, rf)
        assert status is FileStatus.DIFFERENT and 'symlink' in note and 'regular' in note

    def test_note_names_both_kinds(self):
        lf = fake_sf(kind=FileKind.REGULAR)
        rf = fake_sf(kind=FileKind.SYMLINK, link_target='t')
        assert _pair_status(lf, rf)[1] == 'regular vs symlink'


class TestPairStatusSymlinks:
    def test_same_target_is_identical(self):
        lf = fake_sf('/l/link', kind=FileKind.SYMLINK, link_target='../data/x')
        rf = fake_sf('/r/link', kind=FileKind.SYMLINK, link_target='../data/x')
        assert _pair_status(lf, rf) == (FileStatus.IDENTICAL, None)

    def test_different_target_is_different(self):
        lf = fake_sf('/l/link', kind=FileKind.SYMLINK, link_target='../a')
        rf = fake_sf('/r/link', kind=FileKind.SYMLINK, link_target='../b')
        assert _pair_status(lf, rf) == (FileStatus.DIFFERENT, 'link target differs')

    def test_links_are_never_queued_for_hashing(self):
        """Resolution is by target string — there is no content to read."""
        lf = fake_sf('/l', kind=FileKind.SYMLINK, link_target='t')
        rf = fake_sf('/r', kind=FileKind.SYMLINK, link_target='t')
        assert _pair_status(lf, rf) is not None


class TestPairStatusRegular:
    def test_different_sizes_short_circuit(self):
        assert _pair_status(fake_sf(size=10), fake_sf(size=20)) == (FileStatus.DIFFERENT, None)

    def test_same_size_requires_hashing(self):
        assert _pair_status(fake_sf(size=10), fake_sf(size=10)) is None

    def test_two_empty_files_still_require_hashing(self):
        """Cheap, and keeps one code path rather than a special case that can drift."""
        assert _pair_status(fake_sf(size=0), fake_sf(size=0)) is None


# ══════════════════════════════════════════════════════════════════════════════
#  _classify_entries
# ══════════════════════════════════════════════════════════════════════════════

class TestClassifyEntries:
    def test_left_only(self):
        entries, to_hash = _classify_entries({'a': fake_sf('/l/a')}, {})
        assert entries['a'].status is FileStatus.LEFT_ONLY and to_hash == []

    def test_right_only(self):
        entries, to_hash = _classify_entries({}, {'b': fake_sf('/r/b')})
        assert entries['b'].status is FileStatus.RIGHT_ONLY and to_hash == []

    def test_one_sided_error_is_an_error_not_a_left_only(self):
        """An unreadable file is not a missing file — do not offer to copy it."""
        bad = fake_sf('/l/a', kind=FileKind.ERROR, error='Permission denied')
        entries, _ = _classify_entries({'a': bad}, {})
        assert entries['a'].status is FileStatus.ERROR
        assert entries['a'].error == 'Permission denied'

    def test_one_sided_special_stays_left_only(self):
        """A FIFO present on one side only is genuinely one-sided; actions refuse it later."""
        fifo = fake_sf('/l/p', kind=FileKind.SPECIAL, error='unsupported type: p')
        entries, _ = _classify_entries({'p': fifo}, {})
        assert entries['p'].status is FileStatus.LEFT_ONLY

    def test_different_sizes_are_not_queued(self):
        entries, to_hash = _classify_entries({'f': fake_sf(size=10)}, {'f': fake_sf(size=20)})
        assert entries['f'].status is FileStatus.DIFFERENT and to_hash == []

    def test_same_size_pair_is_queued_for_both_sides(self):
        entries, to_hash = _classify_entries({'f': fake_sf('/l/f')}, {'f': fake_sf('/r/f')})
        assert {side for side, _, _ in to_hash} == {Side.LEFT, Side.RIGHT}
        assert len(to_hash) == 2

    def test_unhashed_pair_is_tentatively_an_error(self):
        """Never IDENTICAL: an entry that never receives a digest must not read as a match."""
        entries, _ = _classify_entries({'f': fake_sf('/l/f')}, {'f': fake_sf('/r/f')})
        assert entries['f'].status is FileStatus.ERROR
        assert entries['f'].error == 'hash not computed'

    def test_kinds_are_carried_onto_the_entry(self):
        lf = fake_sf('/l/f', kind=FileKind.SYMLINK, link_target='t')
        rf = fake_sf('/r/f', kind=FileKind.SYMLINK, link_target='t')
        entries, _ = _classify_entries({'f': lf}, {'f': rf})
        assert entries['f'].left_kind is FileKind.SYMLINK

    def test_every_path_from_both_sides_appears(self):
        left = {'a': fake_sf(), 'shared': fake_sf(size=1)}
        right = {'b': fake_sf(), 'shared': fake_sf(size=2)}
        entries, _ = _classify_entries(left, right)
        assert set(entries) == {'a', 'b', 'shared'}

    def test_both_empty(self):
        assert _classify_entries({}, {}) == ({}, [])


# ══════════════════════════════════════════════════════════════════════════════
#  compare_directories
# ══════════════════════════════════════════════════════════════════════════════

def _both(tmp_path, left_files: dict, right_files: dict) -> tuple[dict, dict]:
    left, right = tmp_path / 'l', tmp_path / 'r'
    left.mkdir(exist_ok=True); right.mkdir(exist_ok=True)
    for name, content in left_files.items():
        write(left / name, content)
    for name, content in right_files.items():
        write(right / name, content)
    return scan_directory(left), scan_directory(right)


class TestCompareDirectories:
    def test_identical_content(self, tmp_path):
        l, r = _both(tmp_path, {'f.txt': b'same'}, {'f.txt': b'same'})
        entries = compare_directories(l, r, 'md5', 2)
        assert [e.status for e in entries] == [FileStatus.IDENTICAL]

    def test_same_size_different_content(self, tmp_path):
        """Only hashing can tell these apart — the whole reason dirrift exists."""
        l, r = _both(tmp_path, {'f.txt': b'aaaa'}, {'f.txt': b'bbbb'})
        assert compare_directories(l, r, 'md5', 2)[0].status is FileStatus.DIFFERENT

    def test_different_sizes(self, tmp_path):
        l, r = _both(tmp_path, {'f.txt': b'aa'}, {'f.txt': b'bbbb'})
        assert compare_directories(l, r, 'md5', 2)[0].status is FileStatus.DIFFERENT

    def test_left_only(self, tmp_path):
        l, r = _both(tmp_path, {'f.txt': b'x'}, {})
        assert compare_directories(l, r, 'md5', 2)[0].status is FileStatus.LEFT_ONLY

    def test_right_only(self, tmp_path):
        l, r = _both(tmp_path, {}, {'f.txt': b'x'})
        assert compare_directories(l, r, 'md5', 2)[0].status is FileStatus.RIGHT_ONLY

    def test_two_empty_trees(self, tmp_path):
        l, r = _both(tmp_path, {}, {})
        assert compare_directories(l, r, 'md5', 2) == []

    def test_empty_files_are_identical(self, tmp_path):
        l, r = _both(tmp_path, {'e.txt': b''}, {'e.txt': b''})
        assert compare_directories(l, r, 'md5', 2)[0].status is FileStatus.IDENTICAL

    def test_nested_paths(self, tmp_path):
        l, r = _both(tmp_path, {'a/b/c.txt': b'x'}, {'a/b/c.txt': b'x'})
        entries = compare_directories(l, r, 'md5', 2)
        assert entries[0].rel_path == 'a/b/c.txt'

    @pytest.mark.parametrize('algo', ['md5', 'sha1', 'sha256'])
    def test_algorithm_does_not_change_the_verdict(self, tmp_path, algo):
        l, r = _both(tmp_path, {'f.txt': b'aaaa'}, {'f.txt': b'bbbb'})
        assert compare_directories(l, r, algo, 2)[0].status is FileStatus.DIFFERENT

    @pytest.mark.parametrize('workers', [1, 2, 8])
    def test_worker_count_does_not_change_the_result(self, tmp_path, workers):
        files = {f'f{i}.txt': f'content {i}'.encode() for i in range(20)}
        l, r = _both(tmp_path, files, files)
        entries = compare_directories(l, r, 'md5', workers)
        assert all(e.status is FileStatus.IDENTICAL for e in entries)

    def test_sorted_by_status_then_path(self, tmp_path):
        l, r = _both(tmp_path,
                     {'same.txt': b'x', 'left.txt': b'x', 'diff.txt': b'aa'},
                     {'same.txt': b'x', 'right.txt': b'x', 'diff.txt': b'bb'})
        entries = compare_directories(l, r, 'md5', 2)
        from dirrift.model import STATUS_ORDER
        orders = [STATUS_ORDER[e.status] for e in entries]
        assert orders == sorted(orders)

    def test_paths_sorted_within_a_status(self, tmp_path):
        l, r = _both(tmp_path, {'z.txt': b'x', 'a.txt': b'x'}, {})
        entries = compare_directories(l, r, 'md5', 2)
        assert [e.rel_path for e in entries] == ['a.txt', 'z.txt']

    def test_progress_callback_reaches_the_total(self, tmp_path):
        files = {f'f{i}.txt': f'{i}'.encode() for i in range(5)}
        l, r = _both(tmp_path, files, files)
        seen: list[tuple[int, int]] = []
        compare_directories(l, r, 'md5', 2, progress_cb=lambda d, t, c='': seen.append((d, t)))
        assert seen and seen[-1][0] == seen[-1][1] == 10      # both sides of five pairs

    def test_cancellation_yields_errors_not_matches(self, tmp_path):
        """A cancelled pair has two equal sentinels — it must not read as IDENTICAL."""
        import threading
        l, r = _both(tmp_path, {'f.txt': b'same'}, {'f.txt': b'same'})
        token = threading.Event()
        token.set()
        entries = compare_directories(l, r, 'md5', 2, cancel=token)
        assert entries[0].status is FileStatus.ERROR
        assert entries[0].error == 'cancelled'

    @needs_symlinks
    def test_links_with_the_same_target_are_identical(self, tmp_path):
        left, right = tmp_path / 'l', tmp_path / 'r'
        left.mkdir(); right.mkdir()
        (left / 'link').symlink_to('shared/target.txt')
        (right / 'link').symlink_to('shared/target.txt')
        entries = compare_directories(scan_directory(left), scan_directory(right), 'md5', 2)
        assert entries[0].status is FileStatus.IDENTICAL

    @needs_symlinks
    def test_links_with_different_targets_are_different(self, tmp_path):
        left, right = tmp_path / 'l', tmp_path / 'r'
        left.mkdir(); right.mkdir()
        (left / 'link').symlink_to('a.txt')
        (right / 'link').symlink_to('b.txt')
        entries = compare_directories(scan_directory(left), scan_directory(right), 'md5', 2)
        assert entries[0].status is FileStatus.DIFFERENT

    @needs_fifo
    def test_special_files_are_errors(self, tmp_path):
        left, right = tmp_path / 'l', tmp_path / 'r'
        left.mkdir(); right.mkdir()
        os.mkfifo(left / 'pipe')
        os.mkfifo(right / 'pipe')
        entries = compare_directories(scan_directory(left), scan_directory(right), 'md5', 2)
        assert entries[0].status is FileStatus.ERROR

    def test_cache_hit_avoids_rehashing(self, tmp_path):
        from dirrift.hashing import HashCache
        from tests.unit_tests.conftest import write_csv

        l, r = _both(tmp_path, {'f.txt': b'same'}, {'f.txt': b'same'})
        rows = [(str(sf.path), 'f' * 32, sf.size, sf.mtime_ns)
                for sf in list(l.values()) + list(r.values())]
        cache_path = write_csv(tmp_path / 'c.csv',
                               ('file', 'md5', 'size_bytes', 'mtime_ns'), rows)
        cache = HashCache(cache_path)
        entries = compare_directories(l, r, 'md5', 2, cache=cache)
        assert entries[0].status is FileStatus.IDENTICAL
        assert cache.hits == 2 and cache.misses == 0


# ══════════════════════════════════════════════════════════════════════════════
#  generate_cache
# ══════════════════════════════════════════════════════════════════════════════

def _read_cache(path: Path, sep: str = ';') -> tuple[list[str], list[list[str]]]:
    with open(path, newline='', encoding='utf-8') as fh:
        rows = list(csv.reader(fh, delimiter=sep))
    return rows[0], rows[1:]


class TestGenerateCache:
    def test_writes_the_file(self, tmp_path, capsys):
        src = tmp_path / 'src'
        write(src / 'a.txt', b'one')
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'md5', 2, 1 << 20, ';', False)
        assert out.exists()

    def test_header_names_the_algorithm(self, tmp_path, capsys):
        """A self-describing cache spares the next run any probing."""
        src = tmp_path / 'src'
        write(src / 'a.txt', b'one')
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'sha256', 2, 1 << 20, ';', False)
        assert _read_cache(out)[0] == list(cache_columns('sha256'))

    def test_one_row_per_regular_file(self, tmp_path, capsys):
        src = tmp_path / 'src'
        write(src / 'a.txt'); write(src / 'b.txt'); write(src / 'sub' / 'c.txt')
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'md5', 2, 1 << 20, ';', False)
        assert len(_read_cache(out)[1]) == 3

    def test_digests_are_correct(self, tmp_path, capsys):
        from dirrift.hashing import hash_file
        src = tmp_path / 'src'
        f = write(src / 'a.txt', b'payload')
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'md5', 2, 1 << 20, ';', False)
        assert _read_cache(out)[1][0][1] == hash_file(f, 'md5')

    def test_mtime_is_integer_nanoseconds(self, tmp_path, capsys):
        """No rounding convention for a reader to guess."""
        src = tmp_path / 'src'
        f = write(src / 'a.txt')
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'md5', 2, 1 << 20, ';', False)
        assert _read_cache(out)[1][0][3] == str(f.stat().st_mtime_ns)

    def test_both_directories_are_hashed(self, tmp_path, capsys):
        a, b = tmp_path / 'a', tmp_path / 'b'
        write(a / 'x.txt'); write(b / 'y.txt')
        out = tmp_path / 'cache.csv'
        generate_cache([a, b], out, 'md5', 2, 1 << 20, ';', False)
        assert len(_read_cache(out)[1]) == 2

    def test_nothing_to_hash_writes_no_file(self, tmp_path, capsys):
        src = tmp_path / 'empty'
        src.mkdir()
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'md5', 2, 1 << 20, ';', False)
        assert not out.exists()
        assert 'Nothing to hash' in capsys.readouterr().err

    def test_excludes_are_honoured(self, tmp_path, capsys):
        src = tmp_path / 'src'
        write(src / 'keep.txt'); write(src / 'drop.log')
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'md5', 2, 1 << 20, ';', False, rules=PathRules(('*.log',)))
        assert len(_read_cache(out)[1]) == 1

    def test_rules_are_not_shared_between_walks(self, tmp_path, capsys):
        """PathRules mutates `hits`; one instance across two walks would double-count."""
        a, b = tmp_path / 'a', tmp_path / 'b'
        write(a / 'x.log'); write(b / 'y.log'); write(a / 'keep.txt')
        rules = PathRules(('*.log',))
        out = tmp_path / 'cache.csv'
        generate_cache([a, b], out, 'md5', 2, 1 << 20, ';', False, rules=rules)
        assert rules.hits == 0                    # the caller's instance is untouched

    @needs_fifo
    def test_special_files_are_omitted(self, tmp_path, capsys):
        src = tmp_path / 'src'
        write(src / 'a.txt')
        os.mkfifo(src / 'pipe')
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'md5', 2, 1 << 20, ';', False)
        assert [r[0] for r in _read_cache(out)[1]] == [str(src / 'a.txt')]

    @needs_symlinks
    def test_unfollowed_links_are_omitted(self, tmp_path, capsys):
        """Only REGULAR entries are cached — a link has no content digest."""
        src = tmp_path / 'src'
        target = write(src / 'target.txt')
        (src / 'link').symlink_to(target)
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'md5', 2, 1 << 20, ';', False, symlinks=SymlinkMode.NEVER)
        assert len(_read_cache(out)[1]) == 1

    def test_custom_separator(self, tmp_path, capsys):
        src = tmp_path / 'src'
        write(src / 'a.txt')
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'md5', 2, 1 << 20, ',', False)
        assert _read_cache(out, ',')[0] == list(cache_columns('md5'))

    def test_hostile_path_survives_a_round_trip(self, tmp_path, capsys):
        """A separator inside a filename must be quoted, not silently split."""
        src = tmp_path / 'src'
        f = write(src / 'we;ird.txt')
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'md5', 2, 1 << 20, ';', False)
        assert _read_cache(out)[1][0][0] == str(f)

    def test_result_is_loadable(self, tmp_path, capsys):
        from dirrift.hashing import HashCache
        src = tmp_path / 'src'
        f = write(src / 'a.txt', b'payload')
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'md5', 2, 1 << 20, ';', False)
        st = f.stat()
        assert HashCache(out).get(f, st.st_size, st.st_mtime_ns) is not None

    def test_unreadable_file_is_omitted_and_reported(self, tmp_path, capsys, monkeypatch):
        from dirrift.hashing import ERR_PREFIX
        src = tmp_path / 'src'
        write(src / 'good.txt'); write(src / 'bad.txt')
        real = __import__('dirrift.hashing', fromlist=['hash_file']).hash_file

        def _flaky(path, algo, chunk=1 << 20):
            return f'{ERR_PREFIX}Permission denied' if path.name == 'bad.txt' else real(path, algo, chunk)

        monkeypatch.setattr('dirrift.scanner.hash_file', _flaky)
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'md5', 2, 1 << 20, ';', False)
        assert len(_read_cache(out)[1]) == 1
        assert 'unreadable' in capsys.readouterr().err