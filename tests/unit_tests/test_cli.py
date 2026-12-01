# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.cli — argument parsing, report formats, exit codes.

``main()`` *returns* an int; only argparse raises ``SystemExit``.  Tests must
not conflate the two: a return of 2 is a handled error, a ``SystemExit`` is a
usage error caught before any work started.
"""
from __future__ import annotations

import csv
import os
import io
import json
import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dirrift.cli import main, parse_args, report
from dirrift.hashing import MIN_CHUNK
from dirrift.model import (DEFAULT_HASH, FileEntry, FileStatus, SymlinkMode, UNKNOWN_SIZE)
from dirrift.patterns import DEFAULT_EXCLUDES
from dirrift.utils import MIB


def _entry(rel: str, status: FileStatus, *, lsize=100, rsize=100,
           lmtime=1000.0, rmtime=2000.0, error=None) -> FileEntry:
    return FileEntry(rel_path=rel, status=status, error=error,
                     left_path=Path(f'/l/{rel}')  if lsize is not None else None,
                     right_path=Path(f'/r/{rel}') if rsize is not None else None,
                     left_size=lsize, right_size=rsize,
                     left_mtime=lmtime, right_mtime=rmtime)


# ══════════════════════════════════════════════════════════════════════════════
#  parse_args
# ══════════════════════════════════════════════════════════════════════════════

class TestDefaults:
    def test_positional_paths(self, two_dirs):
        left, right = two_dirs
        opts = parse_args([str(left), str(right)])
        assert (opts.left, opts.right) == (left, right)

    @pytest.mark.parametrize('attr, expected', [
        ('hash',           DEFAULT_HASH),
        ('hash_explicit',  False),
        ('cache_algo',     None),
        ('jobs',           0),
        ('chunk_size',     MIB),
        ('cache',          None),
        ('cache_sep',      ';'),
        ('cache_root',     None),
        ('cache_out_path', None),
        ('update_cache',   False),
        ('make_cache',     None),
        ('same_fs',        False),
        ('dry_run',        False),
        ('prune_empty_dirs', False),
        ('show_identical', False),
        ('report',         False),
        ('report_fmt',     'tsv'),
        ('tag_left',       'LEFT'),
        ('tag_right',      'RIGHT'),
        ('no_default_excludes', False),
    ])
    def test_scalar_defaults(self, two_dirs, attr, expected):
        left, right = two_dirs
        assert getattr(parse_args([str(left), str(right)]), attr) == expected

    def test_symlinks_default_is_never(self, two_dirs):
        left, right = two_dirs
        assert parse_args([str(left), str(right)]).symlinks is SymlinkMode.NEVER

    def test_default_excludes_applied(self, two_dirs):
        left, right = two_dirs
        assert parse_args([str(left), str(right)]).patterns_all == DEFAULT_EXCLUDES


class TestHashFlags:
    @pytest.mark.parametrize('algo', ['xxh64', 'xxh128', 'md5', 'sha1', 'sha256'])
    def test_accepts_every_supported_algo(self, two_dirs, algo):
        left, right = two_dirs
        assert parse_args(['-H', algo, str(left), str(right)]).hash == algo

    def test_explicit_hash_sets_the_flag(self, two_dirs):
        """hash_explicit decides whether the cache may override us."""
        left, right = two_dirs
        assert parse_args(['-H', 'md5', str(left), str(right)]).hash_explicit is True

    def test_omitted_hash_is_not_explicit(self, two_dirs):
        left, right = two_dirs
        assert parse_args([str(left), str(right)]).hash_explicit is False

    def test_cache_algo_seeds_hash_when_hash_omitted(self, two_dirs, tmp_path):
        left, right = two_dirs
        cache = write_cache_stub(tmp_path)
        opts = parse_args(['--cache', str(cache), '--cache-algo', 'sha256', str(left), str(right)])
        assert opts.hash == 'sha256'
        assert opts.hash_explicit is False       # asserted, not chosen

    def test_unknown_algo_rejected(self, two_dirs, silence):
        left, right = two_dirs
        with pytest.raises(SystemExit):
            parse_args(['-H', 'crc32', str(left), str(right)])


class TestJobsAndChunk:
    @pytest.mark.parametrize('flag', ['-j', '--jobs'])
    @pytest.mark.parametrize('n', ['0', '1', '8', '-2', '1024', '-1024'])
    def test_accepted_values(self, two_dirs, flag, n):
        left, right = two_dirs
        assert parse_args([flag, n, str(left), str(right)]).jobs == int(n)

    @pytest.mark.parametrize('n', ['1025', '-1025', '99999'])
    def test_out_of_range_rejected(self, two_dirs, silence, n):
        left, right = two_dirs
        with pytest.raises(SystemExit):
            parse_args(['-j', n, str(left), str(right)])

    def test_chunk_at_minimum_accepted(self, two_dirs):
        left, right = two_dirs
        assert parse_args(['--chunk-size', str(MIN_CHUNK), str(left), str(right)]).chunk_size == MIN_CHUNK

    @pytest.mark.parametrize('n', [0, 1, MIN_CHUNK - 1])
    def test_chunk_below_minimum_rejected(self, two_dirs, silence, n):
        left, right = two_dirs
        with pytest.raises(SystemExit):
            parse_args(['--chunk-size', str(n), str(left), str(right)])


class TestBooleanFlags:
    @pytest.mark.parametrize('flag, attr', [
        ('-n', 'dry_run'), ('--dry-run', 'dry_run'),
        ('-x', 'same_fs'), ('--same-fs', 'same_fs'),
        ('-i', 'show_identical'), ('--show-identical', 'show_identical'),
        ('--report', 'report'),
        ('--prune-empty-dirs', 'prune_empty_dirs'),
        ('--no-default-excludes', 'no_default_excludes'),
    ])
    def test_sets_attribute(self, two_dirs, flag, attr):
        left, right = two_dirs
        assert getattr(parse_args([flag, str(left), str(right)]), attr) is True

    def test_no_default_excludes_empties_the_pattern_list(self, two_dirs):
        left, right = two_dirs
        assert parse_args(['--no-default-excludes', str(left), str(right)]).patterns_all == ()


class TestSymlinkFlags:
    @pytest.mark.parametrize('value, expected', [
        ('never',  SymlinkMode.NEVER),
        ('safe',   SymlinkMode.SAFE),
        ('always', SymlinkMode.ALWAYS),
    ])
    def test_explicit_mode(self, two_dirs, value, expected):
        left, right = two_dirs
        assert parse_args(['--symlinks', value, str(left), str(right)]).symlinks is expected

    @pytest.mark.parametrize('flag', ['-L', '--follow-symlinks'])
    def test_alias_maps_to_always(self, two_dirs, flag):
        left, right = two_dirs
        assert parse_args([flag, str(left), str(right)]).symlinks is SymlinkMode.ALWAYS

    def test_invalid_mode_rejected(self, two_dirs, silence):
        left, right = two_dirs
        with pytest.raises(SystemExit):
            parse_args(['--symlinks', 'maybe', str(left), str(right)])


class TestTags:
    def test_custom_tags(self, two_dirs):
        left, right = two_dirs
        opts = parse_args(['--tag-left', 'laptop', '--tag-right', 'nas', str(left), str(right)])
        assert (opts.tag_left, opts.tag_right) == ('laptop', 'nas')

    @pytest.mark.parametrize('raw, cleaned', [
        ('my tag',   'my-tag'),
        ('a/b',      'a-b'),
        ('x:y',      'x-y'),
        ('..dots..', 'dots'),
        ('///',      'X'),
    ])
    def test_sanitised_for_filenames(self, two_dirs, raw, cleaned):
        left, right = two_dirs
        assert parse_args(['--tag-left', raw, str(left), str(right)]).tag_left == cleaned

    def test_identical_tags_rejected(self, two_dirs, silence):
        left, right = two_dirs
        with pytest.raises(SystemExit):
            parse_args(['--tag-left', 'X', '--tag-right', 'X', str(left), str(right)])

    def test_tags_colliding_after_sanitising_rejected(self, two_dirs, silence):
        """'a/b' and 'a:b' both become 'a-b' — the collision only appears post-clean."""
        left, right = two_dirs
        with pytest.raises(SystemExit):
            parse_args(['--tag-left', 'a/b', '--tag-right', 'a:b', str(left), str(right)])


class TestPatternFlags:
    def test_exclude_appends_after_defaults(self, two_dirs):
        left, right = two_dirs
        opts = parse_args(['--exclude', '*.log', str(left), str(right)])
        assert opts.patterns_all == DEFAULT_EXCLUDES + ('*.log',)

    def test_multiple_excludes_keep_order(self, two_dirs):
        left, right = two_dirs
        opts = parse_args(['--exclude', 'a', '--exclude', 'b', '--no-default-excludes',
                           str(left), str(right)])
        assert opts.patterns_all == ('a', 'b')

    def test_include_becomes_a_negation(self, two_dirs):
        left, right = two_dirs
        opts = parse_args(['--no-default-excludes', '--exclude', '*.log',
                           '--include', 'keep.log', str(left), str(right)])
        assert opts.patterns_all == ('*.log', '!keep.log')

    def test_include_and_exclude_share_one_ordered_list(self, two_dirs):
        """Order is what gives last-match-wins its meaning — it must survive parsing."""
        left, right = two_dirs
        opts = parse_args(['--no-default-excludes', '--include', 'a', '--exclude', 'b',
                           str(left), str(right)])
        assert opts.patterns_all == ('!a', 'b')

    def test_exclude_from_file(self, two_dirs, tmp_path):
        left, right = two_dirs
        f = tmp_path / 'ex.txt'
        f.write_text('*.tmp\n# comment\nbuild/\n', encoding='utf-8')
        opts = parse_args(['--no-default-excludes', '--exclude-from', str(f), str(left), str(right)])
        assert opts.patterns_all == ('*.tmp', 'build/')

    def test_file_patterns_precede_cli_patterns(self, two_dirs, tmp_path):
        left, right = two_dirs
        f = tmp_path / 'ex.txt'
        f.write_text('from-file\n', encoding='utf-8')
        opts = parse_args(['--no-default-excludes', '--exclude-from', str(f),
                           '--exclude', 'from-cli', str(left), str(right)])
        assert opts.patterns_all == ('from-file', 'from-cli')

    def test_missing_exclude_file_rejected(self, two_dirs, tmp_path, silence):
        left, right = two_dirs
        with pytest.raises(SystemExit):
            parse_args(['--exclude-from', str(tmp_path / 'nope.txt'), str(left), str(right)])

    def test_rules_object_is_built(self, two_dirs):
        left, right = two_dirs
        opts = parse_args(['--no-default-excludes', '--exclude', '*.log', str(left), str(right)])
        assert opts.rules.skips('a.log', 'a.log', False) is True


def write_cache_stub(tmp_path: Path, name: str = 'cache.csv') -> Path:
    """A minimal well-formed cache — enough for flags that merely require one."""
    p = tmp_path / name
    p.write_text('file;hash;size_bytes;mtime\n/x.txt;d41d8cd98f00b204e9800998ecf8427e;0;1700000000.0\n',
                 encoding='utf-8')
    return p


class TestCacheFlags:
    def test_cache_path_recorded(self, two_dirs, tmp_path):
        left, right = two_dirs
        cache = write_cache_stub(tmp_path)
        assert parse_args(['--cache', str(cache), str(left), str(right)]).cache == cache

    def test_custom_separator(self, two_dirs, tmp_path):
        left, right = two_dirs
        cache = write_cache_stub(tmp_path)
        opts = parse_args(['--cache', str(cache), '--cache-sep', ',', str(left), str(right)])
        assert opts.cache_sep == ','

    def test_update_cache_defaults_out_path_to_the_cache(self, two_dirs, tmp_path):
        left, right = two_dirs
        cache = write_cache_stub(tmp_path)
        opts = parse_args(['--cache', str(cache), '--update-cache', str(left), str(right)])
        assert opts.cache_out_path == cache

    def test_explicit_out_path_implies_update(self, two_dirs, tmp_path):
        """Naming a destination is intent enough — no need to also pass --update-cache."""
        left, right = two_dirs
        cache, out = write_cache_stub(tmp_path), tmp_path / 'out.csv'
        opts = parse_args(['--cache', str(cache), '--cache-out-path', str(out), str(left), str(right)])
        assert opts.update_cache is True
        assert opts.cache_out_path == out

    def test_out_path_without_cache_rejected(self, two_dirs, tmp_path, silence):
        left, right = two_dirs
        with pytest.raises(SystemExit):
            parse_args(['--cache-out-path', str(tmp_path / 'o.csv'), str(left), str(right)])

    def test_update_without_cache_rejected(self, two_dirs, silence):
        left, right = two_dirs
        with pytest.raises(SystemExit):
            parse_args(['--update-cache', str(left), str(right)])

    def test_update_with_dry_run_rejected(self, two_dirs, tmp_path, silence):
        """--dry-run promises no writes; --update-cache is a write."""
        left, right = two_dirs
        cache = write_cache_stub(tmp_path)
        with pytest.raises(SystemExit):
            parse_args(['--cache', str(cache), '--update-cache', '--dry-run', str(left), str(right)])

    def test_cache_algo_agreeing_with_explicit_hash_is_fine(self, two_dirs, tmp_path):
        left, right = two_dirs
        cache = write_cache_stub(tmp_path)
        opts = parse_args(['--cache', str(cache), '--cache-algo', 'md5', '-H', 'md5',
                           str(left), str(right)])
        assert opts.hash == 'md5'

    def test_cache_algo_contradicting_explicit_hash_rejected(self, two_dirs, tmp_path, silence):
        left, right = two_dirs
        cache = write_cache_stub(tmp_path)
        with pytest.raises(SystemExit):
            parse_args(['--cache', str(cache), '--cache-algo', 'sha256', '-H', 'md5',
                        str(left), str(right)])


class TestPositionalValidation:
    def test_single_dir_without_make_cache_rejected(self, two_dirs, silence):
        left, _ = two_dirs
        with pytest.raises(SystemExit):
            parse_args([str(left)])

    def test_make_cache_accepts_one_dir(self, two_dirs, tmp_path):
        left, _ = two_dirs
        opts = parse_args(['--make-cache', str(tmp_path / 'out.csv'), str(left)])
        assert opts.right is None

    def test_make_cache_accepts_two_dirs(self, two_dirs, tmp_path):
        left, right = two_dirs
        opts = parse_args(['--make-cache', str(tmp_path / 'out.csv'), str(left), str(right)])
        assert opts.right == right


class TestVersion:
    def test_exits_zero(self, silence):
        with pytest.raises(SystemExit) as exc:
            parse_args(['--version'])
        assert exc.value.code == 0


# ══════════════════════════════════════════════════════════════════════════════
#  report
# ══════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def mixed_entries() -> list[FileEntry]:
    return [
        _entry('same.txt',  FileStatus.IDENTICAL),
        _entry('diff.txt',  FileStatus.DIFFERENT, lsize=200, rsize=300),
        _entry('left.txt',  FileStatus.LEFT_ONLY,  rsize=None, rmtime=None),
        _entry('right.txt', FileStatus.RIGHT_ONLY, lsize=None, lmtime=None),
        _entry('bad.txt',   FileStatus.ERROR, error='unreadable'),
    ]


def _rows(entries, fmt) -> list[list[str]]:
    out = io.StringIO()
    report(entries, fmt=fmt, file=out)
    out.seek(0)
    return list(csv.reader(out, delimiter='\t' if fmt == 'tsv' else ','))


class TestReportTabular:
    @pytest.mark.parametrize('fmt', ['tsv', 'csv'])
    def test_header(self, mixed_entries, fmt):
        assert _rows(mixed_entries, fmt)[0] == [
            'status', 'path', 'left_size', 'right_size', 'left_mtime', 'right_mtime', 'note']

    @pytest.mark.parametrize('fmt', ['tsv', 'csv'])
    def test_one_row_per_entry(self, mixed_entries, fmt):
        assert len(_rows(mixed_entries, fmt)) == 1 + len(mixed_entries)

    @pytest.mark.parametrize('status', list(FileStatus))
    def test_every_status_round_trips(self, status):
        assert _rows([_entry('f.txt', status)], 'tsv')[1][0] == status.value

    def test_missing_side_columns_are_empty(self):
        rows = _rows([_entry('l.txt', FileStatus.LEFT_ONLY, rsize=None, rmtime=None)], 'tsv')
        assert rows[1][2] == '100' and rows[1][3] == ''      # left_size kept, right_size blank
        assert rows[1][5] == ''                              # right_mtime blank

    def test_zero_size_is_not_blank(self):
        """0 is a real size — only None and the sentinel become empty."""
        assert _rows([_entry('empty.txt', FileStatus.IDENTICAL, lsize=0, rsize=0)], 'tsv')[1][2] == '0'

    def test_unknown_size_sentinel_is_blank(self):
        rows = _rows([_entry('link', FileStatus.IDENTICAL,
                             lsize=UNKNOWN_SIZE, rsize=UNKNOWN_SIZE)], 'tsv')
        assert rows[1][2] == '' and rows[1][3] == ''

    def test_error_lands_in_the_note_column(self):
        assert _rows([_entry('b.txt', FileStatus.ERROR, error='boom')], 'tsv')[1][6] == 'boom'

    def test_no_error_gives_empty_note(self):
        assert _rows([_entry('a.txt', FileStatus.IDENTICAL)], 'tsv')[1][6] == ''

    @pytest.mark.parametrize('fmt, hostile', [
        ('tsv', 'has\ttab.txt'),
        ('csv', 'has,comma.txt'),
        ('csv', 'has"quote.txt'),
        ('tsv', 'has\nnewline.txt'),
    ])
    def test_separator_in_path_survives_round_trip(self, fmt, hostile):
        """csv.writer quotes; a consumer using csv.reader gets the path back intact."""
        assert _rows([_entry(hostile, FileStatus.IDENTICAL)], fmt)[1][1] == hostile


class TestReportJson:
    def _load(self, entries) -> list[dict]:
        out = io.StringIO()
        report(entries, fmt='json', file=out)
        return json.loads(out.getvalue())

    def test_is_a_list_of_objects(self, mixed_entries):
        data = self._load(mixed_entries)
        assert isinstance(data, list) and len(data) == len(mixed_entries)

    def test_keys(self, mixed_entries):
        assert set(self._load(mixed_entries)[0]) == {
            'status', 'path', 'left_size', 'right_size', 'left_mtime', 'right_mtime', 'note'}

    def test_sizes_are_numbers_not_strings(self):
        rec = self._load([_entry('f.txt', FileStatus.IDENTICAL, lsize=42)])[0]
        assert rec['left_size'] == 42 and isinstance(rec['left_size'], int)

    def test_missing_side_is_null(self):
        rec = self._load([_entry('l.txt', FileStatus.LEFT_ONLY, rsize=None, rmtime=None)])[0]
        assert rec['right_size'] is None and rec['right_mtime'] is None

    def test_unknown_size_sentinel_is_null(self):
        rec = self._load([_entry('link', FileStatus.IDENTICAL, lsize=UNKNOWN_SIZE)])[0]
        assert rec['left_size'] is None

    def test_non_ascii_not_escaped(self):
        out = io.StringIO()
        report([_entry('café/naïve.txt', FileStatus.IDENTICAL)], fmt='json', file=out)
        assert 'café' in out.getvalue()

    def test_output_ends_with_newline(self, mixed_entries):
        out = io.StringIO()
        report(mixed_entries, fmt='json', file=out)
        assert out.getvalue().endswith('\n')

    def test_empty_list(self):
        assert self._load([]) == []


# ══════════════════════════════════════════════════════════════════════════════
#  main — dispatch and exit codes
# ══════════════════════════════════════════════════════════════════════════════

def _tree(root: Path, **files: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        p = root / name.replace('__', '/')
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding='utf-8')
    return root


class TestExitCodes:
    def test_identical_trees_return_0(self, tmp_path, capsys):
        left  = _tree(tmp_path / 'l', f='same', sub__g='also same')
        right = _tree(tmp_path / 'r', f='same', sub__g='also same')
        assert main(['--report', str(left), str(right)]) == 0

    @pytest.mark.parametrize('left_files, right_files', [
        ({'f': 'aaa'},  {'f': 'bbb'}),          # DIFFERENT, same size
        ({'f': 'aaa'},  {'f': 'bbbb'}),         # DIFFERENT, different size
        ({'f': 'only'}, {}),                    # LEFT_ONLY
        ({},            {'f': 'only'}),         # RIGHT_ONLY
    ], ids=['same-size', 'diff-size', 'left-only', 'right-only'])
    def test_any_difference_returns_1(self, tmp_path, capsys, left_files, right_files):
        left  = _tree(tmp_path / 'l', **left_files)
        right = _tree(tmp_path / 'r', **right_files)
        assert main(['--report', str(left), str(right)]) == 1

    def test_two_empty_trees_return_0(self, tmp_path, capsys):
        left, right = _tree(tmp_path / 'l'), _tree(tmp_path / 'r')
        assert main(['--report', str(left), str(right)]) == 0

    @pytest.mark.parametrize('which', ['left', 'right'])
    def test_missing_directory_returns_2(self, tmp_path, capsys, which):
        good = _tree(tmp_path / 'good', f='x')
        gone = tmp_path / 'nope'
        argv = [str(gone), str(good)] if which == 'left' else [str(good), str(gone)]
        assert main(['--report', *argv]) == 2

    def test_file_where_directory_expected_returns_2(self, tmp_path, capsys):
        left = _tree(tmp_path / 'l', f='x')
        not_a_dir = tmp_path / 'file.txt'
        not_a_dir.write_text('x')
        assert main(['--report', str(left), str(not_a_dir)]) == 2

    def test_error_message_goes_to_stderr(self, tmp_path, capsys):
        good = _tree(tmp_path / 'good', f='x')
        main(['--report', str(tmp_path / 'nope'), str(good)])
        assert 'not a directory' in capsys.readouterr().err

    def test_report_goes_to_stdout(self, tmp_path, capsys):
        left  = _tree(tmp_path / 'l', f='x')
        right = _tree(tmp_path / 'r', f='x')
        main(['--report', str(left), str(right)])
        assert capsys.readouterr().out.startswith('status\t')


class TestReportModeAutoDetect:
    def test_non_tty_implies_report(self, tmp_path, capsys):
        """Piping to a file must not try to start a TUI — pytest's stdout is not a tty."""
        left  = _tree(tmp_path / 'l', f='x')
        right = _tree(tmp_path / 'r', f='y')
        assert main([str(left), str(right)]) == 1
        assert 'status' in capsys.readouterr().out


class TestMakeCache:
    def test_returns_0_and_writes_the_file(self, tmp_path, capsys):
        src = _tree(tmp_path / 'src', a='one', b='two')
        out = tmp_path / 'cache.csv'
        assert main(['--make-cache', str(out), str(src)]) == 0
        assert out.exists()

    def test_header_names_the_algorithm(self, tmp_path, capsys):
        """A self-describing cache needs no probing on the next run."""
        src = _tree(tmp_path / 'src', a='one')
        out = tmp_path / 'cache.csv'
        main(['--make-cache', str(out), '-H', 'sha256', str(src)])
        assert out.read_text(encoding='utf-8').splitlines()[0].split(';')[1] == 'sha256'

    def test_one_row_per_regular_file(self, tmp_path, capsys):
        src = _tree(tmp_path / 'src', a='1', b='2', sub__c='3')
        out = tmp_path / 'cache.csv'
        main(['--make-cache', str(out), str(src)])
        assert len(out.read_text(encoding='utf-8').splitlines()) == 1 + 3

    def test_both_dirs_are_hashed(self, tmp_path, capsys):
        a = _tree(tmp_path / 'a', x='1')
        b = _tree(tmp_path / 'b', y='2')
        out = tmp_path / 'cache.csv'
        main(['--make-cache', str(out), str(a), str(b)])
        assert len(out.read_text(encoding='utf-8').splitlines()) == 1 + 2

    def test_missing_dir_returns_2(self, tmp_path, capsys):
        assert main(['--make-cache', str(tmp_path / 'o.csv'), str(tmp_path / 'nope')]) == 2

    def test_excludes_are_honoured(self, tmp_path, capsys):
        src = _tree(tmp_path / 'src', keep='1')
        (src / 'skip.log').write_text('2')
        out = tmp_path / 'cache.csv'
        main(['--make-cache', str(out), '--exclude', '*.log', str(src)])
        assert 'skip.log' not in out.read_text(encoding='utf-8')


class TestCacheIntegration:
    def test_report_with_a_matching_cache(self, tmp_path, capsys):
        left  = _tree(tmp_path / 'l', f='same')
        right = _tree(tmp_path / 'r', f='same')
        cache = tmp_path / 'cache.csv'
        assert main(['--make-cache', str(cache), '-H', 'md5', str(left), str(right)]) == 0
        capsys.readouterr()
        assert main(['--report', '--cache', str(cache), '-H', 'md5', str(left), str(right)]) == 0

    def test_wrong_explicit_algo_against_a_labelled_cache_returns_2(self, tmp_path, capsys):
        """The dangerous case: sha256 digests read as if they were md5."""
        left  = _tree(tmp_path / 'l', f='same')
        right = _tree(tmp_path / 'r', f='same')
        cache = tmp_path / 'cache.csv'
        main(['--make-cache', str(cache), '-H', 'sha256', str(left), str(right)])
        capsys.readouterr()
        assert main(['--report', '--cache', str(cache), '-H', 'md5', str(left), str(right)]) == 2

    def test_algo_adopted_from_cache_when_hash_not_given(self, tmp_path, capsys):
        left  = _tree(tmp_path / 'l', f='same')
        right = _tree(tmp_path / 'r', f='same')
        cache = tmp_path / 'cache.csv'
        main(['--make-cache', str(cache), '-H', 'sha256', str(left), str(right)])
        capsys.readouterr()
        assert main(['--report', '--cache', str(cache), str(left), str(right)]) == 0
        assert 'sha256' in capsys.readouterr().err          # the adoption is announced

    def test_missing_cache_file_returns_2(self, tmp_path, capsys):
        left  = _tree(tmp_path / 'l', f='x')
        right = _tree(tmp_path / 'r', f='x')
        assert main(['--report', '--cache', str(tmp_path / 'nope.csv'), str(left), str(right)]) == 2

    def test_update_cache_appends(self, tmp_path, capsys):
        left  = _tree(tmp_path / 'l', f='same')
        right = _tree(tmp_path / 'r', f='same')
        cache = tmp_path / 'cache.csv'
        cache.write_text('file;md5;size_bytes;mtime_ns\n', encoding='utf-8')
        main(['--report', '--cache', str(cache), '--update-cache', '-H', 'md5',
              str(left), str(right)])
        assert len(cache.read_text(encoding='utf-8').splitlines()) > 1


class TestInteractiveDispatch:
    def test_hands_off_to_the_app(self, tmp_path, monkeypatch):
        """A tty means TUI — and Textual must not be imported for any other mode."""
        left  = _tree(tmp_path / 'l', f='x')
        right = _tree(tmp_path / 'r', f='x')

        app = MagicMock()
        app.return_code = 0
        cls = MagicMock(return_value=app)
        fake_module = MagicMock(DirRift=cls)
        monkeypatch.setitem(sys.modules, 'dirrift.app', fake_module)
        monkeypatch.setattr('sys.stdout.isatty', lambda: True)

        assert main([str(left), str(right)]) == 0
        cls.assert_called_once()
        app.run.assert_called_once()

    @pytest.mark.parametrize('return_code, expected', [(0, 0), (1, 1), (2, 2), (None, 0)])
    def test_app_return_code_is_propagated(self, tmp_path, monkeypatch, return_code, expected):
        left  = _tree(tmp_path / 'l', f='x')
        right = _tree(tmp_path / 'r', f='x')

        app = MagicMock()
        app.return_code = return_code
        monkeypatch.setitem(sys.modules, 'dirrift.app', MagicMock(DirRift=MagicMock(return_value=app)))
        monkeypatch.setattr('sys.stdout.isatty', lambda: True)

        assert main([str(left), str(right)]) == expected

    def test_session_receives_the_parsed_config(self, tmp_path, monkeypatch):
        left  = _tree(tmp_path / 'l', f='x')
        right = _tree(tmp_path / 'r', f='x')

        app = MagicMock(); app.return_code = 0
        cls = MagicMock(return_value=app)
        monkeypatch.setitem(sys.modules, 'dirrift.app', MagicMock(DirRift=cls))
        monkeypatch.setattr('sys.stdout.isatty', lambda: True)

        main(['--dry-run', '-H', 'sha1', str(left), str(right)])
        session = cls.call_args.kwargs['session']
        assert session.cfg.algo == 'sha1'
        assert session.cfg.dry_run is True


class TestReportNonUtf8Names:
    """A latin-1 file name used to kill --report halfway on a UTF-8 terminal, with exit code 1."""

    BAD = os.fsdecode(b'caf\xe9.txt')          # how Python sees the bytes b'caf\xe9.txt'

    def _strict_utf8_stream(self) -> tuple[io.BytesIO, io.TextIOWrapper]:
        raw = io.BytesIO()
        return raw, io.TextIOWrapper(raw, encoding='utf-8', errors='strict', newline='')

    @pytest.mark.parametrize('fmt', ['tsv', 'csv'])
    def test_tabular_output_carries_the_original_bytes(self, fmt):
        raw, stream = self._strict_utf8_stream()
        report([_entry(self.BAD, FileStatus.IDENTICAL)], fmt=fmt, file=stream)
        stream.flush()
        assert b'caf\xe9.txt' in raw.getvalue()

    def test_json_output_stays_valid_and_round_trips(self):
        raw, stream = self._strict_utf8_stream()
        report([_entry(self.BAD, FileStatus.IDENTICAL)], fmt='json', file=stream)
        stream.flush()
        path = json.loads(raw.getvalue().decode('utf-8'))[0]['path']
        assert os.fsencode(path) == b'caf\xe9.txt'

    def test_json_keeps_ordinary_non_ascii_readable(self):
        out = io.StringIO()
        report([_entry('café.txt', FileStatus.IDENTICAL)], fmt='json', file=out)
        assert 'café.txt' in out.getvalue()


class TestReportModeFailuresExitWith2:
    """Exit code 1 means "differences found": a crash must never produce it."""

    def test_cache_write_failure(self, tmp_path, capsys, monkeypatch):
        from dirrift.session import ComparisonSession
        left = _tree(tmp_path / 'l', f='same')
        right = _tree(tmp_path / 'r', f='same')
        cache = tmp_path / 'cache.csv'
        cache.write_text('file;md5;size_bytes;mtime_ns\n', encoding='utf-8')

        def _read_only(self):
            raise OSError(30, 'Read-only file system')

        monkeypatch.setattr(ComparisonSession, 'flush_cache', _read_only)
        assert main(['--report', '--cache', str(cache), '--update-cache', '-H', 'md5',
                     str(left), str(right)]) == 2
        assert 'cache not written' in capsys.readouterr().err

    def test_root_vanishing_before_the_scan(self, tmp_path, capsys, monkeypatch):
        from dirrift.session import ComparisonSession
        left = _tree(tmp_path / 'l', f='x')
        right = _tree(tmp_path / 'r', f='x')

        def _unmounted(self):
            raise FileNotFoundError(2, 'No such file or directory', str(right))

        monkeypatch.setattr(ComparisonSession, 'scan', _unmounted)
        assert main(['--report', str(left), str(right)]) == 2
        assert 'scan failed' in capsys.readouterr().err

    def test_undecodable_cache(self, tmp_path, capsys):
        left = _tree(tmp_path / 'l', f='x')
        right = _tree(tmp_path / 'r', f='x')
        cache = tmp_path / 'cache.csv'
        cache.write_bytes(b'file;md5;size_bytes;mtime_ns\n/\xff\xfe;' + b'a' * 32 + b';1;1\n')
        assert main(['--report', '--cache', str(cache), '-H', 'md5', str(left), str(right)]) == 2


class TestLogOptions:
    def test_log_file_receives_the_run(self, tmp_path):
        left, right = _tree(tmp_path / 'l', f='a'), _tree(tmp_path / 'r', f='a')
        log = tmp_path / 'run.log'
        assert main(['--report', '--log-file', str(log), str(left), str(right)]) == 0
        assert 'level info' in log.read_text(encoding='utf-8')

    def test_every_run_opens_with_a_banner_and_its_command_line_whatever_the_level(self, tmp_path):
        left, right = _tree(tmp_path / 'l', f='a'), _tree(tmp_path / 'r', f='a')
        log = tmp_path / 'run.log'
        for _ in range(2):
            main(['--report', '--log-level', 'error', '--log-file', str(log), str(left), str(right)])
        lines = log.read_text(encoding='utf-8').splitlines()
        banners = [ln for ln in lines if ln.startswith('######## ')]
        assert len(banners) == 2 and f'pid {os.getpid()}' in banners[0]
        assert f'# dirrift --report --log-level error --log-file {log} {left} {right}' in lines

    def test_dirrift_log_is_used_without_the_option(self, tmp_path, monkeypatch):
        left, right = _tree(tmp_path / 'l', f='a'), _tree(tmp_path / 'r', f='a')
        log = tmp_path / 'env.log'
        monkeypatch.setenv('DIRRIFT_LOG', str(log))
        main(['--report', str(left), str(right)])
        assert log.exists()

    def test_nothing_is_logged_unless_asked(self, tmp_path, isolated_log):
        left, right = _tree(tmp_path / 'l', f='a'), _tree(tmp_path / 'r', f='a')
        main(['--report', str(left), str(right)])
        assert not [h for h in isolated_log.handlers if hasattr(h, 'baseFilename')]

    def test_log_level_is_honoured(self, tmp_path, isolated_log):
        left, right = _tree(tmp_path / 'l', f='a'), _tree(tmp_path / 'r', f='a')
        main(['--report', '--log-file', str(tmp_path / 'run.log'), '--log-level', 'error', str(left), str(right)])
        assert isolated_log.level == logging.ERROR

    def test_an_unwritable_log_is_announced_on_stderr(self, tmp_path, capsys):
        left, right = _tree(tmp_path / 'l', f='a'), _tree(tmp_path / 'r', f='a')
        blocker = tmp_path / 'a_file'
        blocker.write_text('')
        main(['--report', '--log-file', str(blocker / 'run.log'), str(left), str(right)])
        assert 'cannot write the log' in capsys.readouterr().err
