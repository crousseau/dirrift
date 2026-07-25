# tests/unit_tests/conftest.py
# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Lightweight fixtures for unit tests.  No disk I/O beyond tmp_path."""

from __future__ import annotations

import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from dirrift.model import FileEntry, FileStatus, Side, ScannedFile


@pytest.fixture
def silence(monkeypatch):
    """Suppress stdout/stderr — for tests that expect argparse/sys.exit errors."""
    monkeypatch.setattr('sys.stdout', io.StringIO())
    monkeypatch.setattr('sys.stderr', io.StringIO())

@pytest.fixture
def simple_entry() -> FileEntry:
    """A DIFFERENT FileEntry with both sides populated."""
    return FileEntry(
        rel_path='subdir/file.txt', status=FileStatus.DIFFERENT,
        left_path=Path('/left/subdir/file.txt'),  left_size=100,  left_mtime=1000.0,
        right_path=Path('/right/subdir/file.txt'), right_size=200, right_mtime=2000.0,
    )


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
