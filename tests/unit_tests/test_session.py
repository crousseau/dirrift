# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.session — configuration, cache lifecycle, orchestration.

``ComparisonSession`` is the only place that owns the *order* of operations:
open the cache, settle the algorithm, then compare.  Getting that order wrong
means reading cached digests under an algorithm that did not produce them, so
the guard in ``compare()`` matters more than anything else in this module.
"""
from __future__ import annotations

import argparse
import threading
from pathlib import Path

import pytest

from dirrift.exceptions import DirriftError
from dirrift.hashing import CacheAlgoError, CacheFormatError, hash_file
from dirrift.model import DEFAULT_HASH, FileStatus, SymlinkMode
from dirrift.patterns import PathRules
from dirrift.session import ComparisonSession, Config

from tests.unit_tests.conftest import write_csv


# ── helpers ───────────────────────────────────────────────────────────────────

def write(path: Path, content: bytes | str = b'x') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        path.write_text(content, encoding='utf-8')
    else:
        path.write_bytes(content)
    return path


def make_ns(left: Path, right: Path, **overrides) -> argparse.Namespace:
    """A Namespace shaped exactly like what ``parse_args`` produces."""
    base = dict(
        left=left, right=right,
        hash=DEFAULT_HASH, hash_explicit=False, cache_algo=None,
        jobs=0, chunk_size=1 << 20,
        cache=None, cache_sep=';', cache_root=None,
        cache_out_path=None, update_cache=False,
        same_fs=False, dry_run=False, prune_empty_dirs=False,
        symlinks=SymlinkMode.NEVER.value,
        patterns_all=(),
        tag_left='LEFT', tag_right='RIGHT',
        show_identical=False,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def make_cfg(left: Path, right: Path, **overrides) -> Config:
    return Config.from_args(make_ns(left, right, **overrides))


@pytest.fixture
def trees(tmp_path) -> tuple[Path, Path]:
    """Two small trees: one identical pair, one differing pair, one each side only."""
    left, right = tmp_path / 'l', tmp_path / 'r'
    write(left / 'same.txt', b'identical')
    write(right / 'same.txt', b'identical')
    write(left / 'diff.txt', b'aaaa')
    write(right / 'diff.txt', b'bbbb')
    write(left / 'left_only.txt', b'l')
    write(right / 'right_only.txt', b'r')
    return left, right


def cache_for(tmp_path: Path, algo: str, *paths: Path, name='cache.csv',
              hash_col: str | None = None) -> Path:
    """A cache describing real files, so ``check_algo`` can actually verify it."""
    rows = []
    for p in paths:
        st = p.stat()
        rows.append((str(p), hash_file(p, algo), st.st_size, st.st_mtime_ns))
    return write_csv(tmp_path / name,
                     ('file', hash_col or algo, 'size_bytes', 'mtime_ns'), rows)


# ══════════════════════════════════════════════════════════════════════════════
#  Config
# ══════════════════════════════════════════════════════════════════════════════

class TestConfigFromArgs:
    def test_roots_are_resolved(self, tmp_path):
        left, right = tmp_path / 'l', tmp_path / 'r'
        left.mkdir(); right.mkdir()
        cfg = Config.from_args(make_ns(left / 'sub' / '..', right))
        assert cfg.left == left.resolve()

    @pytest.mark.parametrize('field, value', [
        ('algo', 'sha256'), ('jobs', 4), ('chunk_size', 65536),
        ('same_fs', True), ('dry_run', True), ('prune_empty_dirs', True),
        ('show_identical', True), ('update_cache', True),
        ('tag_left', 'laptop'), ('tag_right', 'nas'),
    ])
    def test_scalars_are_carried_over(self, tmp_path, field, value):
        left, right = tmp_path / 'l', tmp_path / 'r'
        left.mkdir(); right.mkdir()
        ns_field = {'algo': 'hash'}.get(field, field)
        cfg = Config.from_args(make_ns(left, right, **{ns_field: value}))
        assert getattr(cfg, field) == value

    def test_symlink_mode_becomes_an_enum(self, tmp_path):
        """argparse hands over a string; everything downstream expects the enum."""
        left, right = tmp_path / 'l', tmp_path / 'r'
        left.mkdir(); right.mkdir()
        cfg = Config.from_args(make_ns(left, right, symlinks='always'))
        assert cfg.symlinks is SymlinkMode.ALWAYS

    def test_patterns_become_a_tuple(self, tmp_path):
        left, right = tmp_path / 'l', tmp_path / 'r'
        left.mkdir(); right.mkdir()
        cfg = Config.from_args(make_ns(left, right, patterns_all=['*.log', 'build/']))
        assert cfg.patterns == ('*.log', 'build/')

    def test_is_frozen(self, tmp_path):
        """Config is shared with worker threads — it must not be mutable."""
        left, right = tmp_path / 'l', tmp_path / 'r'
        left.mkdir(); right.mkdir()
        cfg = make_cfg(left, right)
        with pytest.raises(Exception):
            # noinspection dataclass
            cfg.algo = 'sha1'


class TestConfigDerived:
    def test_workers_resolves_auto(self, tmp_path):
        import os
        left, right = tmp_path / 'l', tmp_path / 'r'
        left.mkdir(); right.mkdir()
        assert make_cfg(left, right, jobs=0).workers == (os.cpu_count() or 4)

    def test_workers_passes_through_a_positive_count(self, tmp_path):
        left, right = tmp_path / 'l', tmp_path / 'r'
        left.mkdir(); right.mkdir()
        assert make_cfg(left, right, jobs=6).workers == 6

    @pytest.mark.parametrize('mode, expected', [
        (SymlinkMode.NEVER,  False),
        (SymlinkMode.SAFE,   True),
        (SymlinkMode.ALWAYS, True),
    ])
    def test_dereference_follows_the_symlink_mode(self, tmp_path, mode, expected):
        left, right = tmp_path / 'l', tmp_path / 'r'
        left.mkdir(); right.mkdir()
        assert make_cfg(left, right, symlinks=mode.value).dereference is expected


# ══════════════════════════════════════════════════════════════════════════════
#  Construction
# ══════════════════════════════════════════════════════════════════════════════

class TestSessionInit:
    def test_algo_seeded_from_config(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right, hash='sha1'))
        assert s.algo == 'sha1'

    def test_cache_starts_closed(self, trees):
        left, right = trees
        assert ComparisonSession(make_cfg(left, right)).cache is None

    def test_scanners_are_built_for_both_roots(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right))
        assert s.left_scanner.root == left.resolve()
        assert s.right_scanner.root == right.resolve()

    def test_no_overlap_between_disjoint_roots(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right))
        assert (s.excl_left, s.excl_right) == (None, None)

    def test_nested_right_is_excluded_from_the_left_scan(self, tmp_path):
        left = tmp_path / 'data'
        right = left / 'backup'
        write(left / 'a.txt')
        write(right / 'b.txt')
        s = ComparisonSession(make_cfg(left, right))
        assert s.excl_left == right.resolve() and s.excl_right is None

    def test_overlap_exclusion_reaches_the_scanner(self, tmp_path):
        left = tmp_path / 'data'
        right = left / 'backup'
        write(left / 'a.txt')
        write(right / 'b.txt')
        s = ComparisonSession(make_cfg(left, right))
        assert list(s.scan()[0]) == ['a.txt']

    def test_each_scanner_gets_its_own_rules(self, trees):
        """PathRules mutates `hits`; sharing one instance across concurrent walks races."""
        left, right = trees
        s = ComparisonSession(make_cfg(left, right, patterns_all=('*.log',)))
        assert s.left_scanner.rules is not s.right_scanner.rules

    def test_scanners_share_the_same_patterns(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right, patterns_all=('*.log',)))
        assert s.left_scanner.rules.patterns == s.right_scanner.rules.patterns

    def test_no_patterns_means_no_rules_object(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right, patterns_all=()))
        assert s.left_scanner.rules is None


# ══════════════════════════════════════════════════════════════════════════════
#  Cache lifecycle
# ══════════════════════════════════════════════════════════════════════════════

class TestOpenCache:
    def test_no_cache_configured_is_a_no_op(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right))
        s.open_cache()
        assert s.cache is None

    def test_loads_a_valid_cache(self, trees, tmp_path):
        left, right = trees
        cache = cache_for(tmp_path, 'md5', left / 'same.txt')
        s = ComparisonSession(make_cfg(left, right, cache=cache))
        s.open_cache()
        assert s.cache is not None and len(s.cache) == 1

    def test_missing_file_raises_a_dirrift_error(self, trees, tmp_path):
        """cli.main catches DirriftError; anything else escapes as a traceback."""
        left, right = trees
        s = ComparisonSession(make_cfg(left, right, cache=tmp_path / 'nope.csv'))
        with pytest.raises(DirriftError):
            s.open_cache()

    def test_malformed_cache_raises(self, trees, tmp_path):
        left, right = trees
        bad = write(tmp_path / 'bad.csv', 'alpha;beta\n1;2\n')
        s = ComparisonSession(make_cfg(left, right, cache=bad))
        with pytest.raises(CacheFormatError):
            s.open_cache()

    def test_writable_only_when_update_requested(self, trees, tmp_path):
        left, right = trees
        cache = cache_for(tmp_path, 'md5', left / 'same.txt')
        s = ComparisonSession(make_cfg(left, right, cache=cache))
        s.open_cache()
        assert s.cache._writable is False

    def test_writable_when_update_requested(self, trees, tmp_path):
        left, right = trees
        cache = cache_for(tmp_path, 'md5', left / 'same.txt')
        s = ComparisonSession(make_cfg(left, right, cache=cache,
                                       update_cache=True, cache_out_path=cache))
        s.open_cache()
        assert s.cache._writable is True

    def test_dry_run_forces_read_only(self, trees, tmp_path):
        """--dry-run promises no writes, whatever else was asked for."""
        left, right = trees
        cache = cache_for(tmp_path, 'md5', left / 'same.txt')
        s = ComparisonSession(make_cfg(left, right, cache=cache, update_cache=True,
                                       cache_out_path=cache, dry_run=True))
        s.open_cache()
        assert s.cache._writable is False

    def test_second_call_does_not_reload(self, trees, tmp_path):
        left, right = trees
        cache = cache_for(tmp_path, 'md5', left / 'same.txt')
        s = ComparisonSession(make_cfg(left, right, cache=cache))
        s.open_cache()
        first = s.cache
        s.open_cache()
        assert s.cache is first

    def test_cache_root_is_forwarded(self, trees, tmp_path):
        left, right = trees
        f = left / 'same.txt'
        st = f.stat()
        rel = str(f.relative_to(left))
        cache = write_csv(tmp_path / 'c.csv', ('file', 'md5', 'size_bytes', 'mtime_ns'),
                          [(rel, hash_file(f, 'md5'), st.st_size, st.st_mtime_ns)])
        s = ComparisonSession(make_cfg(left, right, cache=cache, cache_root=left))
        s.open_cache()
        assert s.cache.get(f, st.st_size, st.st_mtime_ns) is not None


class TestDropCache:
    def test_forgets_the_cache(self, trees, tmp_path):
        left, right = trees
        cache = cache_for(tmp_path, 'md5', left / 'same.txt')
        s = ComparisonSession(make_cfg(left, right, cache=cache))
        s.open_cache()
        s.drop_cache('bad news')
        assert s.cache is None

    def test_sets_the_disabled_flag(self, trees, tmp_path):
        left, right = trees
        cache = cache_for(tmp_path, 'md5', left / 'same.txt')
        s = ComparisonSession(make_cfg(left, right, cache=cache))
        s.open_cache()
        s.drop_cache('bad news')
        assert s.cache_disabled is True

    def test_rescan_does_not_reload_it(self, trees, tmp_path):
        """A rescan would fail identically — do not re-prompt the user each time."""
        left, right = trees
        cache = cache_for(tmp_path, 'md5', left / 'same.txt')
        s = ComparisonSession(make_cfg(left, right, cache=cache))
        s.open_cache()
        s.drop_cache('bad news')
        s.open_cache()
        assert s.cache is None

    def test_dropping_before_opening_is_safe(self, trees, tmp_path):
        left, right = trees
        cache = cache_for(tmp_path, 'md5', left / 'same.txt')
        s = ComparisonSession(make_cfg(left, right, cache=cache))
        s.drop_cache('never opened')
        s.open_cache()
        assert s.cache is None


class TestResolveAlgo:
    def test_no_cache_keeps_the_configured_algo(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right, hash='sha1'))
        assert s.resolve_algo() is None
        assert s.algo == 'sha1'

    def test_matching_cache_is_silent(self, trees, tmp_path):
        left, right = trees
        files = [left / 'same.txt', left / 'diff.txt', left / 'left_only.txt']
        cache = cache_for(tmp_path, 'md5', *files)
        s = ComparisonSession(make_cfg(left, right, cache=cache, hash='md5', hash_explicit=True))
        s.open_cache()
        assert s.resolve_algo() is None
        assert s.algo == 'md5'

    def test_adopts_the_cache_algo_when_hash_was_not_given(self, trees, tmp_path):
        left, right = trees
        files = [left / 'same.txt', left / 'diff.txt', left / 'left_only.txt']
        cache = cache_for(tmp_path, 'sha256', *files)
        s = ComparisonSession(make_cfg(left, right, cache=cache, hash='md5', hash_explicit=False))
        s.open_cache()
        warning = s.resolve_algo()
        assert s.algo == 'sha256' and 'sha256' in warning

    def test_refuses_to_override_an_explicit_hash(self, trees, tmp_path):
        """The user asked for md5; answering a sha256 question instead is wrong."""
        left, right = trees
        files = [left / 'same.txt', left / 'diff.txt', left / 'left_only.txt']
        cache = cache_for(tmp_path, 'sha256', *files)
        s = ComparisonSession(make_cfg(left, right, cache=cache, hash='md5', hash_explicit=True))
        s.open_cache()
        with pytest.raises(CacheAlgoError):
            s.resolve_algo()

    def test_assertion_skips_verification(self, trees, tmp_path):
        left, right = trees
        files = [left / 'same.txt']
        cache = cache_for(tmp_path, 'sha256', *files)
        s = ComparisonSession(make_cfg(left, right, cache=cache,
                                       hash='sha256', cache_algo='sha256'))
        s.open_cache()
        assert s.resolve_algo() is None

    def test_sets_the_resolved_flag(self, trees, tmp_path):
        left, right = trees
        cache = cache_for(tmp_path, 'md5', left / 'same.txt')
        s = ComparisonSession(make_cfg(left, right, cache=cache, hash='md5', hash_explicit=True))
        s.open_cache()
        s.resolve_algo()
        assert s._algo_resolved is True


class TestFlushCache:
    def _writable_session(self, trees, tmp_path, **overrides):
        left, right = trees
        cache = write_csv(tmp_path / 'c.csv', ('file', 'md5', 'size_bytes', 'mtime_ns'), [])
        cfg = make_cfg(left, right, cache=cache, hash='md5', hash_explicit=True,
                       update_cache=True, cache_out_path=cache, **overrides)
        s = ComparisonSession(cfg)
        s.open_cache()
        s.resolve_algo()
        return s, cache

    def test_nothing_written_without_update_cache(self, trees, tmp_path):
        left, right = trees
        cache = cache_for(tmp_path, 'md5', left / 'same.txt')
        s = ComparisonSession(make_cfg(left, right, cache=cache, hash='md5', hash_explicit=True))
        s.open_cache(); s.resolve_algo()
        s.compare(*s.scan())
        assert s.flush_cache() == 0

    def test_nothing_written_without_a_cache(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right))
        assert s.flush_cache() == 0

    def test_appends_when_out_path_is_the_cache(self, trees, tmp_path):
        s, cache = self._writable_session(trees, tmp_path)
        s.compare(*s.scan())
        n = s.flush_cache()
        assert n > 0
        assert len(cache.read_text(encoding='utf-8').splitlines()) == 1 + n

    def test_full_rewrite_when_out_path_differs(self, trees, tmp_path):
        left, right = trees
        src = cache_for(tmp_path, 'md5', left / 'same.txt', name='in.csv')
        out = tmp_path / 'out.csv'
        cfg = make_cfg(left, right, cache=src, hash='md5', hash_explicit=True,
                       update_cache=True, cache_out_path=out)
        s = ComparisonSession(cfg)
        s.open_cache(); s.resolve_algo()
        s.compare(*s.scan())
        assert s.flush_cache() > 0
        assert out.exists()

    def test_rewrite_header_names_the_algorithm(self, trees, tmp_path):
        left, right = trees
        src = cache_for(tmp_path, 'md5', left / 'same.txt', name='in.csv')
        out = tmp_path / 'out.csv'
        cfg = make_cfg(left, right, cache=src, hash='md5', hash_explicit=True,
                       update_cache=True, cache_out_path=out)
        s = ComparisonSession(cfg)
        s.open_cache(); s.resolve_algo()
        s.compare(*s.scan())
        s.flush_cache()
        assert out.read_text(encoding='utf-8').splitlines()[0].split(';')[1] == 'md5'

    def test_flushed_digests_are_reusable(self, trees, tmp_path):
        """Round-trip: what one run writes, the next must be able to read."""
        from dirrift.hashing import HashCache
        s, cache = self._writable_session(trees, tmp_path)
        s.compare(*s.scan())
        s.flush_cache()
        f = (trees[0] / 'same.txt')
        st = f.stat()
        assert HashCache(cache).get(f, st.st_size, st.st_mtime_ns) is not None


# ══════════════════════════════════════════════════════════════════════════════
#  scan / compare
# ══════════════════════════════════════════════════════════════════════════════

class TestScan:
    def test_returns_both_sides(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right))
        l, r = s.scan()
        assert 'same.txt' in l and 'same.txt' in r

    def test_left_and_right_are_not_swapped(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right))
        l, r = s.scan()
        assert 'left_only.txt' in l and 'left_only.txt' not in r

    def test_counters_are_available_afterwards(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right, patterns_all=('*.txt',)))
        s.scan()
        assert s.left_scanner.n_excluded > 0

    def test_rescan_reflects_the_current_tree(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right))
        before = len(s.scan()[0])
        write(left / 'new.txt')
        assert len(s.scan()[0]) == before + 1

    def test_patterns_apply_to_both_sides(self, trees):
        left, right = trees
        write(left / 'x.log'); write(right / 'y.log')
        s = ComparisonSession(make_cfg(left, right, patterns_all=('*.log',)))
        l, r = s.scan()
        assert 'x.log' not in l and 'y.log' not in r

    def test_missing_root_propagates(self, tmp_path):
        left, right = tmp_path / 'l', tmp_path / 'r'
        left.mkdir(); right.mkdir()
        s = ComparisonSession(make_cfg(left, right))
        right.rmdir()
        with pytest.raises(OSError):
            s.scan()


class TestCompare:
    def test_classifies_every_path(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right))
        entries = s.compare(*s.scan())
        assert {e.rel_path for e in entries} == {
            'same.txt', 'diff.txt', 'left_only.txt', 'right_only.txt'}

    @pytest.mark.parametrize('rel, status', [
        ('same.txt',       FileStatus.IDENTICAL),
        ('diff.txt',       FileStatus.DIFFERENT),
        ('left_only.txt',  FileStatus.LEFT_ONLY),
        ('right_only.txt', FileStatus.RIGHT_ONLY),
    ])
    def test_statuses(self, trees, rel, status):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right))
        entries = {e.rel_path: e for e in s.compare(*s.scan())}
        assert entries[rel].status is status

    def test_uses_the_resolved_algorithm_not_the_configured_one(self, trees, tmp_path):
        """After adopting the cache's algorithm, comparison must use the new one."""
        left, right = trees
        files = [left / 'same.txt', left / 'diff.txt', left / 'left_only.txt']
        cache = cache_for(tmp_path, 'sha256', *files)
        s = ComparisonSession(make_cfg(left, right, cache=cache, hash='md5', hash_explicit=False))
        s.open_cache()
        s.resolve_algo()
        s.compare(*s.scan())
        assert s.algo == 'sha256'
        assert s.cache.hits > 0          # digests were read as sha256, and matched

    def test_refuses_to_run_before_resolve_algo(self, trees, tmp_path):
        """The guard that stops digests being read under the wrong algorithm."""
        left, right = trees
        cache = cache_for(tmp_path, 'md5', left / 'same.txt')
        s = ComparisonSession(make_cfg(left, right, cache=cache))
        s.open_cache()
        with pytest.raises(RuntimeError, match='resolve_algo'):
            s.compare(*s.scan())

    def test_no_guard_when_there_is_no_cache(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right))
        assert s.compare(*s.scan())      # must not raise

    def test_progress_callback_is_forwarded(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right))
        seen: list[tuple[int, int]] = []
        s.compare(*s.scan(), progress_cb=lambda d, t, c='': seen.append((d, t)))
        assert seen and seen[-1][0] == seen[-1][1]

    def test_cancellation_is_forwarded(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right))
        token = threading.Event()
        token.set()
        entries = {e.rel_path: e for e in s.compare(*s.scan(), cancel=token)}
        assert entries['same.txt'].status is FileStatus.ERROR

    def test_cache_hits_are_counted(self, trees, tmp_path):
        left, right = trees
        files = [left / 'same.txt', right / 'same.txt']
        cache = cache_for(tmp_path, 'md5', *files)
        s = ComparisonSession(make_cfg(left, right, cache=cache, hash='md5', hash_explicit=True))
        s.open_cache(); s.resolve_algo()
        s.compare(*s.scan())
        assert s.cache.hits == 2

    def test_worker_count_comes_from_config(self, trees):
        left, right = trees
        s = ComparisonSession(make_cfg(left, right, jobs=1))
        assert len(s.compare(*s.scan())) == 4


class TestEndToEnd:
    def test_full_sequence_on_identical_trees(self, tmp_path):
        left, right = tmp_path / 'l', tmp_path / 'r'
        for root in (left, right):
            write(root / 'a.txt', b'one')
            write(root / 'sub' / 'b.txt', b'two')
        s = ComparisonSession(make_cfg(left, right))
        s.open_cache()
        s.resolve_algo()
        entries = s.compare(*s.scan())
        assert all(e.status is FileStatus.IDENTICAL for e in entries)

    def test_second_run_with_the_written_cache_hits_every_file(self, tmp_path):
        """The cache workflow's whole promise: hash once, compare many times."""
        from dirrift.hashing import HashCache
        left, right = tmp_path / 'l', tmp_path / 'r'
        for root in (left, right):
            write(root / 'a.txt', b'one')
            write(root / 'b.txt', b'two')

        cache = write_csv(tmp_path / 'c.csv', ('file', 'md5', 'size_bytes', 'mtime_ns'), [])
        cfg = make_cfg(left, right, cache=cache, hash='md5', hash_explicit=True,
                       update_cache=True, cache_out_path=cache)
        first = ComparisonSession(cfg)
        first.open_cache(); first.resolve_algo()
        first.compare(*first.scan())
        assert first.flush_cache() == 4

        second = ComparisonSession(cfg)
        second.open_cache(); second.resolve_algo()
        second.compare(*second.scan())
        assert second.cache.hits == 4 and second.cache.misses == 0
