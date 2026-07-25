"""Lightweight fixtures for unit tests.  No disk I/O beyond tmp_path."""

from __future__ import annotations
from pathlib import Path
import pytest
from dirrift import FileEntry, FileStatus, Side, ScannedFile


@pytest.fixture
def simple_entry() -> FileEntry:
    """A DIFFERENT FileEntry with both sides populated."""
    return FileEntry(
        rel_path='subdir/file.txt', status=FileStatus.DIFFERENT,
        left_path=Path('/left/subdir/file.txt'),   left_size=100,  left_mtime=1000.0,
        right_path=Path('/right/subdir/file.txt'),  right_size=200, right_mtime=2000.0,
    )


@pytest.fixture
def tiny_trees(tmp_path) -> tuple[Path, Path]:
    """Two minimal trees — fast, no hashing needed for most unit tests."""
    from tests.conftest import write_file
    left  = tmp_path / 'left'
    right = tmp_path / 'right'
    write_file(left  / 'same.txt',       'identical content')
    write_file(right / 'same.txt',       'identical content')
    write_file(left  / 'diff.txt',       'left version')
    write_file(right / 'diff.txt',       'right version')
    write_file(left  / 'left_only.txt',  'only on left')
    write_file(right / 'right_only.txt', 'only on right')
    return left, right
