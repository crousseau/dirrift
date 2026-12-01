# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""The keyboard reference (?): every line can be read, whole, on an ordinary terminal."""
from __future__ import annotations

import html
import re
from collections import defaultdict
from pathlib import Path

import pytest
from rich.text import Text

from dirrift import app as app_module
from dirrift.app import DirRift
from dirrift.cli import parse_args
from dirrift.file_ops import FileOps
from dirrift.screens import HelpScreen
from dirrift.session import ComparisonSession, Config

pytestmark = pytest.mark.asyncio

SCAN_TIMEOUT_TICKS = 200          # x 0.05 s
TERMINALS = [(120, 32), (80, 24)]
SMALL_TERMINAL = (80, 16)         # shorter than either page: they have to scroll
MAX_PAGE_TURNS = 5
MAX_SCROLL_STEPS = 20
TITLE = 'Keyboard Reference'
SCREEN_TEXT = re.compile(r'<text class="[^"]*" x="([\d.]+)" y="([\d.]+)"[^>]*>([^<]*)</text>')


def _reference_lines() -> list[str]:
    """Every non-blank line of the reference, as it reads on screen (markup removed)."""
    text = '\n'.join(getattr(app_module, name) for name in dir(app_module) if name.startswith('HELP_')
                     and isinstance(getattr(app_module, name), str))
    return [line.strip() for line in Text.from_markup(text).plain.splitlines() if line.strip()]


def _screen_rows(app: DirRift) -> list[str]:
    """The text of each screen row, read from a screenshot."""
    rows = defaultdict(list)
    for x, y, text in SCREEN_TEXT.findall(app.export_screenshot()):
        rows[float(y)].append((float(x), html.unescape(text).replace('\xa0', ' ')))
    return [''.join(text for _, text in sorted(row)) for _, row in sorted(rows.items())]


async def _open_help(tmp_path: Path, pilot, app: DirRift) -> None:
    for _ in range(SCAN_TIMEOUT_TICKS):
        await pilot.pause(0.05)
        if app._scan_done and not app._busy:
            break
    await pilot.press('question_mark')
    await pilot.pause()
    assert isinstance(app.screen, HelpScreen)


def _app(tmp_path: Path) -> DirRift:
    left, right = tmp_path / 'l', tmp_path / 'r'
    left.mkdir(); right.mkdir()
    (left / 'f').write_text('one')
    (right / 'f').write_text('two')
    return DirRift(ComparisonSession(Config.from_args(parse_args([str(left), str(right)]))), FileOps(dry_run=True))


async def _everything_shown(app: DirRift, pilot) -> list[str]:
    """Rows seen while turning every page and scrolling each one to its end."""
    seen = []
    for _ in range(MAX_PAGE_TURNS):
        for _ in range(MAX_SCROLL_STEPS):
            seen += _screen_rows(app)
            await pilot.press('pagedown')
            await pilot.pause()
        seen += _screen_rows(app)
        await pilot.press('right')
        await pilot.pause()
        if not isinstance(app.screen, HelpScreen):
            break
    return seen


@pytest.mark.parametrize('size', TERMINALS)
async def test_every_line_of_the_reference_can_be_read_whole(tmp_path, size):
    app = _app(tmp_path)
    async with app.run_test(size=size) as pilot:
        await _open_help(tmp_path, pilot, app)
        seen = await _everything_shown(app, pilot)
    missing = [line for line in _reference_lines() if not any(line in row for row in seen)]
    assert not missing, f'not shown on one row: {missing}'


async def test_the_title_is_shown_once(tmp_path):
    app = _app(tmp_path)
    async with app.run_test(size=TERMINALS[0]) as pilot:
        await _open_help(tmp_path, pilot, app)
        assert sum(row.count(TITLE) for row in _screen_rows(app)) == 1


async def test_left_and_right_turn_the_page_and_the_dots_follow(tmp_path):
    app = _app(tmp_path)
    async with app.run_test(size=TERMINALS[0]) as pilot:
        await _open_help(tmp_path, pilot, app)
        assert '● ○' in '\n'.join(_screen_rows(app))
        await pilot.press('right')
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        assert '○ ●' in '\n'.join(_screen_rows(app))
        await pilot.press('left')
        await pilot.pause()
        assert '● ○' in '\n'.join(_screen_rows(app))


async def test_a_page_taller_than_the_terminal_scrolls_instead_of_closing(tmp_path):
    app = _app(tmp_path)
    async with app.run_test(size=SMALL_TERMINAL) as pilot:
        await _open_help(tmp_path, pilot, app)
        page = app.screen.query_one('#help-page')
        assert page.max_scroll_y > 0
        await pilot.press('end')
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        assert page.scroll_y == page.max_scroll_y


async def test_any_other_key_closes_it(tmp_path):
    app = _app(tmp_path)
    async with app.run_test(size=TERMINALS[0]) as pilot:
        await _open_help(tmp_path, pilot, app)
        await pilot.press('x')
        await pilot.pause()
        assert not isinstance(app.screen, HelpScreen)
