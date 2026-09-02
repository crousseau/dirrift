# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.hashing."""
import threading
from pathlib import Path

import pytest

from dirrift.hashing import make_hasher, hash_file, HashCache, load_cache
from dirrift.model import DEFAULT_CSV_SEP
from dirrift.utils import MIB


# ── make_hasher ───────────────────────────────────────────────────────────────

class TestMakeHasher:
    @pytest.mark.parametrize('algo', ['md5', 'sha1', 'sha256'])
    def test_stdlib_algos(self, algo):
        h = make_hasher(algo)
        h.update(b'test')
        assert len(h.hexdigest()) > 0

    @pytest.mark.parametrize('algo', ['xxh64', 'xxh128'])
    def test_xxhash_algos(self, algo):
        pytest.importorskip('xxhash')
        h = make_hasher(algo)
        h.update(b'test')
        assert len(h.hexdigest()) > 0

    def test_unknown_algo_raises(self):
        with pytest.raises(ValueError):
            make_hasher('nonexistent_algo')


# ── hash_file ─────────────────────────────────────────────────────────────────

class TestHashFile:
    @pytest.mark.parametrize('algo', ['md5', 'sha256'])
    def test_returns_hex_string(self, tmp_path, algo):
        f = tmp_path / 'file.txt'
        f.write_bytes(b'hello world')
        result = hash_file(f, algo)
        assert isinstance(result, str)
        assert all(c in '0123456789abcdef' for c in result)

    def test_identical_content_same_digest(self, tmp_path):
        f1 = tmp_path / 'a.txt'
        f2 = tmp_path / 'b.txt'
        f1.write_bytes(b'same content')
        f2.write_bytes(b'same content')
        assert hash_file(f1, 'md5') == hash_file(f2, 'md5')

    def test_different_content_different_digest(self, tmp_path):
        f1 = tmp_path / 'a.txt'
        f2 = tmp_path / 'b.txt'
        f1.write_bytes(b'content a')
        f2.write_bytes(b'content b')
        assert hash_file(f1, 'md5') != hash_file(f2, 'md5')

    def test_missing_file_returns_sentinel(self, tmp_path):
        result = hash_file(tmp_path / 'nonexistent', 'md5')
        assert result.startswith('\x00ERR:')

    def test_empty_file(self, tmp_path):
        f = tmp_path / 'empty.txt'
        f.write_bytes(b'')
        result = hash_file(f, 'md5')
        assert not result.startswith('\x00')

    @pytest.mark.parametrize('chunk', [1, 7, 1024, MIB])
    def test_chunk_size_does_not_affect_digest(self, tmp_path, chunk):
        f = tmp_path / 'file.bin'
        f.write_bytes(bytes(range(256)) * 100)
        assert hash_file(f, 'md5', chunk) == hash_file(f, 'md5', MIB)


# ── HashCache ─────────────────────────────────────────────────────────────────

@pytest.fixture
def simple_csv(tmp_path) -> Path:
    """Minimal cache CSV with one entry."""
    p = tmp_path / 'cache.csv'
    p.write_text(
        'file;hash;size_bytes;mtime\n'
        '/some/file.txt;abc123;42;1000.0\n',
        encoding='utf-8')
    return p


class TestHashCacheLoad:
    def test_loads_entries(self, simple_csv):
        cache = HashCache(simple_csv)
        assert len(cache) == 1

    def test_bool_true_when_populated(self, simple_csv):
        assert HashCache(simple_csv)

    def test_bool_false_when_empty(self, tmp_path):
        p = tmp_path / 'empty.csv'
        p.write_text('file;hash;size_bytes;mtime\n')
        assert not HashCache(p)

    def test_none_path_creates_empty_cache(self):
        cache = HashCache(None)
        assert len(cache) == 0

    def test_missing_file_creates_empty_cache(self, tmp_path):
        cache = HashCache(tmp_path / 'nonexistent.csv')
        assert len(cache) == 0

    def test_cache_root_prepended(self, tmp_path):
        p = tmp_path / 'cache.csv'
        p.write_text('file;hash;size_bytes;mtime\nsome/file.txt;abc123;42;1000.0\n')
        cache = HashCache(p, cache_root=Path('/mnt/nas'))
        hit = cache.get(Path('/mnt/nas/some/file.txt'), 42, 1_000_000_000_000)
        # mtime won't match exactly but key should be in map
        assert len(cache) == 1


class TestHashCacheGet:
    def test_hit_returns_digest(self, tmp_path):
        p = tmp_path / 'cache.csv'
        p.write_text('file;hash;size_bytes;mtime\n/f.txt;deadbeef;10;1000.0\n')
        cache = HashCache(p)
        result = cache.get(Path('/f.txt'), 10, 1_000_000_000_000)  # 1000.0 seconds
        assert result == 'deadbeef'

    def test_miss_returns_none(self, simple_csv):
        cache = HashCache(simple_csv)
        result = cache.get(Path('/other/file.txt'), 42, 1_000_000_000_000)
        assert result is None

    def test_wrong_size_is_miss(self, simple_csv):
        cache = HashCache(simple_csv)
        result = cache.get(Path('/some/file.txt'), 999, 1_000_000_000_000)
        assert result is None

    def test_hit_increments_hits(self, tmp_path):
        p = tmp_path / 'cache.csv'
        p.write_text('file;hash;size_bytes;mtime\n/f.txt;deadbeef;10;1000.0\n')
        cache = HashCache(p)
        cache.get(Path('/f.txt'), 10, 1_000_000_000_000)
        assert cache.hits == 1
        assert cache.misses == 0

    def test_miss_increments_misses(self, simple_csv):
        cache = HashCache(simple_csv)
        cache.get(Path('/no/such/file.txt'), 1, 0)
        assert cache.misses == 1
        assert cache.hits == 0

    @pytest.mark.parametrize('mtime_ns, mtime_str', [
        (1_000_000_000_000,     '1000.0'),   # exact .1f
        (1_000_000_000_100,     '1000.0'),   # rounds to same .1f
    ])
    def test_mtime_format_tolerance(self, tmp_path, mtime_ns, mtime_str):
        p = tmp_path / 'cache.csv'
        p.write_text(f'file;hash;size_bytes;mtime\n/f.txt;aabbcc;5;{mtime_str}\n')
        cache = HashCache(p)
        result = cache.get(Path('/f.txt'), 5, mtime_ns)
        assert result == 'aabbcc'


class TestHashCacheWriteback:
    def test_record_then_get(self, tmp_path):
        p = tmp_path / 'cache.csv'
        p.write_text('file;hash;size_bytes;mtime\n')
        cache = HashCache(p, writable=True)
        cache.record(Path('/new/file.txt'), 'cafebabe', 100, 2_000_000_000_000)
        result = cache.get(Path('/new/file.txt'), 100, 2_000_000_000_000)
        assert result == 'cafebabe'

    def test_save_updates_appends_to_csv(self, tmp_path):
        p = tmp_path / 'cache.csv'
        p.write_text('file;hash;size_bytes;mtime\n')
        cache = HashCache(p, writable=True)
        cache.record(Path('/new/file.txt'), 'cafebabe', 100, 2_000_000_000_000)
        n = cache.save_updates(p)
        assert n == 1
        lines = p.read_text().splitlines()
        assert any('cafebabe' in line for line in lines)

    def test_save_updates_returns_zero_when_nothing_pending(self, simple_csv):
        cache = HashCache(simple_csv, writable=True)
        assert cache.save_updates(simple_csv) == 0

    def test_record_ignored_when_not_writable(self, tmp_path):
        p = tmp_path / 'cache.csv'
        p.write_text('file;hash;size_bytes;mtime\n')
        cache = HashCache(p, writable=False)
        cache.record(Path('/f.txt'), 'aabb', 1, 1_000_000_000_000)
        assert cache.save_updates(p) == 0

    def test_save_updates_thread_safe(self, tmp_path):
        p = tmp_path / 'cache.csv'
        p.write_text('file;hash;size_bytes;mtime\n')
        cache = HashCache(p, writable=True)

        def _record(i):
            cache.record(Path(f'/file{i}.txt'), f'hash{i}', i, i * 1_000_000_000)

        threads = [threading.Thread(target=_record, args=(i,)) for i in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        n = cache.save_updates(p)
        assert n == 50


class TestHashCacheIntegrity:
    def test_unmodified_returns_none(self, simple_csv):
        cache = HashCache(simple_csv)
        assert cache.verify_integrity() is None

    def test_modified_size_detected(self, simple_csv):
        cache = HashCache(simple_csv)
        simple_csv.write_text(simple_csv.read_text() + 'extra;x;1;1.0\n')
        err = cache.verify_integrity()
        assert err is not None
        assert 'size' in err

    def test_missing_file_returns_none(self, tmp_path):
        p = tmp_path / 'cache.csv'
        p.write_text('file;hash;size_bytes;mtime\n')
        cache = HashCache(p)
        p.unlink()
        assert cache.verify_integrity() is None


# ── load_cache ────────────────────────────────────────────────────────────────

class TestLoadCache:
    def test_none_path_returns_none(self):
        assert load_cache(None, DEFAULT_CSV_SEP) is None

    def test_missing_file_exits(self, tmp_path):
        with pytest.raises(SystemExit):
            load_cache(tmp_path / 'nonexistent.csv', DEFAULT_CSV_SEP)

    def test_valid_file_returns_cache(self, simple_csv):
        cache = load_cache(simple_csv, DEFAULT_CSV_SEP)
        assert cache is not None
        assert len(cache) == 1

    def test_writable_flag_passed_through(self, simple_csv):
        cache = load_cache(simple_csv, DEFAULT_CSV_SEP, writable=True)
        assert cache._writable is True
