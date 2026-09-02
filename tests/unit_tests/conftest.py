# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Lightweight fixtures for unit tests.  No disk I/O beyond tmp_path."""

from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest

from dirrift.model import FileEntry, FileStatus


@pytest.fixture
def silence(monkeypatch):
    """Swallow stdout/stderr — for tests that expect argparse or sys.exit noise."""
    monkeypatch.setattr('sys.stdout', io.StringIO())
    monkeypatch.setattr('sys.stderr', io.StringIO())


@pytest.fixture
def two_dirs(tmp_path) -> tuple[Path, Path]:
    """Two empty directories — enough to satisfy argument validation."""
    left, right = tmp_path / 'left', tmp_path / 'right'
    left.mkdir(); right.mkdir()
    return left, right


@pytest.fixture
def simple_entry() -> FileEntry:
    """A DIFFERENT FileEntry with both sides populated."""
    return FileEntry(rel_path='subdir/file.txt', status=FileStatus.DIFFERENT,
                     left_path=Path('/left/subdir/file.txt'),  left_size=100, left_mtime=1000.0,
                     right_path=Path('/right/subdir/file.txt'), right_size=200, right_mtime=2000.0)


@pytest.fixture
def tiny_trees(tmp_path) -> tuple[Path, Path]:
    """Two minimal trees — fast, no hashing needed for most unit tests."""
    from tests.conftest import write_file
    left  = tmp_path / 'left'
    right = tmp_path / 'right'
    for root, name, content in [
        (left,  'same.txt',       'identical content'),
        (right, 'same.txt',       'identical content'),
        (left,  'diff.txt',       'left version'),
        (right, 'diff.txt',       'right version'),
        (left,  'left_only.txt',  'only on left'),
        (right, 'right_only.txt', 'only on right'),
    ]:
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    return left, right

def write_csv(path: Path, columns, rows, sep: str = ';') -> Path:
    """Write a cache CSV with proper quoting.  Returns *path*."""
    with open(path, 'w', newline='', encoding='utf-8') as fh:
        w = csv.writer(fh, delimiter=sep, lineterminator='\n')
        w.writerow(columns)
        w.writerows(rows)
    return path


def write_raw(path: Path, text: str) -> Path:
    """Write a cache CSV verbatim — for malformed input a real writer would never emit."""
    path.write_text(text, encoding='utf-8')
    return path