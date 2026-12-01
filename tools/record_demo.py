#!/usr/bin/env python3
# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""Record ``docs/demo.gif``: dirrift on the demo trees, driven headless.

The app runs in Textual's test harness on two throw-away trees built by
``tools/make_demo.py``.  After each step the screen is exported as SVG,
rendered to PNG by Chromium (Playwright) with a caption card under it and
appended to the GIF, so the recording is reproducible and needs no terminal,
no VHS and no screen.  The window has Ubuntu's buttons, and the command that
was run as its title.

Needs: playwright with Chromium installed, Pillow.  The trees are built in
``/tmp/dirrift_demo`` (refused if it exists) and removed afterwards; the
actions shown really run there.  Nothing else is touched.

    python tools/record_demo.py                    # writes docs/demo.gif
    python tools/record_demo.py -o /tmp/demo.gif
"""
from __future__ import annotations

import argparse
import asyncio
import io
import random
import re
import shlex
import shutil
import sys
import tempfile
from dataclasses import dataclass
from functools import partial
from html import escape
from pathlib import Path

from rich.color import Color
from rich.style import Style

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from dirrift.app import DirRift  # noqa: E402  (needs the repo on sys.path)
from dirrift.cli import parse_args  # noqa: E402
from dirrift.file_ops import FileOps  # noqa: E402
from dirrift.model import STATUS_ICON, STATUS_STYLE, FileStatus  # noqa: E402
from dirrift.session import ComparisonSession, Config  # noqa: E402
from dirrift.styling import sty  # noqa: E402
from tools.make_demo import apply_differences, build_tree  # noqa: E402

TERMINAL_SIZE = (120, 32)             # columns, rows
SMALL_AUDIO = (2_000, 8_000)          # bytes per fake track: the scan is instant
DIFFERENCES_SEED = 42                 # same seed as the demo fixture: same rows every time
SCAN_TIMEOUT_S = 30
SHORT_S, MEDIUM_S, LONG_S, READ_S = 0.5, 1.4, 2.6, 4.0      # READ_S: a new caption needs time to be read
HELP_S = 4.0                          # each page of the reference: time to glance at it
CLOSING_S = 6.0                       # the last card lists several options: the longest to read
DEFAULT_OUTPUT = REPO / 'docs' / 'demo.gif'
DEMO_BASE = Path(tempfile.gettempdir()) / 'dirrift_demo'     # shown in the header: a readable path
GIF_COLOURS = 256                      # the most a GIF frame can hold: fewer merged the diff's red into its orange
GIF_WIDTH_PX = 1280                    # the screen is a scalable SVG: this sets the size of the GIF
N_SECTIONS = 5
TEXT_DIFF_TOOL = 'diff'               # the built-in diff: shown inside the app, same output on every machine

LEGEND = (                            # (status, what it means) in the order the table sorts them
    (FileStatus.DIFFERENT,  'differs'),
    (FileStatus.LEFT_ONLY,  'only on the left'),
    (FileStatus.RIGHT_ONLY, 'only on the right'),
    (FileStatus.IDENTICAL,  'identical (hidden: `i` shows them)'),
    (FileStatus.ERROR,      'could not be compared'),
)

CAPTION_CSS_TEMPLATE = """
body    { margin: 0; }
#frame  { display: inline-block; padding: 26px; background: #2b2d42; }
#frame svg { display: block; width: %dpx; filter: drop-shadow(0 10px 24px rgba(0, 0, 0, .6)); }
#card   { position: relative; margin: -6px auto 0; width: fit-content; min-width: 640px; height: 84px;
          box-sizing: border-box; padding: 12px 26px; border-radius: 14px; background: #fff;
          display: flex; flex-direction: column; justify-content: center; gap: 6px;
          font-family: Inter, 'DejaVu Sans', sans-serif;
          box-shadow: 0 14px 36px rgba(0, 0, 0, .55), 0 2px 6px rgba(0, 0, 0, .4); }
.top    { display: flex; align-items: center; gap: 12px; }
.step   { font-weight: 800; font-size: 15px; letter-spacing: .05em; padding: 3px 10px; border-radius: 999px;
          background: #ffb020; color: #1a1200; }
.title  { font-weight: 700; font-size: 24px; color: #111318; }
.detail { font-size: 17px; color: #4a4f5c; }
kbd     { font-family: 'DejaVu Sans Mono', monospace; font-size: 15px; font-weight: 700; padding: 0 7px;
          border-radius: 5px; background: #f1f2f5; color: #111; border: 1px solid #c9ccd4;
          box-shadow: 0 2px 0 #c9ccd4; }
.legend { display: flex; align-items: center; gap: 10px; font-size: 15px; color: #4a4f5c; }
.status { font-family: 'DejaVu Sans Mono', monospace; font-weight: 700; background: #1e1e1e; padding: 1px 7px;
          border-radius: 5px; margin-right: 5px; }
"""
CAPTION_CSS = CAPTION_CSS_TEMPLATE % GIF_WIDTH_PX
MACOS_BUTTONS = re.compile(r'<g transform="translate\([\d.]+,\s*[\d.]+\)">\s*(?:<circle [^>]*/>\s*){3}</g>')
WINDOW_WIDTH = re.compile(r'<rect fill="[^"]*" stroke="[^"]*" stroke-width="1" x="1" y="1" width="([\d.]+)"')
UBUNTU_BUTTONS = '''<g transform="translate({right},22)" stroke="#c5c8c6" stroke-width="1.6" fill="none">
  <line x1="-76" y1="5" x2="-66" y2="5"/>
  <rect x="-43" y="-5" width="10" height="10"/>
  <circle cx="0" cy="0" r="10" fill="#e95420" stroke="none"/>
  <path d="M -4 -4 L 4 4 M 4 -4 L -4 4" stroke="#fff" stroke-width="1.8"/>
</g>'''                                                     # minimise, maximise, the orange close button, at the right
BUTTON_MARGIN_PX = 24


@dataclass(frozen=True)
class Caption:
    """The text in the bar under the app.  Backquoted words in *detail* are drawn as keys."""
    title: str
    detail: str = ''
    step: int | None = None                                    # None: not one of the numbered sections
    legend: tuple[tuple[str, str, str], ...] = ()              # (status label, colour, meaning)

    def html(self) -> str:
        step = f'<span class="step">{self.step} / {N_SECTIONS}</span>' if self.step else ''
        top = f'<div class="top">{step}<span class="title">{escape(self.title)}</span></div>'
        if self.legend:
            items = ''.join(f'<span><span class="status" style="{colour}">{escape(label)}</span>'
                            f'{_keys_as_kbd(escape(meaning))}</span>' for label, colour, meaning in self.legend)
            return f'{top}<div class="legend">{items}</div>'
        return f'{top}<div class="detail">{_keys_as_kbd(escape(self.detail))}</div>'


def _keys_as_kbd(text: str) -> str:
    """Turn every `x` in *text* into <kbd>x</kbd>."""
    parts = text.split('`')
    return ''.join(f'<kbd>{part}</kbd>' if i % 2 else part for i, part in enumerate(parts))


def status_legend(app: DirRift) -> tuple[tuple[str, str, str], ...]:
    """Each status as the table draws it: its label, its CSS colour in the app's theme, what it means.

    The colours are worked out from the app's own styles, so the legend follows any change to them.
    A style with no colour ('dim') is drawn in the default text colour at half strength.
    """
    legend = []
    for status, meaning in LEGEND:
        style = Style.parse(sty(STATUS_STYLE[status]))
        colour = style.color or Color.from_triplet(app.ansi_theme.foreground_color)
        css = f'color: {colour.get_truecolor(app.ansi_theme).hex}' + ('; opacity: .55' if style.dim else '')
        legend.append((STATUS_ICON[status].strip(), css, meaning))
    return tuple(legend)


def with_ubuntu_window_buttons(svg: str) -> str:
    """Replace the macOS dots Rich draws on the left of its window by Ubuntu's buttons on the right."""
    width = float(WINDOW_WIDTH.search(svg).group(1))
    return MACOS_BUTTONS.sub(UBUNTU_BUTTONS.format(right=width - BUTTON_MARGIN_PX), svg, count=1)


def build_demo_trees(base: Path) -> tuple[Path, Path]:
    left, right = base / 'music_laptop', base / 'music_nas'
    build_tree(left, salt='shared', audio_size_range=SMALL_AUDIO)
    shutil.copytree(left, right)
    apply_differences(left, right, random.Random(DIFFERENCES_SEED))
    return left, right


def _is_text_file_that_differs(item) -> bool:
    return getattr(item, 'status', None) is FileStatus.DIFFERENT and item.rel_path.endswith('.json')


class Recorder:
    """Presses keys in the running app and keeps one SVG frame per step, with the caption shown under it."""

    def __init__(self, app: DirRift, pilot, window_title: str) -> None:
        self.app, self.pilot, self.window_title = app, pilot, window_title
        self.caption = Caption('')
        self.frames: list[tuple[str, float, Caption]] = []     # (svg, seconds on screen, caption)

    async def snap(self, hold_s: float) -> None:
        await self.pilot.pause()
        screen = self.app.export_screenshot(title=self.window_title)
        self.frames.append((with_ubuntu_window_buttons(screen), hold_s, self.caption))

    async def section(self, caption: Caption, hold_s: float = READ_S) -> None:
        """Change the caption and hold the unchanged screen long enough to read it."""
        self.caption = caption
        await self.snap(hold_s)

    async def press(self, *keys: str, hold_s: float = SHORT_S) -> None:
        for key in keys:
            await self.pilot.press(key)
            await self.snap(hold_s)

    async def wait_until_idle(self) -> None:
        for _ in range(int(SCAN_TIMEOUT_S / 0.05)):
            await self.pilot.pause(0.05)
            if self.app._scan_done and not self.app._busy:
                return
        raise TimeoutError('the scan did not finish')

    async def go_to(self, wanted, hold_s: float = MEDIUM_S) -> None:
        """Put the cursor on the first visible row that is *wanted*: one frame, not one per row.

        *wanted* is a FileStatus, or a function that takes a row and says whether it is the one.
        """
        if isinstance(wanted, FileStatus):
            wanted = partial(_has_status, status=wanted)
        target = next(i for i, item in enumerate(self.app._visible) if wanted(item))
        self.app.query_one('DataTable').move_cursor(row=target)
        await self.snap(hold_s)

    async def click(self, selector: str, hold_s: float) -> None:
        await self.pilot.click(selector)
        await self.snap(hold_s)

    async def pick_diff_tool(self, tool: str, hold_s: float) -> None:
        """Highlight *tool* in the dialog's list, which also writes it in the command field."""
        tools = self.app.screen.query_one('#dt-list')
        tools.index = next(i for i, item in enumerate(tools.children) if item.name == tool)
        await self.snap(hold_s)

    async def confirm(self, hold_s: float) -> None:
        await self.pilot.click('#confirm')
        await self.wait_until_idle()
        await self.snap(hold_s)


def _has_status(item, status: FileStatus) -> bool:
    return getattr(item, 'status', None) is status


async def record(left: Path, right: Path) -> list[tuple[str, float, Caption]]:
    argv = [str(left), str(right), '-H', 'md5']
    session = ComparisonSession(Config.from_args(parse_args(argv)))
    app = DirRift(session, FileOps(dry_run=False))
    async with app.run_test(size=TERMINAL_SIZE) as pilot:
        rec = Recorder(app, pilot, window_title=shlex.join(['dirrift', *argv]))      # the command that was run
        await rec.wait_until_idle()
        await rec.section(Caption('dirrift compares two folders file by file',
                                  'Here: a music library on a laptop (left) and its copy on a NAS (right)'))
        await rec.section(Caption('Only the differences are listed', legend=status_legend(app)), hold_s=5.0)

        await rec.section(Caption('Copy to the missing side', step=1,
                                  detail='`c` copies a file that exists on one side only. It never replaces a file.'),
                          hold_s=MEDIUM_S)
        await rec.go_to(FileStatus.LEFT_ONLY)
        await rec.press('c', hold_s=LONG_S)                      # the dialog
        await rec.confirm(MEDIUM_S)

        await rec.section(Caption('See what changed', step=2,
                                  detail='`o` on a text file that differs shows a diff of the two versions'),
                          hold_s=MEDIUM_S)
        await rec.go_to(_is_text_file_that_differs)
        await rec.press('o', hold_s=SHORT_S)                     # pick a diff tool
        await rec.pick_diff_tool(TEXT_DIFF_TOOL, hold_s=MEDIUM_S)
        await rec.click('#launch', hold_s=READ_S)                # the diff
        await rec.press('escape', hold_s=SHORT_S)

        await rec.section(Caption('Keep both versions', step=3,
                                  detail='`b` keeps both: the dialog shows the names it will create'),
                          hold_s=MEDIUM_S)
        await rec.go_to(FileStatus.DIFFERENT)
        await rec.press('b', hold_s=READ_S)
        await rec.press('escape', hold_s=SHORT_S)

        await rec.section(Caption('Tree view', step=4,
                                  detail='`i` lists identical files too, `t` shows a tree, '
                                         '`←` and `→` fold and unfold a directory'),
                          hold_s=MEDIUM_S)
        await rec.press('i', hold_s=MEDIUM_S)
        await rec.press('t', hold_s=LONG_S)
        await rec.press('g', hold_s=SHORT_S)
        await rec.press('j', 'j', hold_s=SHORT_S)
        await rec.press('left', hold_s=MEDIUM_S)
        await rec.press('right', hold_s=MEDIUM_S)

        await rec.section(Caption('Delete a duplicate', step=5,
                                  detail='`d` deletes from one side. The dialog says which files still have a copy '
                                         'and which would be gone for good.'),
                          hold_s=MEDIUM_S)
        await rec.go_to(FileStatus.IDENTICAL)
        await rec.press('d', hold_s=READ_S)
        await rec.confirm(LONG_S)

        await rec.section(Caption('Every key, one press away',
                                  '`?` opens the keyboard reference: `←` `→` turn the page, any other key closes it'),
                          hold_s=MEDIUM_S)
        await rec.press('question_mark', hold_s=HELP_S)
        await rec.press('right', hold_s=HELP_S)
        await rec.press('escape', hold_s=SHORT_S)

        await rec.section(Caption('Also on the command line',
                                  '`--report` for scripts (exit code 0, 1 or 2)  ·  `--cache` for very large trees  ·  '
                                  '`-j` threads  ·  `-n` read-only'), hold_s=CLOSING_S)
        await pilot.press('q')
    return rec.frames


def render(frames: list[tuple[str, float, Caption]], output: Path) -> None:
    from PIL import Image
    from playwright.sync_api import sync_playwright

    images, durations_ms = [], []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(device_scale_factor=1)
        for svg, hold_s, caption in frames:
            page.set_content(f'<html><style>{CAPTION_CSS}</style><body>'
                             f'<div id="frame">{svg}<div id="card">{caption.html()}</div></div></body></html>')
            png = page.locator('#frame').screenshot()
            images.append(Image.open(io.BytesIO(png)).convert('RGB'))
            durations_ms.append(int(hold_s * 1000))
        browser.close()

    palette = _shared_palette(images)
    paletted = [img.quantize(palette=palette, dither=Image.Dither.NONE) for img in images]
    output.parent.mkdir(parents=True, exist_ok=True)
    paletted[0].save(output, save_all=True, append_images=paletted[1:], duration=durations_ms,
                     loop=0, optimize=True)


def _shared_palette(images):
    """One palette for every frame, built from all of them: a colour seen in one frame only is kept."""
    from PIL import Image
    width, height = images[0].size
    sheet = Image.new('RGB', (width, height * len(images)))
    for i, img in enumerate(images):
        sheet.paste(img, (0, i * height))
    return sheet.quantize(colors=GIF_COLOURS)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('-o', '--output', type=Path, default=DEFAULT_OUTPUT)
    opts = p.parse_args(argv)
    if DEMO_BASE.exists():
        sys.exit(f'{DEMO_BASE} already exists; remove it first (this script never deletes what it did not create)')
    try:
        left, right = build_demo_trees(DEMO_BASE)
        frames = asyncio.run(record(left, right))
    finally:
        shutil.rmtree(DEMO_BASE, ignore_errors=True)
    render(frames, opts.output)
    print(f'{opts.output}: {len(frames)} frames, {opts.output.stat().st_size / 1e6:.1f} MB')


if __name__ == '__main__':
    main()
