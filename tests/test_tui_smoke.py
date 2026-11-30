# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Boot the TUI, visit the main screens, quit — the check run by tools/test_textual_versions.sh."""
import pytest

from dirrift.app import DirRift
from dirrift.cli import parse_args
from dirrift.file_ops import FileOps
from dirrift.session import Config, ComparisonSession

SCAN_TIMEOUT_TICKS = 200          # x 0.05 s


@pytest.mark.asyncio
async def test_app_boots_and_quits(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir(); b.mkdir()
    (a / 'x.txt').write_text('one')
    (b / 'x.txt').write_text('two')

    cfg = Config.from_args(parse_args([str(a), str(b)]))
    app = DirRift(ComparisonSession(cfg), FileOps(dry_run=True))
    async with app.run_test() as pilot:
        for _ in range(SCAN_TIMEOUT_TICKS):     # one pause was not enough on a slow machine:
            await pilot.pause(0.05)              # q before the scan ends exits with 2
            if app._scan_done and not app._busy:
                break
        await pilot.press('?')          # HelpScreen
        await pilot.press('escape')
        await pilot.press('t')          # tree mode
        await pilot.press('i')          # toggle identical
        await pilot.press('q')
    assert app.return_code == 1         # differences found — catches the exit-code trap
