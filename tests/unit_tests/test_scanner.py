# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.scanner."""
from pathlib import Path

import pytest

from dirrift.model import FileStatus, Side
from dirrift.scanner import scan_directory, _detect_overlap, _classify_entries, compare_directories


# ── helpers ───────────────────────────────────────────────────────────────────

def write(path: Path, content: str = 'x') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


# ── scan_directory ────────────────────────────────────────────────────────────

class TestScanDirectory:
    def test_returns_dict(self, tmp_path):
        write(tmp_path / 'a.txt')
        result = scan_directory(tmp_path)
        assert isinstance(result, dict)

    def test_finds_file(self, tmp_path):
        write(tmp_path / 'file.txt')
        assert 'file.txt' in scan_directory(tmp_path)

    def test_finds_nested_file(self, tmp_path):
        write(tmp_path / 'sub' / 'nested.txt')
        result = scan_directory(tmp_path)
        assert 'sub/nested.txt' in result

    def test_skips_dotfiles(self, tmp_path):
        write(tmp_path / '.hidden')
        write(tmp_path / 'visible.txt')
        result = scan_directory(tmp_path)
        assert '.hidden'     not in result
        assert 'visible.txt' in result

    def test_skips_dot_directories(self, tmp_path):
        write(tmp_path / '.git' / 'config')
        write(tmp_path / 'src' / 'main.py')
        result = scan_directory(tmp_path)
        assert not any('.git' in k for k in result)
        assert 'src/main.py' in result

    def test_scanned_file_has_correct_fields(self, tmp_path):
        f = write(tmp_path / 'file.txt', 'hello')
        result = scan_directory(tmp_path)
        sf = result['file.txt']
        assert sf.path == f
        assert sf.size == 5
        assert sf.mtime > 0
        assert sf.mtime_ns > 0

    def test_exclude_path(self, tmp_path):
        write(tmp_path / 'keep.txt')
        excluded_dir = tmp_path / 'excluded'
        write(excluded_dir / 'file.txt')
        result = scan_directory(tmp_path, exclude=excluded_dir)
        assert 'keep.txt' in result
        assert not any('excluded' in k for k in result)

    def test_empty_directory(self, tmp_path):
        assert scan_directory(tmp_path) == {}


# ── _detect_overlap ───────────────────────────────────────────────────────────

class TestDetectOverlap:
    def test_no_overlap(self, tmp_path):
        left  = tmp_path / 'left'
        right = tmp_path / 'right'
        left.mkdir(); right.mkdir()
        assert _detect_overlap(left, right) == (None, None)

    def test_right_inside_left(self, tmp_path):
        left  = tmp_path / 'left'
        right = left / 'nested'
        left.mkdir(); right.mkdir()
        excl_left, excl_right = _detect_overlap(left, right)
        assert excl_left  == right.resolve()
        assert excl_right is None

    def test_left_inside_right(self, tmp_path):
        right = tmp_path / 'right'
        left  = right / 'nested'
        right.mkdir(); left.mkdir()
        excl_left, excl_right = _detect_overlap(left, right)
        assert excl_left  is None
        assert excl_right == left.resolve()

    def test_identical_paths(self, tmp_path):
        # same dir on both sides — one is "inside" the other
        excl_left, excl_right = _detect_overlap(tmp_path, tmp_path)
        assert excl_left is not None or excl_right is not None


# ── _classify_entries ─────────────────────────────────────────────────────────

class TestClassifyEntries:
    def _sf(self, path: str, size: int = 10) -> object:
        from dirrift.model import ScannedFile
        return ScannedFile(Path(path), size, 1000.0, 1_000_000_000_000)

    def test_left_only(self):
        left  = {'a.txt': self._sf('/l/a.txt')}
        right = {}
        entries, to_hash = _classify_entries(left, right)
        assert entries['a.txt'].status == FileStatus.LEFT_ONLY
        assert to_hash == []

    def test_right_only(self):
        entries, to_hash = _classify_entries({}, {'b.txt': self._sf('/r/b.txt')})
        assert entries['b.txt'].status == FileStatus.RIGHT_ONLY
        assert to_hash == []

    def test_different_sizes_no_hash(self):
        left  = {'f.txt': self._sf('/l/f.txt', size=10)}
        right = {'f.txt': self._sf('/r/f.txt', size=20)}
        entries, to_hash = _classify_entries(left, right)
        assert entries['f.txt'].status == FileStatus.DIFFERENT
        assert to_hash == []

    def test_same_size_queued_for_hashing(self):
        left  = {'f.txt': self._sf('/l/f.txt', size=10)}
        right = {'f.txt': self._sf('/r/f.txt', size=10)}
        entries, to_hash = _classify_entries(left, right)
        assert entries['f.txt'].status == FileStatus.IDENTICAL  # tentative
        assert len(to_hash) == 2
        sides = {t[0] for t in to_hash}
        assert Side.LEFT  in sides
        assert Side.RIGHT in sides

    def test_mixed_entries(self):
        left  = {'same.txt': self._sf('/l/same.txt', 5),
                 'left_only.txt': self._sf('/l/left_only.txt', 3)}
        right = {'same.txt': self._sf('/r/same.txt', 5),
                 'right_only.txt': self._sf('/r/right_only.txt', 7)}
        entries, to_hash = _classify_entries(left, right)
        assert entries['same.txt'].status      == FileStatus.IDENTICAL  # tentative
        assert entries['left_only.txt'].status  == FileStatus.LEFT_ONLY
        assert entries['right_only.txt'].status == FileStatus.RIGHT_ONLY
        assert len(to_hash) == 2


# ── compare_directories ───────────────────────────────────────────────────────

class TestCompareDirectories:
    def _scan(self, root: Path) -> dict:
        return scan_directory(root)

    def test_identical_trees(self, tmp_path):
        left  = tmp_path / 'left'
        right = tmp_path / 'right'
        write(left  / 'file.txt', 'same content')
        write(right / 'file.txt', 'same content')
        entries = compare_directories(self._scan(left), self._scan(right),
                                      algo='md5', workers=2)
        assert len(entries) == 1
        assert entries[0].status == FileStatus.IDENTICAL

    def test_different_content_same_size(self, tmp_path):
        left  = tmp_path / 'left'
        right = tmp_path / 'right'
        write(left  / 'file.txt', 'aaaa')
        write(right / 'file.txt', 'bbbb')
        entries = compare_directories(self._scan(left), self._scan(right),
                                      algo='md5', workers=2)
        assert entries[0].status == FileStatus.DIFFERENT

    def test_left_only(self, tmp_path):
        left  = tmp_path / 'left'
        right = tmp_path / 'right'
        write(left / 'only_left.txt')
        right.mkdir()
        entries = compare_directories(self._scan(left), self._scan(right),
                                      algo='md5', workers=2)
        assert entries[0].status == FileStatus.LEFT_ONLY

    def test_right_only(self, tmp_path):
        left  = tmp_path / 'left'
        right = tmp_path / 'right'
        left.mkdir()
        write(right / 'only_right.txt')
        entries = compare_directories(self._scan(left), self._scan(right),
                                      algo='md5', workers=2)
        assert entries[0].status == FileStatus.RIGHT_ONLY

    def test_sorted_by_status_then_path(self, tmp_path):
        left  = tmp_path / 'left'
        right = tmp_path / 'right'
        write(left  / 'a.txt', 'same')
        write(right / 'a.txt', 'same')
        write(left  / 'b.txt', 'left_only')
        write(right / 'c.txt', 'right_only')
        entries = compare_directories(self._scan(left), self._scan(right),
                                      algo='md5', workers=2)
        statuses = [e.status for e in entries]
        # left_only before right_only before identical (per STATUS_ORDER)
        from dirrift.model import STATUS_ORDER
        orders = [STATUS_ORDER[s] for s in statuses]
        assert orders == sorted(orders)

    @pytest.mark.parametrize('n_files', [1, 10, 50])
    def test_parallel_workers(self, tmp_path, n_files):
        left  = tmp_path / 'left'
        right = tmp_path / 'right'
        for i in range(n_files):
            write(left  / f'file_{i}.txt', f'content {i}')
            write(right / f'file_{i}.txt', f'content {i}')
        entries = compare_directories(self._scan(left), self._scan(right),
                                      algo='md5', workers=4)
        assert all(e.status == FileStatus.IDENTICAL for e in entries)
        assert len(entries) == n_files
