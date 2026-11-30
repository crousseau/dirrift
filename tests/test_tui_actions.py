# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""TUI behaviour that protects data or a finished comparison, driven through Textual's pilot.

Every test runs the real app on real temporary trees.  ``FileOps(dry_run=False)`` is
used where the test is about what actually happens on disk.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from dirrift.app import DirRift
from dirrift.cli import parse_args
from dirrift.file_ops import FileOps
from dirrift.screens import ConfirmScreen
from dirrift.session import ComparisonSession, Config

pytestmark = pytest.mark.asyncio

SCAN_TIMEOUT_TICKS = 200          # x 0.05 s


def _tree(root: Path, **files: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        p = root / name.replace('__', '/')
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding='utf-8')
    return root


def _app(*argv: str, dry_run: bool = False) -> DirRift:
    session = ComparisonSession(Config.from_args(parse_args(list(argv))))
    return DirRift(session, FileOps(dry_run=dry_run))


async def _wait_until_idle(app: DirRift, pilot) -> None:
    for _ in range(SCAN_TIMEOUT_TICKS):
        await pilot.pause(0.05)
        if app._scan_done and not app._busy:
            return
    raise AssertionError('scan or batch did not finish')


async def test_a_failing_cache_write_is_reported_and_the_comparison_survives(tmp_path, monkeypatch):
    left = _tree(tmp_path / 'l', f='same', g='left')
    right = _tree(tmp_path / 'r', f='same', g='rght')
    cache = tmp_path / 'cache.csv'
    cache.write_text('file;md5;size_bytes;mtime_ns\n', encoding='utf-8')
    app = _app(str(left), str(right), '--cache', str(cache), '--update-cache', '-H', 'md5')

    def _read_only_share(*_args, **_kwargs):
        raise OSError(30, 'Read-only file system', str(cache))

    monkeypatch.setattr(app._session, 'flush_cache', _read_only_share)
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        assert isinstance(app.screen, ConfirmScreen)          # the failure is shown, not raised
        assert {e.rel_path for e in app._all} == {'f', 'g'}    # the comparison is intact
        await pilot.press('enter')                             # OK
        await pilot.press('q')
    assert app.return_code == 1
