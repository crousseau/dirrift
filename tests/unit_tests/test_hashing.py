# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.hashing."""
from __future__ import annotations

import os
import threading
from pathlib import Path
import csv

import pytest

from tests.unit_tests.conftest import write_csv, write_raw
from dirrift.hashing import (make_hasher, AlgoCheck, CANCELLED, CacheAlgoError, CacheFormatError, ERR_PREFIX,
                             HashCache, _algo_from_column_name, _digest_problem, _find_column, _hash_and_update,
                             _merge_overflow, _mtime_decimals, _mtime_to_ns_scale, _normalise_digest, _to_ns,
                             algos_by_digest_len, append_cache_csv, hash_file, load_cache, resolve_cache_algo,
                             write_cache_csv, CacheSchema, MtimeCodec, RaggedRowRepairer)
from dirrift.model import DEFAULT_CSV_SEP, FileEntry, FileStatus, ScannedFile, Side, cache_columns
from dirrift.exceptions import DirriftError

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
        mtime_ns = 1000 * 1_000_000_000                       # the 1000.0 s of the row
        assert cache.get(Path('/mnt/nas/some/file.txt'), 42, mtime_ns) == 'abc123'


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


# ── digest width → candidate algorithms ───────────────────────────────────────

class TestAlgosByDigestLen:
    @pytest.mark.parametrize('length, expected', [
        (16, ('xxh64',)), (32, ('md5', 'xxh128')), (40, ('sha1',)), (64, ('sha256',)),
    ])
    def test_known_widths(self, length, expected):
        assert algos_by_digest_len('a' * length) == expected

    @pytest.mark.parametrize('length', [0, 1, 15, 33, 63, 65, 128])
    def test_unknown_widths_yield_nothing(self, length):
        assert algos_by_digest_len('a' * length) == ()

    def test_whitespace_is_ignored(self):
        assert algos_by_digest_len('  ' + 'a' * 32 + '  ') == ('md5', 'xxh128')


class TestAlgoFromColumnName:
    @pytest.mark.parametrize('name, expected', [
        ('md5', 'md5'), ('MD5', 'md5'), ('hash_sha256', 'sha256'),
        ('SHA1 sum', 'sha1'), ('file_xxh64', 'xxh64'), ('xxh128_digest', 'xxh128'),
        ('md5sum', 'md5'),
    ])
    def test_recognised(self, name, expected):
        assert _algo_from_column_name(name) == expected

    @pytest.mark.parametrize('name', ['hash', 'digest', 'checksum', 'sum', 'value', 'md'])
    def test_unnamed_gives_none(self, name):
        assert _algo_from_column_name(name) is None


# ── column sniffing ───────────────────────────────────────────────────────────

class TestFindColumn:
    PATH = ('path', 'file', 'filepath', 'file_path', 'filename',
            'file_name', 'fullpath', 'full_path', 'full_filename', 'full_file_name')

    @pytest.mark.parametrize('name', list(PATH))
    def test_every_path_alias(self, name):
        assert _find_column([name, 'hash'], self.PATH) == name

    @pytest.mark.parametrize('name', ['PATH', 'File', 'Full Path', 'FILE_NAME'])
    def test_case_and_space_insensitive(self, name):
        assert _find_column([name], self.PATH) == name

    def test_first_alias_wins_on_ties(self):
        """Alias order encodes preference; a file with both must resolve deterministically."""
        assert _find_column(['file', 'path'], self.PATH) == 'path'

    def test_decorated_names_matched_by_token(self):
        assert _find_column(['the_file_col'], ('file',)) == 'the_file_col'

    def test_no_match_returns_none(self):
        assert _find_column(['alpha', 'beta'], self.PATH) is None

    def test_partial_word_is_not_a_match(self):
        """'profile' contains 'file' as a substring but not as a token."""
        assert _find_column(['profile'], ('file',)) is None


# ── mtime unit inference ──────────────────────────────────────────────────────

class TestMtimeScale:
    @pytest.mark.parametrize('values, expected', [
        (['1700000000.5'],          1_000_000_000),   # seconds
        (['1700000000000'],         1_000_000),       # milliseconds
        (['1700000000000000'],      1_000),           # microseconds
        (['1700000000000000000'],   1),               # nanoseconds
    ])
    def test_inferred_from_magnitude(self, values, expected):
        assert _mtime_to_ns_scale(values) == expected

    def test_empty_defaults_to_seconds(self):
        assert _mtime_to_ns_scale([]) == 1_000_000_000

    def test_nones_and_junk_are_skipped(self):
        assert _mtime_to_ns_scale([None, 'abc', '', '1700000000.0']) == 1_000_000_000

    def test_uses_the_median_not_an_outlier(self):
        vals = ['1700000000.0'] * 10 + ['1700000000000000000']
        assert _mtime_to_ns_scale(vals) == 1_000_000_000


class TestMtimeDecimals:
    @pytest.mark.parametrize('values, expected', [
        (['1700000000'],       0),
        (['1700000000.5'],     1),
        (['1700000000.123'],   3),
        (['1700000000.123456789'], 9),
        (['1700000000.1', '1700000000.123'], 3),      # widest wins
    ])
    def test_widest_fraction(self, values, expected):
        assert _mtime_decimals(values) == expected

    def test_caps_at_nanosecond_precision(self):
        assert _mtime_decimals(['1.1234567890123']) == 9

    def test_empty_is_zero(self):
        assert _mtime_decimals([]) == 0


class TestToNs:
    @pytest.mark.parametrize('value, scale, expected', [
        ('5',       1_000_000_000, 5_000_000_000),
        ('5.5',     1_000_000_000, 5_500_000_000),
        ('5.123456789', 1_000_000_000, 5_123_456_789),
        ('5000',    1_000_000,     5_000_000_000),
        ('5000000000', 1,          5_000_000_000),
        ('0',       1_000_000_000, 0),
    ])
    def test_converts(self, value, scale, expected):
        assert _to_ns(value, scale) == expected

    def test_negative(self):
        assert _to_ns('-5.5', 1_000_000_000) == -5_500_000_000

    def test_leading_plus(self):
        assert _to_ns('+5', 1_000_000_000) == 5_000_000_000

    @pytest.mark.parametrize('value', [None, '', '   ', 'abc', '1.2.3', '1e9', 'NaN'])
    def test_unparseable_is_none(self, value):
        assert _to_ns(value, 1_000_000_000) is None

    def test_integer_path_avoids_float_rounding(self):
        """A float round-trip loses the last digits of a nanosecond timestamp."""
        assert _to_ns('1700000000.123456789', 1_000_000_000) == 1_700_000_000_123_456_789


class TestNormaliseDigest:
    def test_lowercases(self):
        assert _normalise_digest('ABCDEF01') == 'abcdef01'

    def test_strips_whitespace(self):
        assert _normalise_digest('  abcdef01  ') == 'abcdef01'

    @pytest.mark.parametrize('raw', [None, '', 'not-hex', 'abcdefg1', 'abc def'])
    def test_rejects_non_hex(self, raw):
        assert _normalise_digest(raw) is None

    def test_uppercase_cache_still_matches_hexdigest_output(self, tmp_path):
        """md5sum emits uppercase; hexdigest() emits lowercase.  They must agree."""
        f = tmp_path / 'f.bin'
        f.write_bytes(b'payload')
        digest = hash_file(f, 'md5')
        st = f.stat()
        cache_path = write_csv(tmp_path / 'c.csv', ('file', 'md5', 'size_bytes', 'mtime_ns'),
                               [(str(f), digest.upper(), st.st_size, st.st_mtime_ns)])
        cache = HashCache(cache_path)
        assert cache.get(f, st.st_size, st.st_mtime_ns) == digest


class TestMergeOverflow:
    def test_rejoins_trailing_fragments(self):
        assert _merge_overflow(['h', '10', 'a', 'b', 'c'], 3, 2, ';') == ['h', '10', 'a;b;c']

    def test_none_when_path_is_not_last(self):
        assert _merge_overflow(['a', 'b', 'c', 'd'], 3, 0, ';') is None

    def test_none_when_field_count_is_correct(self):
        assert _merge_overflow(['a', 'b', 'c'], 3, 2, ';') is None

    def test_none_when_too_few_fields(self):
        assert _merge_overflow(['a', 'b'], 3, 2, ';') is None


# ── in-band sentinels ─────────────────────────────────────────────────────────

class TestDigestProblem:
    def test_real_digest_is_fine(self):
        assert _digest_problem('deadbeef') is None

    def test_missing(self):
        assert _digest_problem(None) == 'hash missing'

    def test_cancelled(self):
        assert _digest_problem(CANCELLED) == 'cancelled'

    def test_error_carries_the_message(self):
        assert _digest_problem(f'{ERR_PREFIX}Permission denied') == 'Permission denied'

    def test_unknown_nul_prefixed_value(self):
        assert _digest_problem('\x00something else') == 'unknown hashing failure'


class TestHashAndUpdateSentinels:
    def _pair(self, tmp_path, left_bytes: bytes, right_bytes: bytes):
        ld, rd = tmp_path / 'l', tmp_path / 'r'
        ld.mkdir(); rd.mkdir()
        lp, rp = ld / 'f.bin', rd / 'f.bin'
        lp.write_bytes(left_bytes); rp.write_bytes(right_bytes)
        lst, rst = lp.stat(), rp.stat()
        lf = ScannedFile(lp, lst.st_size, lst.st_mtime, lst.st_mtime_ns)
        rf = ScannedFile(rp, rst.st_size, rst.st_mtime, rst.st_mtime_ns)
        entry = FileEntry.from_scan('f.bin', FileStatus.ERROR, lf, rf)
        return {'f.bin': entry}, [(Side.LEFT, 'f.bin', lf), (Side.RIGHT, 'f.bin', rf)]

    def test_equal_content_becomes_identical(self, tmp_path):
        entries, to_hash = self._pair(tmp_path, b'same', b'same')
        _hash_and_update(entries, to_hash, 'md5', 2, 1 << 20, None, None)
        assert entries['f.bin'].status is FileStatus.IDENTICAL
        assert entries['f.bin'].error is None

    def test_different_content_becomes_different(self, tmp_path):
        entries, to_hash = self._pair(tmp_path, b'aaaa', b'bbbb')
        _hash_and_update(entries, to_hash, 'md5', 2, 1 << 20, None, None)
        assert entries['f.bin'].status is FileStatus.DIFFERENT

    def test_cancellation_is_an_error_not_a_match(self, tmp_path):
        """Two CANCELLED sentinels are equal strings — they must not read as IDENTICAL."""
        import threading
        entries, to_hash = self._pair(tmp_path, b'same', b'same')
        cancelled = threading.Event(); cancelled.set()
        _hash_and_update(entries, to_hash, 'md5', 2, 1 << 20, None, None, cancel=cancelled)
        assert entries['f.bin'].status is FileStatus.ERROR
        assert entries['f.bin'].error == 'cancelled'

    def test_unreadable_side_is_an_error(self, tmp_path):
        entries, to_hash = self._pair(tmp_path, b'same', b'same')
        to_hash[1][2].path.unlink()                       # right side vanishes mid-run
        _hash_and_update(entries, to_hash, 'md5', 2, 1 << 20, None, None)
        assert entries['f.bin'].status is FileStatus.ERROR


# ── cache loading: shape and errors ───────────────────────────────────────────

class TestCacheLoadingErrors:
    def test_empty_file_rejected(self, tmp_path):
        p = write_raw(tmp_path / 'c.csv', '')
        with pytest.raises(CacheFormatError, match='empty file'):
            HashCache(p)

    def test_missing_size_column_rejected(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash'), [('/a', 'ab')])
        with pytest.raises(CacheFormatError, match='size column'):
            HashCache(p)

    def test_missing_hash_column_rejected(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'size_bytes'), [('/a', '1')])
        with pytest.raises(CacheFormatError, match='path and a hash'):
            HashCache(p)

    def test_missing_path_column_rejected(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('hash', 'size_bytes'), [('ab', '1')])
        with pytest.raises(CacheFormatError, match='path and a hash'):
            HashCache(p)

    def test_bom_is_tolerated(self, tmp_path):
        """Excel and some Windows tools prefix a BOM; the first column name must survive."""
        p = tmp_path / 'c.csv'
        p.write_bytes('\ufefffile;hash;size_bytes;mtime\n/a;abcd;1;1700000000.0\n'.encode('utf-8'))
        assert len(HashCache(p)) == 1

    def test_mtime_column_is_required(self, tmp_path):
        """Path + size alone would reuse a stale digest for a file edited in place."""
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes'), [('/a', 'abcd', '1')])
        with pytest.raises(CacheFormatError, match='modification-time'):
            HashCache(p)

    def test_missing_mtime_is_refused_before_any_row_is_read(self, tmp_path):
        """The refusal comes from the header — a huge cache is not parsed first."""
        p = write_raw(tmp_path / 'c.csv', 'file;hash;size_bytes\n' + 'garbage\n' * 5)
        with pytest.raises(CacheFormatError, match='modification-time'):
            HashCache(p)


class TestCacheRowFiltering:
    def test_bad_rows_are_counted_not_fatal(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime'), [
            ('/good', 'abcdef01', '10', '1700000000.0'),
            ('',      'abcdef01', '10', '1700000000.0'),     # no path
            ('/x',    'not-hex',  '10', '1700000000.0'),     # bad digest
            ('/y',    'abcdef01', 'ten', '1700000000.0'),    # bad size
            ('/z',    'abcdef01', '10', 'yesterday'),        # bad mtime
        ])
        cache = HashCache(p)
        assert len(cache) == 1
        assert cache.n_bad_rows == 4

    def test_clean_cache_reports_no_bad_rows(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime'),
                      [('/a', 'abcdef01', '10', '1700000000.0')])
        assert HashCache(p).n_bad_rows == 0


class TestRaggedRepair:
    def test_repaired_when_path_is_last(self, tmp_path):
        """An unquoted separator inside a trailing path column is recoverable."""
        p = write_raw(tmp_path / 'c.csv',
                      'hash;size_bytes;mtime;file\n'
                      'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa;10;1700000000.0;/data/clean.txt\n'
                      'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb;20;1700000000.0;/data/we;ird.txt\n')
        cache = HashCache(p)
        assert len(cache) == 2
        assert cache.get(Path('/data/we;ird.txt'), 20, 1_700_000_000_000_000_000) is not None

    def test_dropped_when_path_is_first(self, tmp_path):
        """With the path first every later column shifts — the digest cannot be trusted."""
        p = write_raw(tmp_path / 'c.csv',
                      'file;hash;size_bytes;mtime\n'
                      '/data/clean.txt;aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa;10;1700000000.0\n'
                      '/data/we;ird.txt;bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb;20;1700000000.0\n')
        cache = HashCache(p)
        assert len(cache) == 1
        assert cache.n_bad_rows >= 1

    def test_repair_rejects_rows_whose_digest_width_is_wrong(self, tmp_path):
        """A stray separator in an earlier column shifts a fragment into the hash field."""
        p = write_raw(tmp_path / 'c.csv',
                      'hash;size_bytes;mtime;file\n'
                      'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa;10;1700000000.0;/a.txt\n'
                      'short;10;1700000000.0;/b;c.txt\n')
        cache = HashCache(p)
        assert len(cache) == 1


# ── lookup semantics ──────────────────────────────────────────────────────────

class TestMtimeTolerance:
    def _cache(self, tmp_path, mtime_text: str) -> HashCache:
        return HashCache(write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime'),
                                   [('/f.bin', 'abcdef01', '10', mtime_text)]))

    def test_exact_match(self, tmp_path):
        cache = self._cache(tmp_path, '1700000000.0')
        assert cache.get(Path('/f.bin'), 10, 1_700_000_000_000_000_000) == 'abcdef01'

    def test_within_one_quantum_of_a_tenth(self, tmp_path):
        """A column with one decimal can only discriminate to 0.1 s."""
        cache = self._cache(tmp_path, '1700000000.0')
        assert cache.get(Path('/f.bin'), 10, 1_700_000_000_050_000_000) == 'abcdef01'

    def test_outside_the_quantum_misses(self, tmp_path):
        cache = self._cache(tmp_path, '1700000000.0')
        assert cache.get(Path('/f.bin'), 10, 1_700_000_002_000_000_000) is None

    def test_whole_seconds_give_a_one_second_window(self, tmp_path):
        cache = self._cache(tmp_path, '1700000000')
        assert cache.get(Path('/f.bin'), 10, 1_700_000_000_900_000_000) == 'abcdef01'
        assert cache.get(Path('/f.bin'), 10, 1_700_000_003_000_000_000) is None

    def test_tolerance_is_two_sided(self, tmp_path):
        """A foreign producer may round where we truncate."""
        cache = self._cache(tmp_path, '1700000000.0')
        assert cache.get(Path('/f.bin'), 10, 1_699_999_999_950_000_000) == 'abcdef01'

    def test_size_mismatch_always_misses(self, tmp_path):
        cache = self._cache(tmp_path, '1700000000.0')
        assert cache.get(Path('/f.bin'), 999, 1_700_000_000_000_000_000) is None


class TestCacheRoot:
    def test_relative_cache_paths_resolved_against_root(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                      [('photos/a.jpg', 'abcdef01', '10', '1700000000000000000')])
        cache = HashCache(p, cache_root=Path('/mnt/nas'))
        assert cache.get(Path('/mnt/nas/photos/a.jpg'), 10, 1_700_000_000_000_000_000) == 'abcdef01'

    def test_absolute_cache_paths_still_match_directly(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                      [('/mnt/nas/photos/a.jpg', 'abcdef01', '10', '1700000000000000000')])
        cache = HashCache(p, cache_root=Path('/mnt/nas'))
        assert cache.get(Path('/mnt/nas/photos/a.jpg'), 10, 1_700_000_000_000_000_000) == 'abcdef01'

    def test_root_is_not_applied_twice(self, tmp_path):
        """Rewriting rows at load time once produced /mnt/nas/mnt/nas/… — do it at lookup."""
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                      [('photos/a.jpg', 'abcdef01', '10', '1700000000000000000')])
        cache = HashCache(p, cache_root=Path('/mnt/nas'))
        assert cache.get(Path('/mnt/nas/mnt/nas/photos/a.jpg'), 10, 1_700_000_000_000_000_000) is None

    def test_path_outside_root_is_looked_up_verbatim(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                      [('/elsewhere/b.jpg', 'abcdef01', '10', '1700000000000000000')])
        cache = HashCache(p, cache_root=Path('/mnt/nas'))
        assert cache.get(Path('/elsewhere/b.jpg'), 10, 1_700_000_000_000_000_000) == 'abcdef01'


class TestCacheStats:
    def test_hits_and_misses_counted(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                      [('/a', 'abcdef01', '1', '1700000000000000000')])
        cache = HashCache(p)
        cache.get(Path('/a'), 1, 1_700_000_000_000_000_000)
        cache.get(Path('/b'), 1, 1_700_000_000_000_000_000)
        assert (cache.hits, cache.misses) == (1, 1)

    def test_empty_cache_is_still_truthy(self, tmp_path):
        """`if cache:` must not silently disable an empty-but-valid cache."""
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime'), [])
        cache = HashCache(p)
        assert len(cache) == 0 and bool(cache) is True


# ── algorithm verification ────────────────────────────────────────────────────

@pytest.fixture
def hashed_tree(tmp_path):
    """Real files plus a factory that writes a cache describing them."""
    d = tmp_path / 'tree'
    d.mkdir()
    paths = []
    for i in range(4):
        p = d / f'f{i}.bin'
        p.write_bytes(f'payload number {i}'.encode() * 8)
        paths.append(p)

    def make_cache(algo: str, *, name='cache.csv', hash_col: str | None = None,
                   root: Path | None = None) -> Path:
        rows = []
        for p in paths:
            st = p.stat()
            key = str(p.relative_to(root)) if root else str(p)
            rows.append((key, hash_file(p, algo), st.st_size, st.st_mtime_ns))
        cols = ('file', hash_col or 'hash', 'size_bytes', 'mtime_ns')
        return write_csv(tmp_path / name, cols, rows)

    return d, paths, make_cache


class TestCheckAlgo:
    def test_confirmed_when_digests_reproduce(self, hashed_tree):
        _, _, make_cache = hashed_tree
        chk = HashCache(make_cache('md5')).check_algo('md5')
        assert chk.status == 'confirmed' and chk.algo == 'md5'

    def test_mismatch_names_the_real_algorithm(self, hashed_tree):
        _, _, make_cache = hashed_tree
        chk = HashCache(make_cache('sha256')).check_algo('md5')
        assert chk.status == 'mismatch' and chk.algo == 'sha256'

    def test_column_name_disambiguates_equal_widths(self, hashed_tree):
        """md5 and xxh128 are both 32 chars — the header settles it without hashing."""
        _, _, make_cache = hashed_tree
        cache = HashCache(make_cache('md5', hash_col='md5'))
        assert cache.check_algo('md5').status == 'confirmed'

    def test_empty_cache_is_unverifiable(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime'), [])
        assert HashCache(p).check_algo('md5').status == 'unverifiable'

    def test_mixed_widths_are_corrupt(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'), [
            ('/a', 'a' * 32, '1', '1700000000000000000'),
            ('/b', 'b' * 64, '1', '1700000000000000000'),
        ])
        assert HashCache(p).check_algo('md5').status == 'corrupt'

    def test_unrecognised_width_is_corrupt(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                      [('/a', 'abcdef', '1', '1700000000000000000')])
        assert HashCache(p).check_algo('md5').status == 'corrupt'

    def test_unreachable_files_fall_back_to_width_when_unambiguous(self, tmp_path):
        """64 hex chars can only be sha256 — no file needed to say so."""
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                      [('/gone/a', 'a' * 64, '10', '1700000000000000000')])
        chk = HashCache(p).check_algo('sha256')
        assert chk.status == 'confirmed' and 'digest width' in chk.detail

    def test_unreachable_files_with_ambiguous_width_are_unverifiable(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                      [('/gone/a', 'a' * 32, '10', '1700000000000000000')])
        assert HashCache(p).check_algo('md5').status == 'unverifiable'

    def test_relative_paths_without_root_hint_at_cache_root(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                      [('sub/a', 'a' * 32, '10', '1700000000000000000')])
        assert '--cache-root' in HashCache(p).check_algo('md5').detail

    def test_stale_digests_are_a_mismatch_with_no_algorithm(self, hashed_tree):
        """Right width, right files, wrong content — nothing reproduces."""
        d, paths, _ = hashed_tree
        rows = [(str(p), 'f' * 32, p.stat().st_size, p.stat().st_mtime_ns) for p in paths]
        cache_path = write_csv(d.parent / 'stale.csv',
                               ('file', 'hash', 'size_bytes', 'mtime_ns'), rows)
        chk = HashCache(cache_path).check_algo('md5')
        assert chk.status == 'mismatch' and chk.algo is None

    def test_changed_files_are_skipped_not_treated_as_evidence(self, hashed_tree):
        """A file edited since caching proves nothing about the algorithm."""
        d, paths, make_cache = hashed_tree
        cache_path = make_cache('md5')
        for p in paths:
            p.write_bytes(b'rewritten with a different length entirely')
        assert HashCache(cache_path).check_algo('md5').status != 'confirmed'


class _StubCache:
    """Minimal stand-in so the decision matrix can be tested without files."""
    def __init__(self, check: AlgoCheck):
        self._check = check

    def check_algo(self, algo, **kw) -> AlgoCheck:
        return self._check


class TestResolveCacheAlgo:
    def test_no_cache_passes_through(self):
        assert resolve_cache_algo(None, 'md5', explicit=False, asserted=None) == ('md5', None)

    def test_assertion_skips_verification(self):
        stub = _StubCache(AlgoCheck('corrupt', None, 'would have failed'))
        assert resolve_cache_algo(stub, 'md5', explicit=False, asserted='md5') == ('md5', None)

    def test_confirmed_returns_unchanged(self):
        stub = _StubCache(AlgoCheck('confirmed', 'md5', '5/5 verified'))
        assert resolve_cache_algo(stub, 'md5', explicit=True, asserted=None) == ('md5', None)

    def test_corrupt_always_aborts(self):
        stub = _StubCache(AlgoCheck('corrupt', None, 'mixed widths'))
        with pytest.raises(CacheAlgoError, match='unusable'):
            resolve_cache_algo(stub, 'md5', explicit=False, asserted=None)

    def test_mismatch_adopts_when_hash_was_not_explicit(self):
        stub = _StubCache(AlgoCheck('mismatch', 'sha256', '3/3 reproduce under sha256'))
        algo, warning = resolve_cache_algo(stub, 'md5', explicit=False, asserted=None)
        assert algo == 'sha256' and 'sha256' in warning

    def test_mismatch_aborts_when_hash_was_explicit(self):
        """The user asked for md5; silently switching would answer a different question."""
        stub = _StubCache(AlgoCheck('mismatch', 'sha256', 'detail'))
        with pytest.raises(CacheAlgoError, match='-H sha256'):
            resolve_cache_algo(stub, 'md5', explicit=True, asserted=None)

    def test_mismatch_with_unknown_algo_always_aborts(self):
        stub = _StubCache(AlgoCheck('mismatch', None, 'nothing reproduced'))
        with pytest.raises(CacheAlgoError, match='rebuild'):
            resolve_cache_algo(stub, 'md5', explicit=False, asserted=None)

    def test_unverifiable_trusts_an_explicit_hash(self):
        stub = _StubCache(AlgoCheck('unverifiable', None, 'no file reachable'))
        algo, warning = resolve_cache_algo(stub, 'md5', explicit=True, asserted=None)
        assert algo == 'md5' and 'could not verify' in warning

    def test_unverifiable_aborts_without_an_explicit_hash(self):
        stub = _StubCache(AlgoCheck('unverifiable', None, 'no file reachable'))
        with pytest.raises(CacheAlgoError, match='--cache-algo'):
            resolve_cache_algo(stub, 'md5', explicit=False, asserted=None)

    def test_errors_are_dirrift_errors(self):
        """cli.main catches DirriftError; a bare Exception would escape as a traceback."""
        stub = _StubCache(AlgoCheck('corrupt', None, 'x'))
        with pytest.raises(DirriftError):
            resolve_cache_algo(stub, 'md5', explicit=False, asserted=None)


# ── write-back ────────────────────────────────────────────────────────────────

class TestWriteCacheCsv:
    def test_writes_header_and_rows(self, tmp_path):
        out = tmp_path / 'c.csv'
        n = write_cache_csv(out, ('a', 'b'), [('1', '2'), ('3', '4')], ';')
        assert n == 2
        assert out.read_text(encoding='utf-8').splitlines() == ['a;b', '1;2', '3;4']

    def test_quotes_hostile_paths(self, tmp_path):
        """A path containing the separator must round-trip through csv.reader."""
        out = tmp_path / 'c.csv'
        write_cache_csv(out, ('file', 'hash'), [('/we;ird/na"me.txt', 'abcd')], ';')
        with open(out, newline='', encoding='utf-8') as fh:
            rows = list(csv.reader(fh, delimiter=';'))
        assert rows[1][0] == '/we;ird/na"me.txt'

    def test_no_temp_file_left_behind(self, tmp_path):
        out = tmp_path / 'c.csv'
        write_cache_csv(out, ('a',), [('1',)], ';')
        assert not (tmp_path / 'c.csv.dirrift_tmp').exists()

    def test_previous_cache_survives_a_failed_write(self, tmp_path, monkeypatch):
        """Atomic replace: an interrupted run must not truncate a good cache."""
        out = tmp_path / 'c.csv'
        write_cache_csv(out, ('a',), [('original',)], ';')

        def _boom(*a, **k):
            raise OSError('disk full')

        monkeypatch.setattr('dirrift.hashing._dump_rows', _boom)
        with pytest.raises(OSError):
            write_cache_csv(out, ('a',), [('new',)], ';')
        assert 'original' in out.read_text(encoding='utf-8')


class TestAppendCacheCsv:
    def test_appends_without_a_second_header(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('a', 'b'), [('1', '2')])
        append_cache_csv(p, ('a', 'b'), [('3', '4')], ';')
        assert p.read_text(encoding='utf-8').splitlines() == ['a;b', '1;2', '3;4']

    def test_writes_a_header_into_an_empty_file(self, tmp_path):
        p = tmp_path / 'c.csv'
        p.touch()
        append_cache_csv(p, ('a', 'b'), [('1', '2')], ';')
        assert p.read_text(encoding='utf-8').splitlines() == ['a;b', '1;2']

    def test_repairs_a_missing_trailing_newline(self, tmp_path):
        """Otherwise our first row is glued onto their last, destroying both."""
        p = write_raw(tmp_path / 'c.csv', 'a;b\n1;2')          # no final newline
        append_cache_csv(p, ('a', 'b'), [('3', '4')], ';')
        assert p.read_text(encoding='utf-8').splitlines() == ['a;b', '1;2', '3;4']

    def test_returns_the_row_count(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('a',), [('1',)])
        assert append_cache_csv(p, ('a',), [('2',), ('3',)], ';') == 2


class TestSaveUpdates:
    def _writable(self, tmp_path) -> tuple[HashCache, Path]:
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'), [])
        return HashCache(p, writable=True), p

    def test_records_then_appends(self, tmp_path):
        cache, p = self._writable(tmp_path)
        cache.record(Path('/new.txt'), 'abcdef01', 100, 1_700_000_000_000_000_000)
        assert cache.save_updates(p) == 1
        assert 'abcdef01' in p.read_text(encoding='utf-8')

    def test_recorded_digest_is_immediately_visible(self, tmp_path):
        """The second side of a pair must hit the digest the first side just computed."""
        cache, _ = self._writable(tmp_path)
        cache.record(Path('/new.txt'), 'abcdef01', 100, 1_700_000_000_000_000_000)
        assert cache.get(Path('/new.txt'), 100, 1_700_000_000_000_000_000) == 'abcdef01'

    def test_nothing_pending_writes_nothing(self, tmp_path):
        cache, p = self._writable(tmp_path)
        assert cache.save_updates(p) == 0

    def test_queue_is_drained(self, tmp_path):
        cache, p = self._writable(tmp_path)
        cache.record(Path('/a'), 'abcdef01', 1, 1_700_000_000_000_000_000)
        cache.save_updates(p)
        assert cache.save_updates(p) == 0

    def test_read_only_cache_records_nothing(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'), [])
        cache = HashCache(p, writable=False)
        cache.record(Path('/a'), 'abcdef01', 1, 1_700_000_000_000_000_000)
        assert cache.save_updates(p) == 0

    def test_concurrent_records_are_all_kept(self, tmp_path):
        import threading
        cache, p = self._writable(tmp_path)
        threads = [threading.Thread(target=cache.record,
                                    args=(Path(f'/f{i}'), f'{i:08x}', i + 1,
                                          1_700_000_000_000_000_000 + i))
                   for i in range(64)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert cache.save_updates(p) == 64

    def test_integrity_baseline_is_refreshed_after_writing(self, tmp_path):
        """Our own append must not later be reported as external tampering."""
        cache, p = self._writable(tmp_path)
        cache.record(Path('/a'), 'abcdef01', 1, 1_700_000_000_000_000_000)
        cache.save_updates(p)
        assert cache.verify_integrity() is None


class TestWriteAll:
    def test_emits_every_known_digest(self, tmp_path):
        src = write_csv(tmp_path / 'in.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'), [
            ('/a', 'a' * 32, '1', '1700000000000000000'),
            ('/b', 'b' * 32, '2', '1700000000000000000'),
        ])
        cache = HashCache(src, writable=True)
        out = tmp_path / 'out.csv'
        assert cache.write_all(out, 'md5') == 2

    def test_header_names_the_algorithm(self, tmp_path):
        src = write_csv(tmp_path / 'in.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                        [('/a', 'a' * 64, '1', '1700000000000000000')])
        out = tmp_path / 'out.csv'
        HashCache(src, writable=True).write_all(out, 'sha256')
        assert out.read_text(encoding='utf-8').splitlines()[0] == ';'.join(cache_columns('sha256'))

    def test_foreign_columns_are_dropped(self, tmp_path):
        """A full rewrite emits dirrift's four columns only — documented behaviour."""
        src = write_csv(tmp_path / 'in.csv',
                        ('file', 'hash', 'size_bytes', 'mtime_ns', 'owner', 'atime'),
                        [('/a', 'a' * 32, '1', '1700000000000000000', 'root', '123')])
        out = tmp_path / 'out.csv'
        HashCache(src, writable=True).write_all(out, 'md5')
        assert 'owner' not in out.read_text(encoding='utf-8')

    def test_includes_freshly_recorded_digests(self, tmp_path):
        src = write_csv(tmp_path / 'in.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                        [('/a', 'a' * 32, '1', '1700000000000000000')])
        cache = HashCache(src, writable=True)
        cache.record(Path('/b'), 'b' * 32, 2, 1_700_000_000_000_000_000)
        out = tmp_path / 'out.csv'
        assert cache.write_all(out, 'md5') == 2

    def test_result_is_loadable(self, tmp_path):
        """Round-trip: what we write must be what we can read."""
        src = write_csv(tmp_path / 'in.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                        [('/a', 'a' * 32, '10', '1700000000000000000')])
        out = tmp_path / 'out.csv'
        HashCache(src).write_all(out, 'md5')
        assert HashCache(out).get(Path('/a'), 10, 1_700_000_000_000_000_000) == 'a' * 32


class TestVerifyIntegrity:
    def test_untouched_is_clean(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                      [('/a', 'a' * 32, '1', '1700000000000000000')])
        assert HashCache(p).verify_integrity() is None

    def test_size_change_detected(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'),
                      [('/a', 'a' * 32, '1', '1700000000000000000')])
        cache = HashCache(p)
        with open(p, 'a', encoding='utf-8') as fh:
            fh.write('/b;' + 'b' * 32 + ';2;1700000000000000000\n')
        assert 'size changed' in cache.verify_integrity()

    def test_deleted_file_is_not_an_error(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'), [])
        cache = HashCache(p)
        p.unlink()
        assert cache.verify_integrity() is None


class TestLoadCacheHelper:
    def test_none_path_returns_none(self):
        assert load_cache(None, ';') is None

    def test_missing_file_raises_a_dirrift_error(self, tmp_path):
        with pytest.raises(CacheFormatError, match='not found'):
            load_cache(tmp_path / 'nope.csv', ';')

    def test_writable_flag_is_honoured(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', ('file', 'hash', 'size_bytes', 'mtime_ns'), [])
        cache = load_cache(p, ';', writable=True)
        cache.record(Path('/a'), 'abcdef01', 1, 1_700_000_000_000_000_000)
        assert cache.save_updates(p) == 1


def test_schema_detects_split_share_path_columns():
    schema = CacheSchema.sniff(['FS_name', 'hash', 'size_bytes', 'file'], source=Path('x'))
    assert schema.col_path == 'file'          # no HashCache, no CSV, no disk


@pytest.mark.parametrize(
    ('offset_ns', 'expected'),
    [
        (50_000_000, True),    # +50 ms
        (-50_000_000, True),   # -50 ms
        (101_000_000, False),  # +101 ms
        (-101_000_000, False), # -101 ms
    ],
)
def test_mtime_codec_two_sided_tolerance(offset_ns, expected):
    codec = MtimeCodec.from_samples(['1700000000.0', '1700000001.0'])
    cached_ns = 1_700_000_000_000_000_000

    assert codec.matches(cached_ns + offset_ns, cached_ns) is expected


@pytest.mark.parametrize(
    ('columns', 'raw_row'),
    [
        pytest.param(
            ('path', 'hash', 'size', 'owner'),
            'p;deadbeef;1;alice;extra',
            id='path-is-first',
        ),
        pytest.param(
            ('hash', 'path', 'size', 'owner'),
            'deadbeef;p;1;alice;extra',
            id='path-is-middle',
        ),
        pytest.param(
            ('hash', 'size', 'path', 'owner'),
            'deadbeef;1;p;alice;extra',
            id='path-is-penultimate',
        ),
    ],
)
def test_ragged_repairer_rejects_wrong_column_split(columns, raw_row):
    schema = CacheSchema(columns, 'path', 'hash', 'size', None, None)

    files: list[str] = []
    hashes: list[str] = []
    sizes: list[str] = []
    mtimes: list[str] = []

    n_ok, n_dropped = RaggedRowRepairer(schema).repair([raw_row], ';', files, hashes, sizes, mtimes)

    assert n_ok == 0
    assert n_dropped == 1
    assert files == []
    assert hashes == []
    assert sizes == []
    assert mtimes == []


def test_ragged_repairer_merges_overflow_into_final_path_column():
    schema = CacheSchema(('hash', 'size', 'path'), 'path', 'hash', 'size', None, None)

    files: list[str] = []
    hashes: list[str] = []
    sizes: list[str] = []
    mtimes: list[str] = []

    n_ok, n_dropped = RaggedRowRepairer(schema).repair(['deadbeef;1;directory;name.txt'], ';',
                                                       files, hashes, sizes, mtimes)

    assert n_ok == 1
    assert n_dropped == 0
    assert files == ['directory;name.txt']
    assert hashes == ['deadbeef']
    assert sizes == ['1']
    assert mtimes == [None]


# ── names that are not valid UTF-8 ───────────────────────────────────────────

def _latin1_named_file(directory: Path, content: bytes = b'same') -> Path:
    """A file whose name is latin-1 bytes, as an old Samba or Windows share leaves them."""
    directory.mkdir(parents=True, exist_ok=True)
    raw = os.path.join(os.fsencode(directory), b'caf\xe9.txt')
    with open(raw, 'wb') as fh:
        fh.write(content)
    return Path(os.fsdecode(raw))


class TestNonUtf8Names:
    def test_full_write_skips_the_row_and_keeps_the_others(self, tmp_path):
        out = tmp_path / 'c.csv'
        bad = os.fsdecode(b'/data/caf\xe9.txt')
        n = write_cache_csv(out, cache_columns('md5'), [(bad, 'a' * 32, 1, 1), ('/data/ok.txt', 'b' * 32, 1, 1)], ';')
        assert n == 1
        assert out.read_text(encoding='utf-8').splitlines()[1:] == [f'/data/ok.txt;{"b" * 32};1;1']

    def test_append_skips_the_row_and_keeps_the_others(self, tmp_path):
        p = write_csv(tmp_path / 'c.csv', cache_columns('md5'), [])
        cache = HashCache(p, writable=True)
        cache.record(Path(os.fsdecode(b'/data/caf\xe9.txt')), 'a' * 32, 1, 1_700_000_000_000_000_000)
        cache.record(Path('/data/ok.txt'), 'b' * 32, 1, 1_700_000_000_000_000_000)
        assert cache.save_updates(p) == 1
        assert HashCache(p).get(Path('/data/ok.txt'), 1, 1_700_000_000_000_000_000) == 'b' * 32

    def test_make_cache_survives_a_latin1_name(self, tmp_path, capsys):
        """One such name used to abort --make-cache after hashing everything, writing nothing."""
        from dirrift.scanner import generate_cache
        src = tmp_path / 'src'
        _latin1_named_file(src)
        (src / 'ok.txt').write_bytes(b'fine')
        out = tmp_path / 'cache.csv'
        generate_cache([src], out, 'md5', 2, 1 << 20, ';', False)
        rows = out.read_text(encoding='utf-8').splitlines()
        assert len(rows) == 2 and rows[1].startswith(str(src / 'ok.txt'))
        assert 'not valid UTF-8' in capsys.readouterr().err
