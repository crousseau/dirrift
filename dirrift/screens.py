# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""Reusable TUI screens, overlays and modal dialogs.

Modal dialogs
-------------
``HelpScreen``       — keybinding reference in pages: ← → turn, ↑ ↓ scroll, any other key closes
``ConfirmScreen``    — yes/no dialog with optional scrollable file list
``LoadingScreen``    — non-interactive overlay with spinner
``InputModal``       — single-line text input (search, filter)

Overlays
--------
``ScanOverlay``      — semi-transparent progress overlay for scan/hash/batch ops

Diff screens
------------
``DiffToolScreen``   — pick or type a diff command, shows available tools
``DiffOutputScreen`` — scrollable syntax-highlighted unified diff output
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from rich.syntax import Syntax
from rich.cells import cell_len
from rich.text import Text

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll, ScrollableContainer
from textual.screen import ModalScreen
from textual.widgets import Button, Label, Static, Input, LoadingIndicator, ListView, ListItem

from dirrift.file_diffs import find_diff_tool, available_diff_tools
from dirrift.styling import Sty, styled, pygments_theme, as_plain
from dirrift.utils import fmt_size

MAX_SHOWN_PATHS = 200


class HelpScreen(ModalScreen):
    """Keyboard reference, one page at a time.

    ← / → turn the page; ↑ ↓ PgUp PgDn Home End scroll a page taller than the
    terminal; any other key closes.  The dots under the page show which page is open.
    """
    DEFAULT_CSS = '''
    HelpScreen  { align: center middle; }
    #help-box   { background: $surface; border: round $accent; padding: 0 2;
                  width: auto; max-width: 100%; height: auto; }
    #help-title { text-style: bold; margin: 1 0; }
    #help-page  { width: auto; height: auto; scrollbar-size-vertical: 1; }
    #help-text  { width: auto; }
    #help-dots  { width: 100%; content-align: center middle; margin-top: 1; }
    #help-foot  { color: $text-muted; margin-bottom: 1; }
    '''
    TITLE = 'dirrift — Keyboard Reference'
    FOOTER = '← → turn the page   ↑ ↓ scroll   any other key closes'
    ROWS_AROUND_THE_PAGE = 10           # border 2, title 3, dots 2, footer 2, one free row of screen
    COLUMNS_AROUND_THE_PAGE = 8         # border 2, padding 4, scrollbar 1, one free column of screen
    PAGE_TURN = {'left': -1, 'right': +1}

    def __init__(self, pages: tuple[str, ...]) -> None:
        super().__init__()
        self._pages = pages
        self._current = 0
        self._widest_line = max(cell_len(line) for page in pages for line in Text.from_markup(page).plain.splitlines())

    def compose(self) -> ComposeResult:
        with Vertical(id='help-box'):
            yield Static(self.TITLE, id='help-title')
            with VerticalScroll(id='help-page', can_focus=False):
                yield Static(self._pages[0], id='help-text')
            yield Static(self._dots(), id='help-dots')
            yield Static(self.FOOTER, id='help-foot')

    def on_mount(self) -> None:
        self._fit_to_terminal()

    def on_resize(self) -> None:
        self._fit_to_terminal()

    def _fit_to_terminal(self) -> None:
        """As wide as the widest line, as tall as the terminal allows; beyond that the page scrolls."""
        page = self.query_one('#help-page', VerticalScroll)
        page.styles.max_height = max(1, self.app.size.height - self.ROWS_AROUND_THE_PAGE)
        width = min(self._widest_line, self.app.size.width - self.COLUMNS_AROUND_THE_PAGE)
        self.query_one('#help-text', Static).styles.width = max(1, width)

    def _dots(self) -> str:
        """'● ○' on the first of two pages, '○ ●' on the second."""
        return ' '.join(styled('●', Sty.ACCENT) if i == self._current else '○' for i in range(len(self._pages)))

    def _scrolling(self) -> dict[str, Callable[..., object]]:
        page = self.query_one('#help-page', VerticalScroll)
        return {'up': page.scroll_up, 'down': page.scroll_down, 'pageup': page.scroll_page_up,
                'pagedown': page.scroll_page_down, 'home': page.scroll_home, 'end': page.scroll_end}

    def on_key(self, event: events.Key) -> None:
        event.stop()
        if event.key in self.PAGE_TURN:
            self._turn_page(self.PAGE_TURN[event.key])
        elif event.key in self._scrolling():
            self._scrolling()[event.key](animate=False)
        else:
            self.dismiss()

    def _turn_page(self, step: int) -> None:
        self._current = min(max(self._current + step, 0), len(self._pages) - 1)
        self.query_one('#help-text', Static).update(self._pages[self._current])
        self.query_one('#help-dots', Static).update(self._dots())
        self.query_one('#help-page', VerticalScroll).scroll_home(animate=False)


class ConfirmScreen(ModalScreen):
    """Generic yes/no confirmation dialog for delete, copy, batch ops."""
    DEFAULT_CSS = '''
    ConfirmScreen { align: center middle; }
    #dialog    { background: $surface; border: double $warning; padding: 1 3;
                 width: 90; max-width: 95%; height: auto; max-height: 80vh; }
    #detail    { color: $warning; margin: 1 0; }
    #file-list { height: auto; max-height: 20; border: solid $primary-darken-2;
                 margin: 1 0; padding: 0 1; overflow-y: auto; }
    #file-list Static { color: $text-muted; }
    #buttons   { align-horizontal: right; margin-top: 1; }
    #total { color: $text; margin: 0 0 1 0; }
    Button     { margin-left: 2; }
    '''
    BINDINGS = [Binding('escape', 'dismiss_false', 'Cancel')]

    def __init__(self, title: str, detail: str = '', action: str = 'Confirm',
                 paths: list[str] | None = None, total_bytes: int | None = None,
                 show_cancel: bool = True) -> None:
        super().__init__()
        self._title = title
        self._detail = detail
        self._action_label = action
        self._paths = paths or []
        self._total_bytes = total_bytes
        self._show_cancel = show_cancel

    def compose(self) -> ComposeResult:
        with Vertical(id='dialog'):
            yield Label(f'⚠  {self._title}')
            if self._detail:
                yield Static(self._detail, id='detail', markup=False)
            if self._total_bytes is not None:
                yield Label(f'{len(self._paths):,} item(s), {fmt_size(self._total_bytes)}', id='total')
            if self._paths:
                with ScrollableContainer(id='file-list'):
                    for p in self._paths[:MAX_SHOWN_PATHS]:
                        yield Static(str(p), markup=False)
                    if len(self._paths) > MAX_SHOWN_PATHS:
                        hidden = len(self._paths) - MAX_SHOWN_PATHS
                        yield Static(f'… and {hidden:,} more (not shown)', markup=False)
            with Horizontal(id='buttons'):
                if self._show_cancel:
                    yield Button('Cancel', id='cancel', variant='default')
                yield Button(self._action_label, id='confirm',
                             variant='error' if self._show_cancel else 'primary')

    def on_mount(self) -> None:
        """Focus the non-destructive button: Enter must never delete anything."""
        target = '#cancel' if self._show_cancel else '#confirm'
        self.query_one(target, Button).focus()

    @on(Button.Pressed, '#confirm')
    def _yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, '#cancel')
    def _no(self) -> None:
        self.dismiss(False)

    def action_dismiss_false(self) -> None:
        self.dismiss(False)

class LoadingScreen(ModalScreen):
    """Non-interactive overlay shown during long operations."""
    DEFAULT_CSS = '''
    LoadingScreen { align: center middle; }
    #loading-box  { background: $surface; border: round $accent;
                    padding: 1 3; width: 50; height: auto; text-align: center; }
    #loading-msg  { margin-bottom: 1; }
    LoadingIndicator { height: 3; }
    '''

    def __init__(self, message: str = 'Loading…') -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        with Vertical(id='loading-box'):
            yield Static(f'⏳  {self._message}', id='loading-msg')
            yield LoadingIndicator()

    def update_message(self, msg: str) -> None:
        self.query_one('#loading-msg', Static).update(f'⏳  {msg}')


class InputModal(ModalScreen[str]):
    """Reusable single-line input modal."""
    BINDINGS = [Binding('escape', 'cancel', 'Cancel')]

    DEFAULT_CSS = '''
    InputModal { align: center middle; }
    InputModal > Vertical { width: 60; height: auto; border: thick $accent; padding: 1 2; background: $surface; }
    '''

    def __init__(self, title: str, current: str = '', hint: str = '') -> None:
        super().__init__()
        self._title = title
        self._current = current
        self._hint = hint

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(f'[b]{self._title}[/b]')
            yield Input(value=self._current, placeholder='pattern…', id='modal_input')
            yield Static(f'[dim]{self._hint}[/dim]')

    def on_mount(self) -> None:
        self.query_one('#modal_input', Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(self._current)


class ScanOverlay(Vertical):
    """Semi-transparent overlay shown during scanning."""
    DEFAULT_CSS = '''
    ScanOverlay {display: none; width: 100%; height: 100%; layer: overlay; align: center middle;
                 background: $surface 80%;}
    #scan-box {width: auto; min-width: 70; max-width: 90%; height: auto;
               border: round $accent; background: $surface; padding: 1 3; align: center middle;}
    #scan-title   { text-align: center; width: 100%; margin-bottom: 1; text-style: bold; color: $text; }
    #scan-bar     { text-align: center; width: 100%; color: $text; }
    #scan-detail  { text-align: center; width: 100%; color: $text-muted; }
    #scan-box LoadingIndicator { height: 3; min-height: 3; width: 100%; }
    '''

    def compose(self) -> ComposeResult:
        with Vertical(id='scan-box'):
            yield Static('⏳ Scanning…', id='scan-title')
            yield Static('', id='scan-bar')
            yield Static('', id='scan-detail')
            yield LoadingIndicator()

    def set_phase(self, title: str, bar: str = '', detail: str = '') -> None:
        self.query_one('#scan-title', Static).update(title)
        self.query_one('#scan-bar', Static).update(bar)
        self.query_one('#scan-detail', Static).update(detail)


class DiffToolScreen(ModalScreen[str | None]):
    """Pick or type a diff tool, then launch it against two files."""
    BINDINGS = [Binding('escape', 'cancel', 'Cancel')]
    DEFAULT_CSS = '''
    DiffToolScreen { align: center middle; }
    #dt-dialog { background: $surface; border: round $accent; padding: 1 3; width: 70; height: auto; }
    #dt-list   { height: auto; max-height: 8; border: solid $primary-darken-2; margin: 1 0; }
    #buttons   { align-horizontal: right; margin-top: 1; }
    Button     { margin-left: 2; }
    '''

    def __init__(self, left: Path, right: Path) -> None:
        super().__init__()
        self._left  = left
        self._right = right
        self._auto  = find_diff_tool()
        self._tools = available_diff_tools()

    def compose(self) -> ComposeResult:
        auto_label = f'auto: {self._auto}' if self._auto else 'auto (none found)'
        with Vertical(id='dt-dialog'):
            yield Static(f'{styled("Diff:", Sty.ACCENT)} '
                         f'{as_plain(self._left.name)}  ↔  {as_plain(self._right.name)}')
            yield Input(value=self._auto or '', placeholder='diff command…', id='dt-input')
            if self._tools:
                yield Static(styled('Available tools (click to select):', Sty.MUTED))
                yield ListView(ListItem(Label(auto_label), name=self._auto or ''),
                               *[ListItem(Label(t), name=t) for t in self._tools],
                               id='dt-list')
            with Horizontal(id='buttons'):
                yield Button('Cancel', id='cancel', variant='default')
                yield Button('Launch', id='launch', variant='primary')

    def on_mount(self) -> None:
        self.query_one('#dt-input', Input).focus()

    @on(ListView.Selected, '#dt-list')
    @on(ListView.Highlighted, '#dt-list')
    def _pick(self, event: ListView.Selected | ListView.Highlighted) -> None:
        """Update input as list cursor moves; either arrow keys or click."""
        if event.item is None:
            return
        self.query_one('#dt-input', Input).value = event.item.name or ''

    @on(Button.Pressed, '#launch')
    def _launch(self) -> None:
        self.dismiss(self.query_one('#dt-input', Input).value.strip() or None)

    @on(Button.Pressed, '#cancel')
    def action_cancel(self) -> None:
        self.dismiss(None)


class DiffOutputScreen(ModalScreen):
    """Scrollable syntax-highlighted diff output."""
    BINDINGS = [Binding('q', 'dismiss', 'Close'), Binding('escape', 'dismiss', 'Close')]
    DEFAULT_CSS = '''
    DiffOutputScreen { align: center middle; }
    #diff-outer  { width: 95%; height: 85vh; border: round $accent; background: $surface; padding: 0 1; }
    #diff-scroll { height: 1fr; }
    '''

    def __init__(self, content: str, left: Path, right: Path) -> None:
        super().__init__()
        self._content = content
        self._left    = left
        self._right   = right

    def compose(self) -> ComposeResult:
        n_lines = self._content.count('\n')
        header  = (f'{as_plain(self._left.name, Sty.ST_LEFT)}  ↔  {as_plain(self._right.name, Sty.ST_RIGHT)}'
                   f'  {styled(f"{n_lines} lines", Sty.MUTED)}')
        syntax = Syntax(self._content, 'diff', theme=pygments_theme(self.app), line_numbers=True, word_wrap=False)
        with Vertical(id='diff-outer'):
            yield Static(header)
            with ScrollableContainer(id='diff-scroll'):
                yield Static(syntax)
            yield Static(as_plain('[q] close', Sty.MUTED))
