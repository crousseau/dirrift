# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.model — domain types and display constants."""
from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from dirrift.model import (BAR_ORDER, BAR_STYLES, BAR_WIDTH, CACHE_COLUMNS, COL_KEYS,
                           DEFAULT_HASH, DirNode, MutationRequirement, FileEntry, FileKind,
                           FileStatus, HASH_ALGOS, SORT_KEYS, STATUS_ICON, STATUS_ORDER,
                           STATUS_STYLE, SUMMARY_GLYPHS, ScannedFile, Side, SymlinkMode,
                           UNKNOWN_SIZE, UNKNOWN_ST_DEV, cache_columns)
from dirrift.styling import Sty


# ══════════════════════════════════════════════════════════════════════════════
#  Enums
# ══════════════════════════════════════════════════════════════════════════════

class TestSide:
    @pytest.mark.parametrize('side, expected_value, expected_label', [
        (Side.LEFT,  'left',  'LEFT'),
        (Side.RIGHT, 'right', 'RIGHT'),
    ])
    def test_value_and_label(self, side, expected_value, expected_label):
        assert (side.value, side.label) == (expected_value, expected_label)

    @pytest.mark.parametrize('side, other', [
        (Side.LEFT, Side.RIGHT), (Side.RIGHT, Side.LEFT),
    ])
    def test_other(self, side, other):
        assert side.other is other

    def test_other_is_an_involution(self):
        for side in Side:
            assert side.other.other is side

    def test_is_a_string_enum(self):
        """Used as a dict key and in f-strings — comparisons must be cheap."""
        assert Side.LEFT == 'left'


class TestFileStatus:
    @pytest.mark.parametrize('status', list(FileStatus))
    def test_every_status_has_a_sort_position(self, status):
        assert status in STATUS_ORDER

    @pytest.mark.parametrize('status', list(FileStatus))
    def test_every_status_has_an_icon(self, status):
        assert STATUS_ICON[status]

    @pytest.mark.parametrize('status', list(FileStatus))
    def test_every_status_has_a_style(self, status):
        assert isinstance(STATUS_STYLE[status], Sty)

    def test_sort_positions_are_unique(self):
        assert len(set(STATUS_ORDER.values())) == len(STATUS_ORDER)

    def test_actionable_statuses_sort_before_the_rest(self):
        """Differences are what the user came for; they belong at the top."""
        assert STATUS_ORDER[FileStatus.DIFFERENT] < STATUS_ORDER[FileStatus.IDENTICAL]
        assert STATUS_ORDER[FileStatus.LEFT_ONLY] < STATUS_ORDER[FileStatus.IDENTICAL]

    def test_errors_sort_last(self):
        assert STATUS_ORDER[FileStatus.ERROR] == max(STATUS_ORDER.values())

    def test_icons_are_a_fixed_width(self):
        """The status column is width-10; ragged icons break alignment."""
        assert len({len(i) for i in STATUS_ICON.values()}) == 1


class TestFileKind:
    @pytest.mark.parametrize('kind', list(FileKind))
    def test_values_are_lowercase_strings(self, kind):
        assert kind.value == kind.value.lower()

    def test_all_five_kinds_exist(self):
        assert {k.name for k in FileKind} == {'REGULAR', 'SYMLINK', 'SPECIAL', 'SKIPPED', 'ERROR'}


class TestSymlinkMode:
    @pytest.mark.parametrize('mode, value', [
        (SymlinkMode.NEVER, 'never'), (SymlinkMode.SAFE, 'safe'), (SymlinkMode.ALWAYS, 'always'),
    ])
    def test_values_match_the_cli_choices(self, mode, value):
        assert mode.value == value

    def test_round_trips_from_a_string(self):
        """argparse hands over a string; Config must be able to rebuild the enum."""
        assert SymlinkMode('always') is SymlinkMode.ALWAYS


# ══════════════════════════════════════════════════════════════════════════════
#  ScannedFile
# ══════════════════════════════════════════════════════════════════════════════

class TestScannedFile:
    def test_defaults_to_regular(self):
        sf = ScannedFile(Path('/a'), 10, 1000.0, 1_000_000_000_000)
        assert sf.kind is FileKind.REGULAR

    def test_defaults_have_no_error(self):
        sf = ScannedFile(Path('/a'), 10, 1000.0, 1_000_000_000_000)
        assert sf.error is None and sf.link_target is None

    def test_device_defaults_to_unknown(self):
        sf = ScannedFile(Path('/a'), 10, 1000.0, 1_000_000_000_000)
        assert sf.dev == UNKNOWN_ST_DEV

    def test_is_immutable(self):
        sf = ScannedFile(Path('/a'), 10, 1000.0, 1_000_000_000_000)
        with pytest.raises(AttributeError):
            sf.size = 20

    def test_replace_returns_a_new_instance(self):
        sf = ScannedFile(Path('/a'), 10, 1000.0, 1_000_000_000_000)
        assert sf._replace(size=20).size == 20 and sf.size == 10


class TestScannedFileUnresolved:
    @pytest.mark.parametrize('kind', [FileKind.ERROR, FileKind.SKIPPED, FileKind.SPECIAL])
    def test_kind_and_error_are_set(self, kind):
        sf = ScannedFile.unresolved(Path('/a'), kind, 'reason')
        assert sf.kind is kind and sf.error == 'reason'

    def test_size_is_the_unknown_sentinel(self):
        """No content was measured — the size column must not imply otherwise."""
        assert ScannedFile.unresolved(Path('/a'), FileKind.ERROR, 'x').size == UNKNOWN_SIZE

    def test_mtime_is_zeroed(self):
        sf = ScannedFile.unresolved(Path('/a'), FileKind.ERROR, 'x')
        assert (sf.mtime, sf.mtime_ns) == (0.0, 0)

    def test_path_is_kept(self):
        assert ScannedFile.unresolved(Path('/a/b'), FileKind.ERROR, 'x').path == Path('/a/b')


# ══════════════════════════════════════════════════════════════════════════════
#  FileEntry
# ══════════════════════════════════════════════════════════════════════════════

def entry(**overrides) -> FileEntry:
    base = dict(rel_path='sub/f.txt', status=FileStatus.DIFFERENT,
                left_path=Path('/l/sub/f.txt'),  left_size=100, left_mtime=1000.0,
                right_path=Path('/r/sub/f.txt'), right_size=200, right_mtime=2000.0,
                left_kind=FileKind.REGULAR, right_kind=FileKind.REGULAR)
    base.update(overrides)
    return FileEntry(**base)


class TestFileEntryAccessors:
    @pytest.mark.parametrize('side, expected', [
        (Side.LEFT,  Path('/l/sub/f.txt')),
        (Side.RIGHT, Path('/r/sub/f.txt')),
    ])
    def test_side_path(self, side, expected):
        assert entry().side_path(side) == expected

    @pytest.mark.parametrize('side, expected', [(Side.LEFT, 100), (Side.RIGHT, 200)])
    def test_side_size(self, side, expected):
        assert entry().side_size(side) == expected

    @pytest.mark.parametrize('side, expected', [(Side.LEFT, 1000.0), (Side.RIGHT, 2000.0)])
    def test_side_mtime(self, side, expected):
        assert entry().side_mtime(side) == expected

    @pytest.mark.parametrize('side', [Side.LEFT, Side.RIGHT])
    def test_side_kind(self, side):
        assert entry().side_kind(side) is FileKind.REGULAR

    def test_missing_side_yields_none(self):
        e = entry(left_path=None, left_size=None, left_mtime=None, left_kind=None)
        assert e.side_path(Side.LEFT) is None
        assert e.side_kind(Side.LEFT) is None

    def test_accessors_agree_with_the_fields(self):
        e = entry()
        assert e.side_path(Side.LEFT) is e.left_path
        assert e.side_path(Side.RIGHT) is e.right_path


class TestFileEntrySetSide:
    @pytest.mark.parametrize('side, field, value', [
        (Side.LEFT,  'path',  Path('/new')),
        (Side.LEFT,  'size',  999),
        (Side.LEFT,  'mtime', 9999.0),
        (Side.RIGHT, 'path',  Path('/new')),
        (Side.RIGHT, 'size',  888),
        (Side.RIGHT, 'mtime', 8888.0),
    ])
    def test_sets_one_field(self, side, field, value):
        e = entry()
        e.set_side(side, **{field: value})
        attr = f'{"left" if side is Side.LEFT else "right"}_{field}'
        assert getattr(e, attr) == value

    @pytest.mark.parametrize('side', [Side.LEFT, Side.RIGHT])
    def test_omitted_fields_are_untouched(self, side):
        """Ellipsis, not None — None is a meaningful value here."""
        e = entry()
        e.set_side(side, size=1)
        assert e.side_path(side) is not None and e.side_mtime(side) is not None

    @pytest.mark.parametrize('side', [Side.LEFT, Side.RIGHT])
    def test_no_kwargs_changes_nothing(self, side):
        e = entry()
        before = (e.side_path(side), e.side_size(side), e.side_mtime(side))
        e.set_side(side)
        assert (e.side_path(side), e.side_size(side), e.side_mtime(side)) == before

    @pytest.mark.parametrize('side', [Side.LEFT, Side.RIGHT])
    def test_explicit_none_clears(self, side):
        e = entry()
        e.set_side(side, path=None, size=None, mtime=None)
        assert e.side_path(side) is None and e.side_size(side) is None

    def test_touching_one_side_leaves_the_other_alone(self):
        e = entry()
        e.set_side(Side.LEFT, path=None, size=None, mtime=None)
        assert e.right_path is not None and e.right_size == 200


class TestFileEntryFromScan:
    def test_both_sides(self):
        lf = ScannedFile(Path('/l/f'), 42, 1000.0, 1_000_000_000_000)
        rf = ScannedFile(Path('/r/f'), 42, 2000.0, 2_000_000_000_000)
        e = FileEntry.from_scan('f', FileStatus.IDENTICAL, lf, rf)
        assert (e.left_size, e.right_mtime) == (42, 2000.0)

    def test_kinds_are_carried(self):
        lf = ScannedFile(Path('/l/f'), UNKNOWN_SIZE, 1000.0, 1_000_000_000_000,
                         FileKind.SYMLINK, link_target='t')
        e = FileEntry.from_scan('f', FileStatus.LEFT_ONLY, lf, None)
        assert e.left_kind is FileKind.SYMLINK

    @pytest.mark.parametrize('present', ['left', 'right'])
    def test_absent_side_is_all_none(self, present):
        sf = ScannedFile(Path(f'/{present}/f'), 10, 500.0, 500_000_000_000)
        e = FileEntry.from_scan('f', FileStatus.LEFT_ONLY,
                                sf if present == 'left' else None,
                                sf if present == 'right' else None)
        missing = 'right' if present == 'left' else 'left'
        assert getattr(e, f'{missing}_path') is None
        assert getattr(e, f'{missing}_size') is None
        assert getattr(e, f'{missing}_kind') is None

    def test_neither_side(self):
        e = FileEntry.from_scan('f', FileStatus.ERROR, None, None)
        assert e.left_path is None and e.right_path is None

    def test_error_defaults_to_none(self):
        """_classify_entries sets it afterwards; the constructor must not invent one."""
        lf = ScannedFile(Path('/l/f'), 10, 1000.0, 1_000_000_000_000)
        assert FileEntry.from_scan('f', FileStatus.LEFT_ONLY, lf).error is None


# ══════════════════════════════════════════════════════════════════════════════
#  MutationRequirement — the preflight contract
# ══════════════════════════════════════════════════════════════════════════════

class TestMutationRequirement:
    def test_defaults_require_existence(self):
        assert MutationRequirement(Path('/a')).must_exist is True

    def test_defaults_constrain_nothing_else(self):
        e = MutationRequirement(Path('/a'))
        assert e.size is None and e.mtime is None

    def test_is_frozen(self):
        """Checks are handed to worker threads — they must not be mutable."""
        e = MutationRequirement(Path('/a'))
        with pytest.raises(Exception):
            e.size = 1


class TestExpectedOfSide:
    @pytest.mark.parametrize('side, path, size, mtime', [
        (Side.LEFT,  Path('/l/sub/f.txt'), 100, 1000.0),
        (Side.RIGHT, Path('/r/sub/f.txt'), 200, 2000.0),
    ])
    def test_captures_the_recorded_state(self, side, path, size, mtime):
        exp = MutationRequirement.unchanged_since_scan(entry(), side)
        assert (exp.path, exp.size, exp.mtime) == (path, size, mtime)

    def test_requires_existence(self):
        assert MutationRequirement.unchanged_since_scan(entry(), Side.LEFT).must_exist is True

    @pytest.mark.parametrize('side', [Side.LEFT, Side.RIGHT])
    def test_missing_side_raises(self, side):
        """A caller asking to mutate a side that was never there is a bug, not a skip."""
        kwargs = {f'{side.value}_path': None}
        with pytest.raises(ValueError, match=side.label):
            MutationRequirement.unchanged_since_scan(entry(**kwargs), side)

    def test_unknown_size_sentinel_is_carried_through(self):
        """preflight decides what to do with it — the model just records it."""
        e = entry(left_size=UNKNOWN_SIZE)
        assert MutationRequirement.unchanged_since_scan(e, Side.LEFT).size == UNKNOWN_SIZE


class TestExpectedAbsent:
    def test_must_exist_is_false(self):
        assert MutationRequirement.absent(Path('/a')).must_exist is False

    def test_no_size_or_mtime_constraint(self):
        e = MutationRequirement.absent(Path('/a'))
        assert e.size is None and e.mtime is None

    def test_path_is_kept(self):
        assert MutationRequirement.absent(Path('/a/b')).path == Path('/a/b')


# ══════════════════════════════════════════════════════════════════════════════
#  DirNode
# ══════════════════════════════════════════════════════════════════════════════

class TestDirNode:
    @pytest.mark.parametrize('rel_path, name', [
        ('dirname', 'dirname'),
        ('parent/child', 'child'),
        ('a/b/c/d', 'd'),
    ])
    def test_name_is_the_last_component(self, rel_path, name):
        assert DirNode(rel_path, 0, Counter()).name == name

    def test_depth_is_kept(self):
        assert DirNode('a/b', 1, Counter()).depth == 1

    def test_counts_are_kept(self):
        counts = Counter({FileStatus.DIFFERENT: 3})
        assert DirNode('a', 0, counts).counts[FileStatus.DIFFERENT] == 3


# ══════════════════════════════════════════════════════════════════════════════
#  Constants
# ══════════════════════════════════════════════════════════════════════════════

class TestCacheColumns:
    @pytest.mark.parametrize('algo', list(HASH_ALGOS))
    def test_hash_column_is_named_after_the_algorithm(self, algo):
        """Self-describing: the next run identifies the algorithm without re-hashing."""
        assert cache_columns(algo)[1] == algo

    @pytest.mark.parametrize('algo', list(HASH_ALGOS))
    def test_shape_is_stable(self, algo):
        cols = cache_columns(algo)
        assert len(cols) == 4
        assert cols[0] == 'file' and cols[2] == 'size_bytes' and cols[3] == 'mtime_ns'

    def test_mtime_column_states_its_unit(self):
        """'mtime_ns' leaves no rounding convention for a reader to guess."""
        assert cache_columns('md5')[3] == 'mtime_ns'

    def test_legacy_default_columns_are_still_declared(self):
        assert CACHE_COLUMNS == ('file', 'hash', 'size_bytes', 'mtime')


class TestDisplayConstants:
    def test_default_hash_is_a_supported_algorithm(self):
        assert DEFAULT_HASH in HASH_ALGOS

    def test_default_hash_needs_no_third_party_package(self):
        """The out-of-the-box path must not require `pip install dirrift[fast]`."""
        assert not DEFAULT_HASH.startswith('xxh')

    def test_column_keys_match_the_sort_keys_count(self):
        assert len(COL_KEYS) == len(SORT_KEYS)

    def test_sort_keys_are_pairs(self):
        assert all(len(k) == 2 for k in SORT_KEYS)

    def test_sort_key_names_are_unique(self):
        assert len({k for k, _ in SORT_KEYS}) == len(SORT_KEYS)

    def test_status_sorts_first_by_default(self):
        assert SORT_KEYS[0][0] == 'status'

    @pytest.mark.parametrize('status', list(BAR_ORDER))
    def test_bar_order_entries_have_a_style(self, status):
        assert status in BAR_STYLES

    def test_bar_width_is_positive(self):
        assert BAR_WIDTH > 0

    def test_summary_glyphs_cover_every_status(self):
        assert {s for s, _ in SUMMARY_GLYPHS} == set(FileStatus)

    def test_summary_glyphs_are_single_characters(self):
        assert all(len(g) == 1 for _, g in SUMMARY_GLYPHS)

    def test_unknown_sentinels_are_negative(self):
        """Both are compared with `< 0` or `>= 0` in several places."""
        assert UNKNOWN_SIZE < 0 and UNKNOWN_ST_DEV < 0