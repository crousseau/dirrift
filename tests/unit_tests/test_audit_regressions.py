"""Regression tests for issues found in the October 2026 audit.

Every test asserts the *desired* behaviour.  Tests for bugs that are still
open are marked ``xfail(strict=True)``: they report "xfailed" today, and turn
into a hard failure the day the bug is fixed — remove the marker then.
"""
from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

import pytest

from dirrift import hashing
from dirrift.exceptions import DirriftError
from dirrift.file_ops import AliasError, FileOps
from dirrift.hashing import CacheFormatError, HashCache, append_cache_csv
from dirrift.model import MutationRequirement, FileEntry, FileKind, FileStatus, Side, SymlinkMode
from dirrift.scanner import scan_directory
from dirrift.styling import Sty, sty
from dirrift.summary import (delete_breakdown, overwrite_warning, selection_notes,
                             similarity_bar, subset_relation)
from dirrift.utils import same_object

MD5_OF_HELLO = '5d41402abc4b2a76b9719d911017c592'


def _bug(reason: str):
    return pytest.mark.xfail(strict=True, reason=f'AUDIT: {reason}')


def _entry(rel: str, status: FileStatus) -> FileEntry:
    return FileEntry(rel_path=rel, status=status,
                     left_path=Path('/l') / rel, right_path=Path('/r') / rel)


# ══════════════════════════════════════════════════════════════════════════════
#  1. The same tree on both sides                                        (FIXED)
# ══════════════════════════════════════════════════════════════════════════════

class TestSameTreeRefused:
    def test_same_directory_twice_is_an_error(self, tmp_path):
        from dirrift.cli import main
        root = tmp_path / 'data'
        root.mkdir()
        (root / 'precious.txt').write_text('only copy')
        assert main(['--report', str(root), str(root)]) == 2

    def test_same_directory_through_a_symlink_is_an_error(self, tmp_path):
        from dirrift.cli import main
        root = tmp_path / 'data'
        root.mkdir()
        (tmp_path / 'alias').symlink_to(root, target_is_directory=True)
        assert main(['--report', str(root), str(tmp_path / 'alias')]) == 2

    def test_session_raises_a_dirrift_error(self, tmp_path):
        from dirrift.cli import parse_args
        from dirrift.session import ComparisonSession, Config
        with pytest.raises(DirriftError, match='same directory'):
            ComparisonSession(Config.from_args(parse_args([str(tmp_path), str(tmp_path)])))

    def test_nested_roots_are_still_allowed(self, tmp_path):
        """/data vs /data/backup is a supported case, handled by _detect_overlap."""
        from dirrift.cli import main
        (tmp_path / 'backup').mkdir()
        assert main(['--report', str(tmp_path), str(tmp_path / 'backup')]) in (0, 1)


class TestSameObject:
    @staticmethod
    def _st(dev, ino, ctime_ns=1):
        fields = [0o100644, ino, dev, 1, 0, 0, 0, 0, 0, 0]
        return os.stat_result(fields + [0.0, 0.0, 0.0, 0, 0, ctime_ns])

    def test_same_device_and_inode(self):
        assert same_object(self._st(1, 42), self._st(1, 42))

    def test_same_inode_and_ctime_across_devices(self):
        """Two mounts of one NFS export: different st_dev, same inode."""
        assert same_object(self._st(1, 42, 777), self._st(2, 42, 777))

    def test_same_inode_different_ctime_is_not_the_same(self):
        assert not same_object(self._st(1, 42, 777), self._st(2, 42, 778))

    def test_inode_zero_is_uninformative(self):
        assert not same_object(self._st(1, 0, 777), self._st(2, 0, 777))


# ══════════════════════════════════════════════════════════════════════════════
#  2. Deleting "the duplicate"                                            (FIXED)
# ══════════════════════════════════════════════════════════════════════════════

def _aliased_pair(tmp_path):
    """left/data is a symlink to right/data: one file, two paths."""
    left, right = tmp_path / 'L', tmp_path / 'R'
    (right / 'data').mkdir(parents=True)
    left.mkdir()
    (left / 'data').symlink_to(right / 'data', target_is_directory=True)
    (right / 'data' / 'f.txt').write_text('only copy')
    return left / 'data' / 'f.txt', right / 'data' / 'f.txt'


class TestDeleteWithTwin:
    def test_refuses_when_both_paths_are_one_file(self, tmp_path):
        mine, twin = _aliased_pair(tmp_path)
        with pytest.raises(AliasError):
            FileOps().delete(mine, twin=twin)
        assert twin.read_text() == 'only copy'

    def test_post_check_catches_what_the_pre_check_missed(self, tmp_path, monkeypatch):
        """If aliasing slips past the pre-check, the vanished twin still stops the batch."""
        import dirrift.file_ops as fo
        mine, twin = _aliased_pair(tmp_path)
        monkeypatch.setattr(fo, 'same_object', lambda a, b: False)
        with pytest.raises(AliasError, match='disappeared'):
            FileOps().delete(mine, twin=twin)

    def test_hard_links_in_different_directories_are_fine(self, tmp_path):
        """rsync --link-dest / cp -al backups share inodes on purpose; one link going loses nothing."""
        (tmp_path / 'a').mkdir()
        (tmp_path / 'b').mkdir()
        a = tmp_path / 'a' / 'f.txt'
        a.write_text('shared inode')
        os.link(a, tmp_path / 'b' / 'f.txt')
        FileOps().delete(a, twin=tmp_path / 'b' / 'f.txt')
        assert not a.exists() and (tmp_path / 'b' / 'f.txt').read_text() == 'shared inode'

    def test_independent_copies_are_deleted(self, tmp_path):
        (tmp_path / 'a').mkdir()
        (tmp_path / 'b').mkdir()
        a, b = tmp_path / 'a' / 'f.txt', tmp_path / 'b' / 'f.txt'
        a.write_text('x')
        b.write_text('x')
        FileOps().delete(a, twin=b)
        assert not a.exists() and b.exists()

    def test_alias_error_is_an_oserror(self):
        """The batch worker's generic `except OSError` must still catch it if order changes."""
        assert issubclass(AliasError, OSError)


class TestDeleteBreakdown:
    def test_only_copies_come_first(self):
        lines = delete_breakdown([_entry('a', FileStatus.IDENTICAL),
                                  _entry('b', FileStatus.LEFT_ONLY)], Side.LEFT)
        assert 'ONLY on LEFT' in lines[0]

    def test_counts(self):
        entries = ([_entry(f'i{n}', FileStatus.IDENTICAL) for n in range(3)]
                   + [_entry('e', FileStatus.ERROR), _entry('d', FileStatus.DIFFERENT)])
        text = '\n'.join(delete_breakdown(entries, Side.RIGHT))
        assert '3 files have an identical copy on LEFT' in text
        assert '1 file could not be compared' in text
        assert '1 file differs from the LEFT version' in text

    def test_one_file_reads_in_the_singular(self):
        """It used to say "1 have an identical copy" and "1 exist ONLY ... they will be gone"."""
        assert delete_breakdown([_entry('a', FileStatus.IDENTICAL)], Side.LEFT) == [
            '1 file has an identical copy on RIGHT']

    def test_right_only_is_the_danger_line_when_deleting_right(self):
        lines = delete_breakdown([_entry('x', FileStatus.RIGHT_ONLY)], Side.RIGHT)
        assert lines == ['⚠ 1 file exists ONLY on RIGHT — no other copy, it will be gone']

    def test_several_only_copies_read_in_the_plural(self):
        lines = delete_breakdown([_entry(n, FileStatus.RIGHT_ONLY) for n in 'xy'], Side.RIGHT)
        assert lines == ['⚠ 2 files exist ONLY on RIGHT — no other copy, they will be gone']

    def test_zero_counts_are_omitted(self):
        assert delete_breakdown([], Side.LEFT) == []


class TestSelectionNotes:
    """Shared by every confirm dialog — one wording, one place."""

    def test_hidden_rows_are_reported(self):
        assert selection_notes(n_hidden=1) == [
            '1 of these are not shown right now (hidden ≡, filtered or collapsed)']

    def test_refused_rows_are_reported(self):
        assert selection_notes(n_refused=1_234) == ['1,234 non-regular file(s) will be skipped']

    def test_nothing_to_say(self):
        assert selection_notes() == []

    def test_overwrite_names_the_losing_side(self):
        assert 'RIGHT version' in overwrite_warning(Side.RIGHT)[0]


# ══════════════════════════════════════════════════════════════════════════════
#  3. Summary claims with unverified entries                              (FIXED)
# ══════════════════════════════════════════════════════════════════════════════

class TestSummaryClaims:
    def test_errors_block_identical_trees(self):
        claim = subset_relation(Counter({FileStatus.IDENTICAL: 10, FileStatus.ERROR: 990}))
        assert 'IDENTICAL TREES' not in claim and 'unverified' in claim

    def test_errors_block_subset_claims(self):
        claim = subset_relation(Counter({FileStatus.LEFT_ONLY: 3, FileStatus.ERROR: 1}))
        assert '⊆' not in claim

    def test_identical_trees_still_claimed_when_clean(self):
        assert 'IDENTICAL TREES' in subset_relation(Counter({FileStatus.IDENTICAL: 5}))

    def test_bar_paints_errors_red(self):
        bar = similarity_bar(Counter({FileStatus.IDENTICAL: 1, FileStatus.ERROR: 9}), 10)
        assert f'[{sty(Sty.ST_ERROR)}]' in bar

    def test_one_error_in_a_million_is_still_visible(self):
        bar = similarity_bar(Counter({FileStatus.IDENTICAL: 999_999, FileStatus.ERROR: 1}), 1_000_000)
        assert f'[{sty(Sty.ST_ERROR)}]█' in bar

    def test_no_phantom_identical_cell(self):
        """Rounding leftovers used to be painted ░ even with zero identical files."""
        bar = similarity_bar(Counter({FileStatus.DIFFERENT: 7, FileStatus.LEFT_ONLY: 1,
                                      FileStatus.RIGHT_ONLY: 1}), 9)
        assert '░' not in bar

    def test_bar_never_exceeds_its_width(self):
        """Four statuses each rounding .5 up used to give a 32-cell bar."""
        from dirrift.model import BAR_WIDTH
        bar = similarity_bar(Counter({s: 1 for s in FileStatus if s is not FileStatus.IDENTICAL}), 4)
        assert sum(bar.count(ch) for ch in '█░') == BAR_WIDTH

    def test_percentage_never_rounds_up_to_100(self):
        bar = similarity_bar(Counter({FileStatus.IDENTICAL: 999_999, FileStatus.ERROR: 1}), 1_000_000)
        assert bar.endswith(' 99%≡')

    @pytest.mark.parametrize('counts', [
        [0, 0, 0, 0, 5], [1, 0, 0, 0, 10**7], [1, 1, 1, 1, 0], [7, 0, 1, 1, 0], [3, 5, 8, 13, 21],
    ])
    def test_allocation_invariants(self, counts):
        from dirrift.summary import bar_widths
        w = bar_widths(counts, 30)
        assert sum(w) == 30
        assert all((c == 0) == (x == 0) for c, x in zip(counts, w))

    def test_every_status_has_a_bar_slot(self):
        """Anything left out of BAR_ORDER would be painted as identical."""
        from dirrift.model import BAR_ORDER
        assert set(BAR_ORDER) == set(FileStatus)


# ══════════════════════════════════════════════════════════════════════════════
#  4. Caches without an mtime column                                      (FIXED)
# ══════════════════════════════════════════════════════════════════════════════

def test_cache_without_mtime_column_is_refused(tmp_path):
    p = tmp_path / 'c.csv'
    p.write_text(f'file;md5;size_bytes\n/a;{MD5_OF_HELLO};5\n', encoding='utf-8')
    with pytest.raises(CacheFormatError, match='modification-time'):
        HashCache(p)


# ══════════════════════════════════════════════════════════════════════════════
#  5. Durability of copy (XFS)                                           (FIXED)
# ══════════════════════════════════════════════════════════════════════════════

def test_copy_fsyncs_data_before_the_rename(tmp_path, monkeypatch):
    """On XFS a rename that lands before the data leaves a zero-length file after a crash."""
    from dirrift import file_ops
    events: list[str] = []
    real_fsync, real_replace, real_link = os.fsync, os.replace, os.link

    def _fsync(fd):
        events.append('fsync')
        return real_fsync(fd)

    def _replace(a, b):
        events.append('publish')
        return real_replace(a, b)

    def _link(a, b, **kwargs):
        events.append('publish')
        return real_link(a, b, **kwargs)

    monkeypatch.setattr(file_ops.os, 'fsync', _fsync)
    monkeypatch.setattr(file_ops.os, 'replace', _replace)
    monkeypatch.setattr(file_ops.os, 'link', _link)
    src = tmp_path / 'src.bin'
    src.write_bytes(b'payload')
    FileOps().copy(src, tmp_path / 'dst.bin')
    assert events == ['fsync', 'publish', 'fsync']      # data, final name, directory entry


def test_copy_ignores_a_stale_tmp_symlink(tmp_path):
    """A temp file left by a killed run must not redirect the write elsewhere."""
    victim = tmp_path / 'victim.txt'
    victim.write_text('do not touch')
    src, dst = tmp_path / 'src.txt', tmp_path / 'dst.txt'
    src.write_text('new content')
    os.symlink(victim, tmp_path / 'dst.txt.dirrift_tmp')
    FileOps().copy(src, dst)
    assert victim.read_text() == 'do not touch'
    assert dst.read_text() == 'new content' and not dst.is_symlink()


# ══════════════════════════════════════════════════════════════════════════════
#  Still open
# ══════════════════════════════════════════════════════════════════════════════

def test_append_to_cache_ending_in_multibyte_char_without_newline(tmp_path):
    cache = tmp_path / 'foreign.csv'
    cache.write_bytes(f'md5;size_bytes;mtime_ns;file\n{MD5_OF_HELLO};5;1;/x/café'.encode())
    cols = ('md5', 'size_bytes', 'mtime_ns', 'file')
    assert append_cache_csv(cache, cols, [(MD5_OF_HELLO, '5', '2', '/x/b')], ';') == 1
    assert cache.read_text(encoding='utf-8').splitlines()[-2:] == [
        f'{MD5_OF_HELLO};5;1;/x/café', f'{MD5_OF_HELLO};5;2;/x/b']


def test_prober_does_not_confirm_ambiguous_width(monkeypatch):
    real = hashing.make_hasher

    def no_xxhash(algo):
        if algo.startswith('xxh'):
            raise ImportError('xxhash not installed')
        return real(algo)

    monkeypatch.setattr(hashing, 'make_hasher', no_xxhash)
    cache = HashCache(None)
    cache._map = {('/nonexistent/f.bin', 10): (0, 'ab' * 16)}
    assert cache.check_algo('md5').status != 'confirmed'


def test_preflight_accepts_unchanged_followed_symlink(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    (root / 'target.txt').write_text('x' * 1000)
    os.symlink('target.txt', root / 'link.txt')
    sf = scan_directory(root, symlinks=SymlinkMode.SAFE)['link.txt']
    assert sf.kind is FileKind.REGULAR
    entry = FileEntry.from_scan('link.txt', FileStatus.IDENTICAL, sf, sf)
    req = MutationRequirement.unchanged_since_scan(entry, Side.LEFT, follow_symlinks=True)
    assert FileOps().preflight(req) is None


def test_copy_refuses_destination_outside_tree(tmp_path):
    left, right, outside = tmp_path / 'L', tmp_path / 'R', tmp_path / 'elsewhere'
    (left / 'data').mkdir(parents=True)
    right.mkdir()
    outside.mkdir()
    (left / 'data' / 'f.txt').write_text('payload')
    os.symlink(outside, right / 'data')
    with pytest.raises(OSError, match='symlink'):
        FileOps().copy(left / 'data' / 'f.txt', right / 'data' / 'f.txt', confine_to=right)
    assert not (outside / 'f.txt').exists()


def test_copy_into_real_subdirectories_is_still_allowed(tmp_path):
    right = tmp_path / 'R'
    (right / 'a').mkdir(parents=True)
    src = tmp_path / 'src.txt'
    src.write_text('payload')
    FileOps().copy(src, right / 'a' / 'b' / 'f.txt', confine_to=right)
    assert (right / 'a' / 'b' / 'f.txt').read_text() == 'payload'
