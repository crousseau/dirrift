# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.model."""
from pathlib import Path

import pytest

from dirrift.model import (Side, FileStatus, FileEntry, DirNode,
                            ScannedFile, STATUS_ORDER)


class TestSide:
    @pytest.mark.parametrize('side, expected_label, expected_value', [
        (Side.LEFT,  'LEFT',  'left'),
        (Side.RIGHT, 'RIGHT', 'right'),
    ])
    def test_side_properties(self, side, expected_label, expected_value):
        assert side.label == expected_label
        assert side.value == expected_value


class TestFileStatus:
    @pytest.mark.parametrize('status', list(FileStatus))
    def test_all_statuses_in_order(self, status):
        assert status in STATUS_ORDER

    def test_different_sorts_first(self):
        assert STATUS_ORDER[FileStatus.DIFFERENT] < STATUS_ORDER[FileStatus.IDENTICAL]

    def test_identical_sorts_last(self):
        assert STATUS_ORDER[FileStatus.IDENTICAL] == max(STATUS_ORDER.values())


class TestFileEntry:
    def _make(self) -> FileEntry:
        return FileEntry(
            rel_path='sub/file.txt', status=FileStatus.DIFFERENT,
            left_path=Path('/l/sub/file.txt'),  left_size=100,  left_mtime=1000.0,
            right_path=Path('/r/sub/file.txt'), right_size=200, right_mtime=2000.0,
        )

    @pytest.mark.parametrize('side, expected', [
        (Side.LEFT,  Path('/l/sub/file.txt')),
        (Side.RIGHT, Path('/r/sub/file.txt')),
    ])
    def test_side_path(self, side, expected):
        assert self._make().side_path(side) == expected

    @pytest.mark.parametrize('side, expected', [
        (Side.LEFT, 100), (Side.RIGHT, 200),
    ])
    def test_side_size(self, side, expected):
        assert self._make().side_size(side) == expected

    @pytest.mark.parametrize('side, expected', [
        (Side.LEFT, 1000.0), (Side.RIGHT, 2000.0),
    ])
    def test_side_mtime(self, side, expected):
        assert self._make().side_mtime(side) == expected

    def test_side_path_none_when_missing(self):
        e = FileEntry(rel_path='f.txt', status=FileStatus.RIGHT_ONLY,
                      right_path=Path('/r/f.txt'), right_size=1, right_mtime=1.0)
        assert e.side_path(Side.LEFT) is None

    @pytest.mark.parametrize('side, field, new_val', [
        (Side.LEFT,  'path',  Path('/new/f.txt')),
        (Side.LEFT,  'size',  999),
        (Side.LEFT,  'mtime', 9999.0),
        (Side.RIGHT, 'path',  Path('/new/f.txt')),
        (Side.RIGHT, 'size',  888),
        (Side.RIGHT, 'mtime', 8888.0),
    ])
    def test_set_side_single_field(self, side, field, new_val):
        e = self._make()
        e.set_side(side, **{field: new_val})
        assert getattr(e, f'{"left" if side is Side.LEFT else "right"}_{field}') == new_val

    @pytest.mark.parametrize('side', [Side.LEFT, Side.RIGHT])
    def test_set_side_no_kwargs_keeps_values(self, side):
        e = self._make()
        before = (e.side_path(side), e.side_size(side), e.side_mtime(side))
        e.set_side(side)
        assert (e.side_path(side), e.side_size(side), e.side_mtime(side)) == before

    @pytest.mark.parametrize('side', [Side.LEFT, Side.RIGHT])
    def test_set_side_clears_all(self, side):
        e = self._make()
        e.set_side(side, path=None, size=None, mtime=None)
        assert e.side_path(side)  is None
        assert e.side_size(side)  is None
        assert e.side_mtime(side) is None

    def test_from_scan_both_sides(self):
        lf = ScannedFile(Path('/l/f.txt'), 42, 1000.0, 1_000_000_000)
        rf = ScannedFile(Path('/r/f.txt'), 42, 2000.0, 2_000_000_000)
        e  = FileEntry.from_scan('f.txt', FileStatus.IDENTICAL, lf, rf)
        assert e.left_size   == 42
        assert e.right_mtime == 2000.0

    @pytest.mark.parametrize('side', ['left', 'right'])
    def test_from_scan_one_side_only(self, side):
        sf = ScannedFile(Path(f'/{side}/f.txt'), 10, 500.0, 500_000_000)
        status = FileStatus.LEFT_ONLY if side == 'left' else FileStatus.RIGHT_ONLY
        left  = sf if side == 'left'  else None
        right = sf if side == 'right' else None
        e = FileEntry.from_scan('f.txt', status, left, right)
        other = 'right' if side == 'left' else 'left'
        assert getattr(e, f'{other}_path') is None
        assert getattr(e, f'{other}_size') is None


class TestDirNode:
    @pytest.mark.parametrize('rel_path, expected_name', [
        ('dirname',      'dirname'),
        ('parent/child', 'child'),
        ('a/b/c/d',      'd'),
    ])
    def test_name(self, rel_path, expected_name):
        assert DirNode(rel_path, 0, {}).name == expected_name
