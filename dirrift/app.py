# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import re
import shlex
import subprocess
import threading
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Header, Static, DataTable, Footer

from dirrift.model import (FileEntry, DirNode, ViewMode, SORT_KEYS, FileStatus, STATUS_ORDER,
                           STATUS_STYLE, STATUS_ICON, COL_KEYS, BatchTask, Side, FileKind, SUMMARY_GLYPHS,
                           MutationRequirement)
from dirrift.file_ops import FileOps
from dirrift.summary import delete_breakdown, overwrite_warning, selection_notes, similarity_bar, subset_relation
from dirrift.file_diffs import is_text_file, _TUI_PROGS, _GUI_PROGS, builtin_diff
from dirrift.screens import (ScanOverlay, LoadingScreen, InputModal, HelpScreen, ConfirmScreen,
                             DiffToolScreen, DiffOutputScreen)
from dirrift.styling import set_theme, styled, Sty, sty, as_plain, fmt
from dirrift.utils import dbg, fmt_size, fmt_mtime, tagged_name, log_info, log_warning, log_error
from dirrift.exceptions import DirriftError, AliasError

if TYPE_CHECKING:
    from dirrift.session import ComparisonSession
    from dirrift.hashing import HashCache


HELP_BROWSING = '''\
[b]Navigation[/b]
  ↑ / k           move up
  ↓ / j           move down
  g / G           jump to top / bottom

[b]Selection[/b]
  space           toggle mark (dir: all children)
  Shift+↓ / J     mark + move down    (ranger)
  Shift+↑ / K     mark + move up      (ranger)
  u               unmark all

[b]Search & Filter[/b]
  /               search — jump to match  (vim/less)
  n / N           next / previous match
  f               filter — hide non-matching rows (htop)

[b]Display[/b]
  i               toggle hide/show same files
  t               toggle tree / list view
  s               cycle sort column
  S               reverse sort direction
'''

HELP_ACTIONS = '''\
[b]Actions[/b]  (marked rows, else current row)
[dim]  in tree mode a directory means all children[/dim]
  d               delete from LEFT
  D               delete from RIGHT
  c               copy to the side where it is missing
  <               keep RIGHT, overwrite left
  >               keep LEFT,  overwrite right
  b               keep both — .LEFT / .RIGHT, cross-copy
  o               open in diff tool (text files only)

[b]Tree mode[/b]
  ← / →           collapse (or parent) / expand
  E / C           expand all / collapse all

[b]Other[/b]
  r               re-scan both directories
  ?               this help
  q               quit

[dim]Every action confirms first, re-checks size and mtime,
and skips anything that changed.[/dim]
'''

HELP_PAGES = (HELP_BROWSING, HELP_ACTIONS)

STALE = '\x00stale:'  # Sentinel prefix for stale rows
ABORTED = '\x00aborted'  # Sentinel for tasks never attempted because the batch was stopped
_ACTIONABLE_KINDS = frozenset({FileKind.REGULAR, FileKind.SYMLINK})


class FileTable(DataTable):
    """The file table.  In tree mode, ← / → fold and unfold directories.

    DataTable binds ← / → itself (horizontal scrolling), and the focused widget's
    bindings win over the app's: bound on the app, the two keys never arrived.
    """
    BINDINGS = [
        Binding('left',  'app.collapse_node', 'Collapse', show=False),
        Binding('right', 'app.expand_node',   'Expand',   show=False),
    ]


class DirRift(App):
    """Textual app for parallel folder comparison with optional deletion.

    All disk mutations are delegated to ``FileOps``.
    """
    TITLE = 'DirRift'
    SUB_TITLE = 'parallel binary diff'

    CSS = '''
    Screen     { layers: base overlay; }
    #info_bar  { height: 2; background: $primary-darken-3; padding: 0 1; }
    #info_bar_paths { height: 1; content-align: left middle; }
    #info_bar_meta  { height: 1; content-align: left middle; background: $primary-darken-2; }
    #summary_bar { height: 1; background: $primary-darken-1; padding: 0 1; content-align: left middle; }
    DataTable  { height: 1fr; }
    '''

    BINDINGS = [
        Binding('d',                 'del_left',            'Del Left'),
        Binding('D',                 'del_right',           'Del Right'),
        Binding('c',                 'copy_missing',        'Copy→Missing'),
        Binding('less_than_sign',    'resolve_right',       '←Overwrite'),
        Binding('greater_than_sign', 'resolve_left',        '→Overwrite'),
        Binding('b',                 'keep_both',           'Keep Both'),
        Binding('o',                 'open_diff',           'Diff'),
        Binding('i',                 'toggle_same',         'Show/Hide ≡'),
        Binding('slash',             'search',              'Search'),
        Binding('f',                 'filter',              'Filter'),
        Binding('n',                 'search_next',         'Next match'),
        Binding('N',                 'search_prev',         'Prev match'),
        Binding('s',                 'sort_next',           'Sort'),
        Binding('r',                 'rescan',              'Rescan'),
        Binding('j',                 'cursor_down',         '↓',        show=False),
        Binding('k',                 'cursor_up',           '↑',        show=False),
        Binding('g',                 'goto_top',            'Top',      show=False),
        Binding('G',                 'goto_bottom',         'Bot',      show=False),
        Binding('J',                 'mark_down',           'Mark↓',    show=False),
        Binding('K',                 'mark_up',             'Mark↑',    show=False),
        Binding('shift+down',        'mark_down',           'Mark↓',    show=False),
        Binding('shift+up',          'mark_up',             'Mark↑',    show=False),
        Binding('S',                 'sort_reverse',        'Sort Rev', show=False),
        Binding('space',             'toggle_mark',         'Mark',     show=False),
        Binding('u',                 'unmark_all',          'Unmark',   show=False),
        Binding('t',                 'toggle_view',         'Tree/list'),
        Binding('E',                 'expand_all',          'Expand all', show=False),
        Binding('C',                 'collapse_all',        'Collapse all', show=False),
        Binding('question_mark',     'help',                '?'),
        Binding('q',                 'quit',                'Quit'),
    ]

    # ── init ──────────────────────────────────────────────────────────────
    def __init__(self, session: ComparisonSession, file_ops: FileOps) -> None:
        super().__init__()

        # ── collaborators ────────────────────────────────────────────────
        # The session owns configuration, scanners, cache and algorithm.
        # This class owns only what the user changes by pressing keys.
        self._session  = session
        self._cfg      = session.cfg
        self._file_ops = file_ops

        # ── run control (main thread only) ───────────────────────────────
        self._busy        = False             # a scan or batch is in flight
        self._scan_done   = False             # a comparison has completed → exit code is meaningful
        self._quit_warned = False             # q pressed once during a batch; the next q abandons it
        self._cancel      = threading.Event()
        self._cancel_lock = threading.Lock()

        # ── view state ───────────────────────────────────────────────────
        self._all:     list[FileEntry] = []
        self._visible: list[DirNode | FileEntry] = []
        self._view_mode  = ViewMode.LIST
        self._collapsed: set[str] = set()
        self._marked:    set[str] = set()     # rel_paths of marked rows
        self._sort_col   = 0                  # index into SORT_KEYS
        self._sort_rev   = False
        self._filter_pattern = ''
        self._search_pattern = ''
        # Seeded from config, then owned here: 'i' toggles it.
        self._show_same  = self._cfg.show_identical

        # ── sticky notices (survive summary-bar churn) ───────────────────
        self._cache_note: str | None = None

        log_info(f'init: L={self._cfg.left}  R={self._cfg.right}  '
            f'algo={self._session.algo}  workers={self._cfg.workers}  '
            f'dry_run={self._file_ops.dry_run}  cache={self._cfg.cache}')

    @property
    def left_dir(self) -> Path:
        return self._cfg.left

    @property
    def right_dir(self) -> Path:
        return self._cfg.right

    @property
    def _algo(self) -> str:
        """The algorithm actually in use — may have been adopted from the cache."""
        return self._session.algo

    @property
    def _deref(self) -> bool:
        return self._cfg.dereference

    @property
    def _prune_empty(self) -> bool:
        return self._cfg.prune_empty_dirs and not self._file_ops.dry_run

    @property
    def _tag_left(self) -> str:
        return self._cfg.tag_left

    @property
    def _tag_right(self) -> str:
        return self._cfg.tag_right

    @property
    def _n_workers(self) -> int:
        return self._cfg.workers

    def _claim(self, what: str) -> bool:
        """Take the single work slot, or explain why not.

        .. note::
            Main thread only.
        """
        if self._busy:
            self._set_summary(styled(f'busy — {what} refused', Sty.WARN))
            return False
        self._busy = True
        return True

    @staticmethod
    def _sum_sizes(sizes) -> int:
        """Total bytes, ignoring missing sides and the UNKNOWN_SIZE sentinel."""
        return sum(s for s in sizes if s is not None and s > 0)

    # ── layout ────────────────────────────────────────────────────────────
    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id='info_bar'):
            yield Static('', id='info_bar_paths')
            yield Static('', id='info_bar_meta')
        yield ScanOverlay(id='scan_overlay')
        yield FileTable(id='table', cursor_type='row', zebra_stripes=True)
        yield Static('Initialising…', id='summary_bar')
        yield Footer()

    # ── theme ─────────────────────────────────────────────────────────────
    def watch_dark(self, dark: bool) -> None:  # FIXME: check textual version and amend
        """React to Textual dark/light toggle."""
        set_theme('dark' if dark else 'light')
        if self._all:
            self._rebuild_table()
            self._show_summary()

    def _info_bar_paths(self) -> str:
        return (f'{styled("L:", Sty.ACCENT)} {as_plain(self.left_dir)}   '
                f'{styled("R:", Sty.ACCENT)} {as_plain(self.right_dir)}')

    def _info_bar_meta(self) -> str:
        parts = [styled(f'Hash algo: {self._algo}  {self._n_workers} threads', Sty.MUTED)]
        if self._file_ops.dry_run:
            parts.append(styled('DRY-RUN', Sty.ERR))
        if self._cfg.same_fs:
            parts.append(styled('SAME-FS', Sty.INFO))
        excluded = self._session.excl_left or self._session.excl_right
        if excluded:
            parts.append(fmt('OVERLAP (excluding {}/)', excluded.name, role=Sty.WARN))
        if self._cache_note:
            parts.append(styled('CACHE REJECTED', Sty.ERR))
        elif self._cache is not None:
            parts.append(styled(f'CACHE ({len(self._cache):,})', Sty.OK))
        if self._filter_pattern:
            parts.append(fmt('/{}/', self._filter_pattern, role=Sty.WARN))
        sort_name = SORT_KEYS[self._sort_col][1]
        sort_arrow = '▼' if self._sort_rev else '▲'
        parts.append(styled(f'sort: {sort_name} {sort_arrow}', Sty.MUTED))
        if self._cache is not None and self._cache.n_bad_rows:
            parts.append(styled(f'{self._cache.n_bad_rows:,} bad cache rows', Sty.WARN))
        if self._marked:
            parts.append(styled(f'{len(self._marked)} marked', Sty.ACCENT))
        return '   '.join(parts)

    def _refresh_info_bar(self) -> None:
        self.query_one('#info_bar_paths', Static).update(self._info_bar_paths())
        self.query_one('#info_bar_meta', Static).update(self._info_bar_meta())

    def _show_scan_overlay(self, msg: str = '⏳ Scanning…') -> None:
        overlay = self.query_one('#scan_overlay', ScanOverlay)
        overlay.set_phase(msg)
        overlay.styles.display = 'block'

    def _hide_scan_overlay(self) -> None:
        self.query_one('#scan_overlay', ScanOverlay).styles.display = 'none'

    def on_mount(self) -> None:
        self._refresh_info_bar()
        self._setup_columns()
        if self._claim('initial scan'):
            self._busy = True
            self._start_scan()

    @property
    def _cache(self) -> HashCache | None:
        """The session's cache, or None if absent or rejected.  Read-only —
        rejection goes through ``_cache_unusable`` so it cannot be silently reset."""
        return self._session.cache

    def _cache_stats(self, rich: bool = True) -> str:
        """Formatted cache hit/miss stats. Used in progress, summary, and debug."""
        if not self._cache:
            return ''
        h, m = self._cache.hits, self._cache.misses
        total = h + m
        if total == 0:
            return 'cache: no lookups'
        pairs = total // 2
        cached = h // 2
        pct = int(h / total * 100)
        if rich:
            return f'cache {styled(f"✓{cached}", Sty.OK)}/{pairs} pairs ({pct}%)'
        return f'cache ✓{cached}/{pairs} pairs ({pct}%)'

    def _cache_unusable(self, msg: str) -> None:
        """Drop the cache and stop retrying.  Main thread."""
        self._session.drop_cache(msg)          # also blocks reload on rescan
        self._cache_note = msg
        self._refresh_info_bar()
        self._set_summary(fmt('⚠ {}', msg, role=Sty.ERR))
        self.push_screen(ConfirmScreen('Cache not used — continuing without it',
                                       detail=msg, action='Continue', show_cancel=False))

    # ── background scan ───────────────────────────────────────────────────

    def _on_scan_failed(self, exc: BaseException) -> None:
        """A root became unreadable between runs — usually an unmount."""
        self._busy = False
        self._hide_scan_overlay()
        self._set_summary(fmt('⚠ scan failed: {}', exc, role=Sty.ERR))

    def _scan_notes(self, rich: bool = True) -> str:
        """Per-side counters from the two DirScanner objects."""
        left, right = self._session.left_scanner, self._session.right_scanner
        excl = left.n_excluded + right.n_excluded
        skip = left.n_skipped + right.n_skipped
        errs = left.n_errors + right.n_errors
        parts = []
        if excl:
            parts.append(styled(f'{excl:,} excluded', Sty.MUTED) if rich else f'{excl} excluded')
        if skip:
            parts.append(styled(f'{skip:,} not traversed', Sty.WARN) if rich else f'{skip} skipped')
        if errs:
            parts.append(styled(f'{errs:,} unreadable', Sty.ERR) if rich else f'{errs} errors')
        return '  '.join(parts)

    def _progress_throttled(self, every: float = 0.1):
        """Rate-limit UI updates.

        ``call_from_thread`` blocks the calling worker until the main thread has
        run the callback.  Firing it once per hashed file makes the hash pool
        wait on the UI at small-file speed.
        """
        last = [0.0]

        def _cb(done: int, total: int, current: str = '') -> None:
            now = time.monotonic()
            if done == total or now - last[0] >= every:
                last[0] = now
                self.call_from_thread(self._show_progress, done, total, current)

        return _cb

    @work(thread=True, exclusive=True, group='work')
    def _start_scan(self) -> None:
        """Scan both trees, hash, build the table.

        Worker thread.  Every UI touch goes through ``call_from_thread``; every
        piece of domain work goes through ``self._session``.
        """
        try:
            cancel = self._new_cancel_token()
            self._load_cache_step()
            self._resolve_algo_step()

            self.call_from_thread(self._show_scan_overlay, '⏳ Scanning directories…')
            self.call_from_thread(self._set_summary, '📁 Scanning both sides…')
            try:
                left, right = self._session.scan()
            except OSError as exc:
                self.call_from_thread(self._on_scan_failed, exc)
                return

            log_info(f'scanned: L={len(left)}  R={len(right)}  {self._scan_notes(rich=False)}')
            self._report_scan_counts(left, right)

            entries = self._session.compare(left, right,
                                            progress_cb=self._progress_throttled(),
                                            cancel=cancel)

            log_info(f'done: {len(entries)} entries  {self._cache_stats(rich=False)}')
            self.call_from_thread(self._on_scan_complete, entries)
        except Exception:
            # A worker that dies silently leaves _busy stuck and the overlay up.
            log_error('scan worker crashed:\n' + traceback.format_exc())
            self._safe_call(self._on_scan_failed, RuntimeError('internal error — see debug log'))

    def _load_cache_step(self) -> bool:
        """Open the cache.  Returns False if it is unusable.  Worker thread."""
        if self._cfg.cache is None or self._session.cache is not None:
            return True
        self.call_from_thread(self.push_screen,
                              LoadingScreen(f'Loading cache: {self._cfg.cache.name}…'))
        try:
            self._session.open_cache()
        except DirriftError as exc:
            self.call_from_thread(self._dismiss_loading, '')
            self.call_from_thread(self._cache_unusable, f'cache unusable: {exc}')
            return False
        except (UnicodeDecodeError, OSError) as exc:
            log_error('cache load failed:\n' + traceback.format_exc())
            self.call_from_thread(self._dismiss_loading, '')
            self.call_from_thread(self._cache_unusable, f'cache unreadable ({type(exc).__name__}): {exc}')
            return False

        n = len(self._session.cache) if self._session.cache else 0
        log_info(f'cache: {n:,} entries')
        if not n:
            log_warning('cache loaded but empty')
        self.call_from_thread(self._dismiss_loading, f'{n:,} cached hashes loaded')
        return True

    def _resolve_algo_step(self) -> None:
        """Settle on a hash algorithm.  Spot-checks read files, so: worker thread."""
        if self._session.cache is None:
            return
        try:
            warning = self._session.resolve_algo()
        except DirriftError as exc:
            self.call_from_thread(self._cache_unusable, str(exc))
            return
        except Exception as exc:
            log_error('cache algo check failed:\n' + traceback.format_exc())
            self.call_from_thread(self._cache_unusable,
                                  f'cache algorithm check failed ({type(exc).__name__}): {exc}')
            return
        if warning:
            log_warning(f'cache algo warning: {warning}')
        self.call_from_thread(self._refresh_info_bar)

    def _new_cancel_token(self) -> threading.Event:
        """Fresh token per run; setting the old one asks the previous worker to stop."""
        with self._cancel_lock:
            self._cancel.set()
            self._cancel = threading.Event()
            return self._cancel

    def _safe_call(self, fn, *args) -> None:
        """``call_from_thread`` that tolerates a shut-down or cancelled app."""
        try:
            self.call_from_thread(fn, *args)
        except Exception:  # FIXME: too broad
            dbg(f'call_from_thread({fn.__name__}) failed — app gone?')

    def _dismiss_loading(self, msg: str) -> None:
        """Pop the LoadingScreen and update status bar."""
        if isinstance(self.screen, LoadingScreen):
            self.pop_screen()
        self._set_summary(msg)
        self._refresh_info_bar()

    def _report_scan_counts(self, left, right) -> None:
        n = len(set(left) | set(right))
        nh = sum(1 for r in set(left) & set(right)
                 if left[r].kind is FileKind.REGULAR
                 and right[r].kind is FileKind.REGULAR
                 and left[r].size == right[r].size)
        note = self._scan_notes(rich=False)
        note_txt = f'  ({note})' if note else ''
        self.call_from_thread(self._set_summary, f'⚡ {n} paths — hashing {nh * 2} files '
                                                 f'({self._algo}, {self._n_workers} threads)…{note_txt}')

    def _show_progress(self, done: int, total: int, current: str = '') -> None:
        pct = int(done / total * 100) if total else 100
        bar = '█' * (pct // 2) + '░' * (50 - pct // 2)
        cache_str = f'  {self._cache_stats()}' if self._cache is not None else ''
        bar_text = as_plain(f'[{bar}] {pct:3d}%  {done}/{total}') + cache_str
        self._set_summary(f'⚡ {bar_text}  {as_plain(current, Sty.MUTED)}')
        self.query_one('#scan_overlay', ScanOverlay).set_phase(
            '⏳ Hashing in progress', bar_text, as_plain(current, Sty.MUTED))

    def _on_scan_complete(self, entries: list[FileEntry]) -> None:
        self._all = entries
        self._marked.clear()
        self._scan_done = True
        self._busy = False

        if self._cache is not None:
            err = self._cache.verify_integrity()
            if err:
                log_error(f'cache integrity check failed: {err}')
                self._cache_note = f'cache modified externally: {err}'
                self.push_screen(ConfirmScreen('Cache file changed while dirrift was running',
                                               detail=f'{err}\nDigests read from it may not describe the files on disk.',
                                               action='Continue', show_cancel=False))

        self._hide_scan_overlay()

        self._rebuild_table()
        try:
            cache_written = self._session.flush_cache()
        except (OSError, UnicodeError) as exc:  # avoid simple app crash on cache write failure
            log_error('cache write failed:\n' + traceback.format_exc())
            cache_written = 0
            self.push_screen(ConfirmScreen('Cache not written',
                                           detail=f'{exc}\nThe comparison is complete; only the cache update was lost.',
                                           action='OK', show_cancel=False))
        self._show_summary(cache_written)

    def _show_summary(self, cache_written: int = 0) -> None:
        c = Counter(e.status for e in self._all)
        total = len(self._all)
        parts: list[str] = []
        if self._file_ops.dry_run:
            parts.append(styled('DRY-RUN', Sty.ERR))
        parts.append(f'{styled(f"{total:,}", Sty.ACCENT)} files:')
        parts.extend([
            styled(f'≠ {c[FileStatus.DIFFERENT]}', Sty.ST_DIFF),
            styled(f'← {c[FileStatus.LEFT_ONLY]}', Sty.ST_LEFT),
            styled(f'→ {c[FileStatus.RIGHT_ONLY]}', Sty.ST_RIGHT),
            styled(f'≡ {c[FileStatus.IDENTICAL]}', Sty.ST_SAME),
        ])
        if c[FileStatus.ERROR]:
            parts.append(styled(f'✗ {c[FileStatus.ERROR]}', Sty.ST_ERROR))
        parts.append(self._similarity_bar(c, total))
        subset = self._subset_relation()
        if subset:
            parts.append(subset)
        if self._cache is not None:
            parts.append(self._cache_stats())
        if cache_written:
            parts.append(styled(f'+{cache_written} cached', Sty.OK))
        note = self._scan_notes()
        if note:
            parts.append(note)
        self._set_summary('  '.join(parts))

    @staticmethod
    def _similarity_bar(counts: Counter, total: int) -> str:
        """Colored proportional bar showing status breakdown — see ``summary``."""
        return similarity_bar(counts, total)

    # ── table ─────────────────────────────────────────────────────────────
    def _rebuild_table(self) -> None:
        t = self.query_one(DataTable)
        cursor_row = t.cursor_row if t.row_count > 0 else 0
        t.clear()

        if self._view_mode is ViewMode.TREE:
            items = self._build_tree_items()
            self._visible = items
            row_fn = self._tree_row
        else:
            self._visible = [e for e in self._all if self._show_same or e.status != FileStatus.IDENTICAL]
            if self._filter_pattern:
                try:
                    rx = re.compile(self._filter_pattern, re.IGNORECASE)
                    self._visible = [e for e in self._visible if rx.search(e.rel_path)]
                except re.error:
                    # fall back to plain substring
                    needle = self._filter_pattern.lower()
                    self._visible = [e for e in self._visible if needle in e.rel_path.lower()]
            self._sort_visible()
            row_fn = self._entry_row

        for item in self._visible:
            marked = isinstance(item, FileEntry) and item.rel_path in self._marked
            key = f'dir:{item.rel_path}' if isinstance(item, DirNode) else item.rel_path
            t.add_row(*row_fn(item, marked), key=key)

        if self._visible:
            t.move_cursor(row=min(cursor_row, len(self._visible) - 1))
        self._refresh_info_bar()

    def _subset_relation(self) -> str | None:
        """Detect when one tree is a perfect subset of the other — see ``summary``."""
        return subset_relation(Counter(e.status for e in self._all))

    def _sort_visible(self) -> None:
        """Sort self._visible according to current sort column and direction."""
        if self._view_mode is ViewMode.TREE:
            return  # tree mode has its own ordering
        key_name = SORT_KEYS[self._sort_col][0]
        key_func = {
            'status':      lambda e: (STATUS_ORDER[e.status], e.rel_path),
            'path':        lambda e: e.rel_path.lower(),
            'left_size':   lambda e: (e.left_size  if e.left_size  is not None else -1),
            'right_size':  lambda e: (e.right_size if e.right_size is not None else -1),
            'left_mtime':  lambda e: (e.left_mtime  or 0.0),
            'right_mtime': lambda e: (e.right_mtime or 0.0),
        }[key_name]
        self._visible.sort(key=key_func, reverse=self._sort_rev)

    @staticmethod
    def _entry_row(entry: FileEntry, marked: bool = False) -> tuple[Text, ...]:
        s = sty(STATUS_STYLE[entry.status])
        if marked:
            s += ' reverse'
        mark = '▸' if marked else ' '
        return (
            Text(f'{mark}{STATUS_ICON[entry.status]}', style=s),
            Text(entry.rel_path, style=s),
            Text(fmt_size(entry.left_size), justify='right', style=s),
            Text(fmt_size(entry.right_size), justify='right', style=s),
            Text(fmt_mtime(entry.left_mtime), style=s),
            Text(fmt_mtime(entry.right_mtime), style=s),
        )

    def _tree_row(self, item: DirNode | FileEntry, marked: bool = False) -> tuple[Text, ...]:
        if isinstance(item, DirNode):
            indent = '  ' * item.depth
            icon = '▶' if item.rel_path in self._collapsed else '▼'
            summary = self._dir_summary_text(item.counts)
            bold = sty(Sty.ACCENT)
            return (Text(summary, style=bold),
                    Text(f'{indent}{icon} {item.name}/', style=bold),
                    Text(''), Text(''), Text(''), Text(''))
        else:  # file
            s = sty(STATUS_STYLE[item.status])
            if marked:
                s += ' reverse'
            mark = '▸' if marked else ' '
            depth = item.rel_path.count('/')
            indent = '  ' * depth
            name = item.rel_path.rsplit('/', 1)[-1]
            icon = STATUS_ICON[item.status]
            return (Text(f'{mark}{icon}', style=s),
                    Text(f'{indent}{name}', style=s),
                    Text(fmt_size(item.left_size), justify='right', style=s),
                    Text(fmt_size(item.right_size), justify='right', style=s),
                    Text(fmt_mtime(item.left_mtime), style=s),
                    Text(fmt_mtime(item.right_mtime), style=s))

    @staticmethod
    def _dir_summary_text(counts: Counter) -> str:
        return ' '.join(f'{glyph}{counts[status]}' for status, glyph in SUMMARY_GLYPHS if counts[status])

    def _update_row(self, entry: FileEntry) -> None:
        """Update a single row's cells without full table rebuild."""
        t = self.query_one(DataTable)
        marked = entry.rel_path in self._marked
        if self._view_mode is ViewMode.TREE:
            cells = self._tree_row(entry, marked)
        else:
            cells = self._entry_row(entry, marked)
        for key, val in zip(COL_KEYS, cells):
            t.update_cell(entry.rel_path, key, val)

    def _set_summary(self, msg: str | Text) -> None:
        """Update the summary bar.

        A ``Text`` is rendered verbatim — no markup parsing, so filenames are
        safe by construction.  A ``str`` is markup and must already be escaped.
        """
        self.query_one('#summary_bar', Static).update(msg)

    @staticmethod
    def _line(*parts: tuple[str, Sty | None]) -> Text:
        """Assemble a summary line from (text, role) pairs.  Nothing is parsed."""
        out = Text()
        for text, role in parts:
            out.append(text, style=sty(role) if role else '')
            out.append('  ')
        return out

    def _selected(self) -> FileEntry | None:
        item = self._current_item()
        return item if isinstance(item, FileEntry) else None

    def _get_action_target_entries(self) -> list[FileEntry]:
        """Return marked entries, or children of selected dir, or single selected file."""
        if self._marked:
            return [e for e in self._all if e.rel_path in self._marked]
        item = self._current_item()
        if isinstance(item, DirNode):
            prefix = item.rel_path + '/'
            return [e for e in self._all if e.rel_path.startswith(prefix)]
        if isinstance(item, FileEntry):
            return [item]
        return []

    # ── navigation ────────────────────────────────────────────────────────
    def action_cursor_down(self) -> None:
        if not self._visible:
            return
        t = self.query_one(DataTable)
        t.move_cursor(row=min(t.cursor_row + 1, len(self._visible) - 1))

    def action_cursor_up(self) -> None:
        if not self._visible:
            return
        t = self.query_one(DataTable)
        t.move_cursor(row=max(t.cursor_row - 1, 0))

    def action_goto_top(self) -> None:
        if self._visible:
            self.query_one(DataTable).move_cursor(row=0)

    def action_goto_bottom(self) -> None:
        if self._visible:
            self.query_one(DataTable).move_cursor(row=len(self._visible) - 1)

    # ── marking (selection) ───────────────────────────────────────────────
    def action_toggle_mark(self) -> None:
        """Toggle mark on current row, (or children of dir) then move cursor down."""
        item = self._current_item()
        if item is None:
            return
        if isinstance(item, DirNode):
            prefix = item.rel_path + '/'
            children = {e.rel_path for e in self._all if e.rel_path.startswith(prefix)}
            if children <= self._marked:
                self._marked -= children  # all marked → unmark
            else:
                self._marked |= children  # some/none → mark all
            self._rebuild_table()
            return
        self._marked.symmetric_difference_update({item.rel_path})
        self._update_row(item)
        self._refresh_info_bar()
        self.action_cursor_down()

    def action_mark_down(self) -> None:
        """Mark current row and move cursor down (shift+j / ranger style)."""
        e = self._selected()
        if e is None:
            return
        self._marked.add(e.rel_path)
        self._update_row(e)
        self._refresh_info_bar()
        self.action_cursor_down()

    def action_mark_up(self) -> None:
        """Mark current row and move cursor up (shift+k / ranger style)."""
        e = self._selected()
        if e is None:
            return
        self._marked.add(e.rel_path)
        self._update_row(e)
        self._refresh_info_bar()
        self.action_cursor_up()

    def action_unmark_all(self) -> None:
        """Clear all marks."""
        if not self._marked:
            return
        self._marked.clear()
        self._rebuild_table()

    # ── toggle display mode (tree <-> list) ──────────────────────────────
    def action_toggle_view(self) -> None:
        self._view_mode = ViewMode.TREE if self._view_mode is ViewMode.LIST else ViewMode.LIST
        self._setup_columns()
        self._rebuild_table()

    def _setup_columns(self) -> None:
        t = self.query_one(DataTable)
        t.clear(columns=True)
        t.add_column('Status',  width=10, key='col_status')
        t.add_column('Path',              key='col_path')
        t.add_column('L Size',  width=12, key='col_lsize')
        t.add_column('R Size',  width=12, key='col_rsize')
        t.add_column('L mtime', width=18, key='col_lmtime')
        t.add_column('R mtime', width=18, key='col_rmtime')

    def _build_tree_items(self) -> list[DirNode | FileEntry]:
        """Interleave dir nodes with file entries, respecting collapse state."""
        entries = [e for e in self._all if self._show_same or e.status != FileStatus.IDENTICAL]
        if self._filter_pattern:
            try:
                rx = re.compile(self._filter_pattern, re.IGNORECASE)
                entries = [e for e in entries if rx.search(e.rel_path)]
            except re.error:
                needle = self._filter_pattern.lower()
                entries = [e for e in entries if needle in e.rel_path.lower()]
        entries.sort(key=lambda e: e.rel_path)

        # collect status counts per directory
        dir_counts: dict[str, Counter] = {}
        for e in entries:
            parts = e.rel_path.split('/')
            for i in range(1, len(parts)):
                d = '/'.join(parts[:i])
                if d not in dir_counts:
                    dir_counts[d] = Counter()
                dir_counts[d][e.status] += 1

        result: list[DirNode | FileEntry] = []
        emitted_dirs: set[str] = set()

        for e in entries:
            parts = e.rel_path.split('/')
            hidden = False
            for i in range(1, len(parts)):
                d = '/'.join(parts[:i])
                if d not in emitted_dirs:
                    emitted_dirs.add(d)
                    result.append(DirNode(d, i - 1, dir_counts[d]))
                if d in self._collapsed:
                    hidden = True
                    break
            if not hidden:
                result.append(e)

        return result

    def action_toggle_node(self) -> None:  # FIXME: bind
        item = self._current_item()
        if not isinstance(item, DirNode):
            return
        self._collapsed.symmetric_difference_update({item.rel_path})
        self._rebuild_table()

    def action_expand_node(self) -> None:
        """Expand current dir node.  In list mode, scroll right as the table would."""
        if self._view_mode is not ViewMode.TREE:
            self.query_one(DataTable).action_scroll_right()
            return
        item = self._current_item()
        if isinstance(item, DirNode) and item.rel_path in self._collapsed:
            self._collapsed.discard(item.rel_path)
            self._rebuild_table()

    def action_expand_all(self) -> None:
        self._collapsed.clear()
        self._rebuild_table()

    def action_collapse_node(self) -> None:
        """Collapse current dir, or navigate to parent dir and collapse it.  In list mode, scroll left."""
        if self._view_mode is not ViewMode.TREE:
            self.query_one(DataTable).action_scroll_left()
            return
        item = self._current_item()
        if isinstance(item, DirNode) and item.rel_path not in self._collapsed:
            self._collapsed.add(item.rel_path)
            self._rebuild_table()
            return
        # file or already-collapsed dir → find parent, collapse it
        path = item.rel_path if item else ''
        if '/' in path:
            parent = path.rsplit('/', 1)[0]
            self._collapsed.add(parent)
            self._rebuild_table()
            # move cursor to the parent dir row
            for i, v in enumerate(self._visible):
                if isinstance(v, DirNode) and v.rel_path == parent:
                    self.query_one(DataTable).move_cursor(row=i)
                    break

    def action_collapse_all(self) -> None:
        self._collapsed = {item.rel_path for item in self._visible if isinstance(item, DirNode)}
        self._rebuild_table()

    def _current_item(self) -> DirNode | FileEntry | None:
        t = self.query_one(DataTable)
        r = t.cursor_row
        return self._visible[r] if 0 <= r < len(self._visible) else None

    # ── sorting ───────────────────────────────────────────────────────────
    def action_sort_next(self) -> None:
        """Cycle to the next sort column; reset direction on column change."""
        prev = self._sort_col
        self._sort_col = (self._sort_col + 1) % len(SORT_KEYS)
        self._sort_rev = not self._sort_rev if self._sort_col == prev else False
        self._rebuild_table()

    def action_sort_reverse(self) -> None:
        """Reverse current sort direction."""
        self._sort_rev = not self._sort_rev
        self._rebuild_table()

    # ── filtering ───────────────────────────────────────────────────────────
    def action_filter(self) -> None:
        self.push_screen(InputModal('Filter', self._filter_pattern,
                                    'Enter → apply  empty → clear  Esc → cancel'),
                         self._apply_filter) # type: ignore[arg-type]

    def _apply_filter(self, pattern: str) -> None:
        self._filter_pattern = pattern
        self._rebuild_table()

    # ── searching ───────────────────────────────────────────────────────────
    def action_search(self) -> None:
        self.push_screen(InputModal('Search', self._search_pattern,
                                    'Enter → jump  n/N → next/prev  Esc → cancel'),
                         self._apply_search) # type: ignore[arg-type]

    def _apply_search(self, pattern: str) -> None:
        self._search_pattern = pattern
        self._jump_to_match(forward=True)

    def action_search_next(self) -> None:
        self._jump_to_match(forward=True)

    def action_search_prev(self) -> None:
        self._jump_to_match(forward=False)

    def _jump_to_match(self, forward: bool) -> None:
        if not self._search_pattern:
            return
        try:
            rx = re.compile(self._search_pattern, re.IGNORECASE)
        except re.error:
            rx = None
        t = self.query_one(DataTable)
        start = t.cursor_row
        rows = list(range(len(self._visible)))
        ordered = rows[start + 1:] + rows[:start + 1] if forward else rows[:start][::-1] + rows[start:][::-1]
        for i in ordered:
            name = self._visible[i].rel_path
            hit = rx.search(name) if rx else self._search_pattern.lower() in name.lower()
            if hit:
                t.move_cursor(row=i)
                return

    # ── toggle / rescan / help / quit ─────────────────────────────────────
    def action_toggle_same(self) -> None:
        self._show_same = not self._show_same
        self._rebuild_table()

    def action_rescan(self) -> None:
        if not self._claim('rescan'):
            return
        self._all, self._visible = [], []
        self._marked.clear()
        self._cache_note = None
        self._scan_done = False
        self.query_one(DataTable).clear()
        self._start_scan()

    def action_help(self) -> None:
        self.push_screen(HelpScreen(HELP_PAGES))

    def action_quit(self) -> None:
        """Exit code: 0 identical, 1 differences, 2 no completed comparison."""
        self._new_cancel_token()
        if self._busy and self._scan_done:
            # A batch is mid-flight: files are being written right now.
            if self._quit_warned:
                self.exit(return_code=2)  # abandoned mid-batch: the comparison no longer matches the disk
                return
            self._quit_warned = True
            self._set_summary(styled('operation in progress — press q again to abandon',
                                     Sty.WARN))
            return
        if not self._scan_done:
            self.exit(return_code=2)      # never claim "identical" for an abandoned scan
            return
        has_diff = any(e.status is not FileStatus.IDENTICAL for e in self._all)
        self.exit(return_code=1 if has_diff else 0)

    # ══════════════════════════════════════════════════════════════════════
    #  PARALLEL BATCH FRAMEWORK — replaces the three _do_*_batch methods
    # ══════════════════════════════════════════════════════════════════════

    def _start_batch(self, tasks: list[BatchTask], op_name: str, verb_past: str) -> None:
        """Main thread: claim the work slot, then hand off to the worker."""
        if not tasks:
            return
        if not self._claim(op_name.lower()):
            return
        self._run_batch(tasks, op_name, verb_past)

    # WARNING: call_from_thread means call from main (TUI) thread not worker thread
    @work(thread=True, exclusive=True, group='work')   # same group as _start_scan
    def _run_batch(self, tasks: list[BatchTask], op_name: str, verb_past: str) -> None:
        """Execute *tasks* in parallel with progress overlay.

        I/O (preflight + execute) runs in worker threads.
        State mutations (on_success) are collected and applied on the main thread.
        """
        try:
            total = len(tasks)
            self.call_from_thread(self._show_scan_overlay, f'⏳ {op_name} {total} file(s)…')
            done_count, lock = [0], threading.Lock()
            abort = threading.Event()     # set once the trees turn out to share storage

            def _worker(idx_task: tuple[int, BatchTask]) -> tuple[int, bool, str | None]:
                idx, task = idx_task
                if abort.is_set():
                    return idx, False, ABORTED
                err = self._file_ops.preflight_all(task.checks)
                if err:
                    return idx, False, f'{STALE}{err}'
                try:
                    task.execute()
                    return idx, True, None
                except AliasError as exc:
                    abort.set()           # every remaining delete would hit the same thing
                    log_error(f'{op_name} stopped: {task.label}: {exc}')
                    return idx, False, f'{task.label}: {exc}'
                except (OSError, RuntimeError) as exc:
                    log_error(f'{op_name} failed: {task.label}: {exc}')
                    return idx, False, f'{task.label}: {exc}'

            def _wrapped(idx_task: tuple[int, BatchTask]) -> tuple[int, bool, str | None]:
                result = _worker(idx_task)
                with lock:
                    done_count[0] += 1
                    n = done_count[0]
                self._safe_call(self._show_batch_progress, n, total, op_name, idx_task[1].label)
                return result

            with ThreadPoolExecutor(max_workers=self._n_workers) as pool:
                results = list(pool.map(_wrapped, enumerate(tasks)))

            n_pruned = self._prune_after_batch(tasks, results)   # still in the worker
            self.call_from_thread(self._finish_batch, tasks, results, verb_past, n_pruned)
        except Exception:
            log_error(f'{op_name} worker crashed:\n' + traceback.format_exc())
            self._safe_call(self._on_batch_failed, 'internal error — see debug log')

    def _on_batch_failed(self, msg: str) -> None:
        self._busy = False
        self._quit_warned = False
        self._hide_scan_overlay()
        self._set_summary(fmt('✗ batch failed: {}', msg, role=Sty.ERR))

    def _show_batch_progress(self, done: int, total: int, op_name: str, current: str) -> None:
        pct = int(done / total * 100) if total else 100
        bar = '█' * (pct // 2) + '░' * (50 - pct // 2)
        bar_text = as_plain(f'[{bar}] {pct:3d}%  {done}/{total}')
        self.query_one('#scan_overlay', ScanOverlay).set_phase(
            f'⏳ {op_name}…', bar_text, as_plain(current, Sty.MUTED))

    def _drop_vanished_entries(self) -> None:
        """Forget entries (**rows**) whose file is now gone from both sides."""
        self._all = [e for e in self._all if e.left_path is not None or e.right_path is not None]

    def _finish_batch(self, tasks: list[BatchTask],
                      results: list[tuple[int, bool, str | None]],
                      verb_past: str, n_pruned: int = 0) -> None:
        """Apply on_success callbacks & show summary (main thread only)."""
        ok = fail = stale = aborted = 0
        errors: list[str] = []
        for (_, success, error), task in zip(results, tasks):
            if success:
                try:
                    task.on_success()
                except Exception as exc:      # a rescan may have replaced self._all
                    log_error(f'on_success failed for {task.label}: {exc!r}')
                    errors.append(f'{task.label}: bookkeeping failed ({exc})')
                ok += 1
            elif error == ABORTED:
                aborted += 1
            elif error and error.startswith(STALE):
                stale += 1
            else:
                fail += 1
                if error:
                    errors.append(error)

        self._busy = False
        self._quit_warned = False         # the batch the warning was about is over

        # prune rows (files) where both sides are now gone
        self._drop_vanished_entries()
        self._marked.clear()
        self._hide_scan_overlay()
        self._rebuild_table()

        msg = styled(f'✓ {ok} {verb_past}', Sty.OK)
        if n_pruned:
            msg += '  ' + styled(f'⌫ {n_pruned} empty dir(s) removed', Sty.MUTED)
        if stale:
            msg += '  ' + styled(f'⚠ {stale} changed — skipped', Sty.WARN)
        if fail:
            msg += '  ' + styled(f'✗ {fail} failed', Sty.ERR)
        if aborted:
            msg += '  ' + styled(f'⛔ stopped — {aborted} not attempted', Sty.ERR)
        self._set_summary(msg)
        if aborted:
            self.push_screen(ConfirmScreen('Batch stopped: both sides are the same storage',
                                           detail=(f'{aborted:,} remaining operation(s) were not attempted.\n'
                                                   f'The left and right copies of a file turned out to be one file '
                                                   f'(bind mount, second mount of one share, or a followed symlink). '
                                                   f'Rescan, and check the two roots before deleting anything else.'),
                                           paths=errors[:200], action='OK', show_cancel=False))
        elif errors:
            self.push_screen(ConfirmScreen(f'{fail} operation(s) failed',
                                           paths=errors[:200], action='OK', show_cancel=False))

    # ── on_success helpers (main thread only) ─────────────────────────────

    def _clear_side(self, entry: FileEntry, side: Side) -> None:
        """Null out the deleted side and recompute file status."""
        entry.set_side(side, path=None, size=None, mtime=None)
        if entry.left_path:
            entry.status = FileStatus.LEFT_ONLY
        elif entry.right_path:
            entry.status = FileStatus.RIGHT_ONLY

    def _copy_on_success(self, entry: FileEntry, dst: Path, src_side: Side) -> None:
        """After successful copy: fill the missing side from the source side."""
        dst_side = Side.RIGHT if src_side is Side.LEFT else Side.LEFT
        entry.set_side(dst_side, path=dst, size=entry.side_size(src_side), mtime=entry.side_mtime(src_side))
        entry.status = FileStatus.IDENTICAL

    def _resolve_on_success(self, entry: FileEntry, keep: Side) -> None:
        """After successful resolve: equalise both sides from *keep*."""
        lose = Side.RIGHT if keep is Side.LEFT else Side.LEFT
        entry.set_side(lose, size=entry.side_size(keep), mtime=entry.side_mtime(keep))
        entry.status = FileStatus.IDENTICAL

    def _keep_both_on_success(self, entry: FileEntry, left_name: str, right_name: str) -> None:
        """Replace one DIFFERENT entry with two IDENTICAL entries."""
        try:
            self._all.remove(entry)
        except ValueError:                       # a rescan replaced _all under us
            dbg(f'keep_both: {entry.rel_path} no longer in _all')
            return
        parent = Path(entry.rel_path).parent
        for name in (left_name, right_name):
            rel = str(parent / name) if str(parent) != '.' else name
            l_path, r_path = self.left_dir / rel, self.right_dir / rel
            try:
                st = l_path.stat()
                sz, mt = st.st_size, st.st_mtime
            except OSError:
                sz, mt = None, None
            self._all.append(FileEntry(
                rel_path=rel, status=FileStatus.IDENTICAL,
                left_path=l_path, right_path=r_path,
                left_size=sz, right_size=sz,
                left_mtime=mt, right_mtime=mt,
                left_kind=FileKind.REGULAR, right_kind=FileKind.REGULAR,
            ))

    # ══════════════════════════════════════════════════════════════════════
    #  ACTIONS → build BatchTask lists → _start_batch
    # ══════════════════════════════════════════════════════════════════════

    def _format_transfers(self, items: list[tuple[FileEntry, Path, Path]]) -> list[str]:
        return [f'{src}  →  {dst}' for _, src, dst in items]

    def _guard_dry_run(self, action: str) -> bool:
        """Show dry-run warning and return True if mutations are blocked."""
        if self._file_ops.dry_run:
            self._set_summary(styled(f'dry-run mode — {action} disabled', Sty.WARN))
            return True
        return False

    # ── delete ────────────────────────────────────────────────────────────
    def action_del_left(self) -> None:
        self._request_delete(Side.LEFT)

    def action_del_right(self) -> None:
        self._request_delete(Side.RIGHT)

    def _request_delete(self, side: Side) -> None:
        if self._guard_dry_run('deletion'):
            return
        targets, refused = self._actionable(self._get_action_target_entries(), side)
        deletable = [(e, e.side_path(side)) for e in targets if e.side_path(side) is not None]
        if not deletable:
            self._warn_refused(refused, 'deleted')
            return
        paths = [str(p) for _, p in deletable]
        total = self._sum_sizes(e.side_size(side) for e, _ in deletable)
        entries = [e for e, _ in deletable]
        lines = delete_breakdown(entries, side) + self._selection_notes(entries, refused)
        if self._prune_empty:
            lines.append('Empty directories will also be removed.')
        detail = '\n'.join(lines)
        title = f'Permanently delete {len(paths)} file(s) from {styled(side.label, Sty.ACCENT)}?'
        self.push_screen(ConfirmScreen(title, detail, action='Delete',
                                       paths=paths, total_bytes=total),
                         callback=lambda ok: ok and self._do_delete(deletable, side))

    def _selection_notes(self, entries: list[FileEntry], refused: int) -> list[str]:
        """Confirm-dialog caveats about the selection — see ``summary.selection_notes``."""
        shown = {v.rel_path for v in self._visible if isinstance(v, FileEntry)}
        n_hidden = sum(1 for e in entries if e.rel_path not in shown)
        return selection_notes(n_hidden=n_hidden, n_refused=refused)

    def _do_delete(self, items: list[tuple[FileEntry, Path]], side: Side) -> None:
        tasks = []
        for e, p in items:
            # An IDENTICAL entry is deleted *because* the other side has it.  That
            # twin must still be exactly as scanned (a stat, not a re-hash), and
            # must not be this very file seen through a second path.
            twin = e.side_path(side.other) if e.status is FileStatus.IDENTICAL else None
            checks = (self._unchanged_since_scan(e, side),)
            if twin is not None:
                checks += (self._unchanged_since_scan(e, side.other),)
            tasks.append(BatchTask(entry=e, checks=checks, execute=partial(self._file_ops.delete, p, twin=twin),
                                   on_success=partial(self._clear_side, e, side), label=p.name, prune_from=p.parent))
        self._start_batch(tasks, f'Deleting from {side.label}', 'deleted')

    def _prune_after_batch(self, tasks: list[BatchTask],
                           results: list[tuple[int, bool, str | None]]) -> int:
        """Remove directories emptied by this batch.  Worker thread — no UI calls."""
        if not self._prune_empty or self._file_ops.dry_run:
            return 0
        candidates = {task.prune_from for (_, ok, _), task in zip(results, tasks)
                      if ok and task.prune_from is not None}
        # Deepest root first: with overlapping trees (right inside left) a path is
        # relative to both, and the correct stop_at is the *nearer* root.
        roots = sorted(((Side.LEFT, self.left_dir), (Side.RIGHT, self.right_dir)),
                       key=lambda sr: len(sr[1].parts), reverse=True)
        removed = 0
        # Deepest directory first: emptying a child can empty its parent.
        for d in sorted(candidates, key=lambda p: len(p.parts), reverse=True):
            for _side, root in roots:
                if d.is_relative_to(root):
                    removed += len(self._file_ops.prune_empty_dirs(d, stop_at=root))
                    break
        return removed

    # ── copy missing ──────────────────────────────────────────────────────
    def action_copy_missing(self) -> None:
        """Copy file(s) to whichever side is missing."""
        if self._guard_dry_run('copy'):
            return
        targets = self._get_action_target_entries()
        targets, refused = self._actionable(targets, Side.LEFT, Side.RIGHT)
        copyable: list[tuple[FileEntry, Path, Path, Side]] = []
        for e in targets:
            if e.status == FileStatus.LEFT_ONLY and e.left_path:
                copyable.append((e, e.left_path, self.right_dir / e.rel_path, Side.LEFT))
            elif e.status == FileStatus.RIGHT_ONLY and e.right_path:
                copyable.append((e, e.right_path, self.left_dir / e.rel_path, Side.RIGHT))
        if not copyable:
            if any(e.status == FileStatus.DIFFERENT for e in targets):
                self._set_summary(styled('both sides differ — use < or > to resolve', Sty.WARN))
            return
        self._warn_refused(refused, 'copied')
        transfer_items = [(e, src, dst) for e, src, dst, _ in copyable]
        paths = self._format_transfers(transfer_items)
        total = self._sum_sizes(e.side_size(src_side) for e, _, _, src_side in copyable)
        self.push_screen(ConfirmScreen(f'Copy {len(paths)} file(s) to missing side?',
                                       action='Copy', paths=paths, total_bytes=total),
                         callback=lambda ok: ok and self._do_copy(copyable))

    def _do_copy(self, items: list[tuple[FileEntry, Path, Path, Side]]) -> None:
        tasks = []
        for e, src, dst, src_side in items:
            dst_side = src_side.other
            tasks.append(BatchTask(
                entry=e,
                checks=(self._unchanged_since_scan(e, src_side), MutationRequirement.absent(dst)),
                execute=partial(self._file_ops.copy, src, dst, verify_hash=self._algo,
                                follow_symlinks=self._deref, confine_to=self._confinement_root(dst_side)),
                on_success=partial(self._copy_on_success, e, dst, src_side),
                label=src.name,
            ))
        self._start_batch(tasks, 'Copying', 'copied')

    def _unchanged_since_scan(self, entry: FileEntry, side: Side) -> MutationRequirement:
        """What must still hold for one side of *entry* before it is changed."""
        return MutationRequirement.unchanged_since_scan(entry, side, follow_symlinks=self._deref)

    def _confinement_root(self, side: Side) -> Path | None:
        """Root a copy into *side* must stay inside, or None when links are part of the tree.

        Under ``--symlinks safe`` / ``always`` a followed directory link was walked
        and its files are entries of the tree: writing through it is expected.
        """
        if self._deref:
            return None
        return self.left_dir if side is Side.LEFT else self.right_dir

    # Display diffs

    def action_open_diff(self) -> None:
        e = self._selected()
        if e is None or e.status != FileStatus.DIFFERENT:
            self._set_summary(styled('select a DIFFERENT file to open in diff tool', Sty.WARN))
            return
        left, right = e.left_path, e.right_path  # capture before dismiss
        if not is_text_file(left) or not is_text_file(right):
            self._set_summary(styled('binary file — diff not available', Sty.WARN))
            return
        self.push_screen(DiffToolScreen(left, right),
                         lambda cmd: cmd and self._launch_diff(cmd, left, right))

    def _launch_diff(self, cmd: str, left: Path, right: Path) -> None:
        if not left or not right:
            self._set_summary(styled('both sides needed for diff', Sty.WARN))
            return
        for p in (left, right):
            if not p.exists():
                self._set_summary(self._line(('file gone: ', None), (p.name, Sty.ERR)))
                return

        argv = shlex.split(cmd) + [str(left), str(right)]
        prog = Path(argv[0]).stem

        try:
            if prog in _TUI_PROGS:     # give back the terminal, run in foreground, resume TUI after
                with self.suspend():
                    subprocess.run(argv)

            elif prog in _GUI_PROGS:   # launch detached, poll briefly to catch early death
                proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                try:
                    proc.wait(timeout=1.5)  # exited already → probably an error
                    if proc.returncode:
                        err = proc.stderr.read().decode(errors='replace').strip()
                        hint = '  (try: xhost +local:)' if 'Authorization' in err else ''
                        fail_msg = f'{prog} failed ({proc.returncode}): {err[:120]}{hint}'
                        self._set_summary(as_plain(fail_msg, Sty.ERR))
                        return
                except subprocess.TimeoutExpired:
                    pass  # still running → GUI opened fine
                self._set_summary(as_plain(f'Opened in {prog}', Sty.OK))

            else:                      # CLI tools: capture output and show in scrollable dialog
                if prog == 'diff':  # optimise output
                    content = builtin_diff(left, right)
                else:
                    r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
                    content = r.stdout or r.stderr or '(no output)'
                self.push_screen(DiffOutputScreen(content, left, right))

        except FileNotFoundError:
            self._set_summary(fmt('command not found: {}', argv[0], Sty.ERR))
        except subprocess.TimeoutExpired:
            self._set_summary(fmt('{} timed out (30s)', prog, Sty.WARN))
        except OSError as exc:
            self._set_summary(fmt('launch failed: {}', exc, Sty.ERR))

    # ── resolve (overwrite one side or keep both) ──────────────────────────────────────
    def action_resolve_left(self) -> None:
        """Keep LEFT version — overwrite right with left."""
        self._request_resolve(Side.LEFT)

    def action_resolve_right(self) -> None:
        """Keep RIGHT version — overwrite left with right."""
        self._request_resolve(Side.RIGHT)

    def _actionable(self, entries: list[FileEntry], *sides: Side) -> tuple[list[FileEntry], int]:
        """Split *entries* into those we can safely mutate on *sides*, and a refused count.

        A missing side (kind None) is fine — that is what ``c`` creates.  A FIFO,
        a device node or an unreadable entry is not something we copy or overwrite.
        """
        usable, refused = [], 0
        for e in entries:
            kinds = [e.side_kind(s) for s in sides]
            if all(k is None or k in _ACTIONABLE_KINDS for k in kinds):
                usable.append(e)
            else:
                refused += 1
        return usable, refused

    def _warn_refused(self, refused: int, what: str) -> None:
        if refused:
            self._set_summary(styled(f'{refused} non-regular file(s) cannot be {what}', Sty.WARN))

    def _request_resolve(self, keep: Side) -> None:
        """Overwrite the other side with *keep* side's version."""
        if self._guard_dry_run('resolve'):
            return
        lose = keep.other
        targets, refused = self._actionable(self._get_action_target_entries(), keep, lose)
        resolvable: list[tuple[FileEntry, Path, Path]] = []
        for e in targets:
            if e.status != FileStatus.DIFFERENT:
                continue
            src, dst = e.side_path(keep), e.side_path(lose)
            if src and dst:
                resolvable.append((e, src, dst))
        if not resolvable:
            self._warn_refused(refused, 'resolved')
            return
        paths = self._format_transfers(resolvable)
        title = f'Keep {styled(keep.label, Sty.ACCENT)}, overwrite {lose.label} ({len(paths)} file(s))?'
        entries = [e for e, _, _ in resolvable]
        detail = '\n'.join(overwrite_warning(lose) + self._selection_notes(entries, refused))
        total = self._sum_sizes(e.side_size(keep) for e, _, _ in resolvable)
        self.push_screen(ConfirmScreen(title, detail, action='Overwrite',
                                       paths=paths, total_bytes=total),
                         callback=lambda ok: ok and self._do_resolve(resolvable, keep))

    def _do_resolve(self, items: list[tuple[FileEntry, Path, Path]], keep: Side) -> None:
        lose = keep.other
        tasks = []
        for e, src, dst in items:
            kept_requirement = self._unchanged_since_scan(e, keep)
            lost_requirement = self._unchanged_since_scan(e, lose)      # the file about to be overwritten
            tasks.append(BatchTask(
                entry=e, checks=(kept_requirement, lost_requirement),
                execute=partial(self._file_ops.copy, src, dst, verify_hash=self._algo,
                                follow_symlinks=self._deref, replacing=lost_requirement),
                on_success=partial(self._resolve_on_success, e, keep),
                label=src.name,
            ))
        self._start_batch(tasks, f'Resolving → {keep.label}', f'resolved → {keep.label}')

    def action_keep_both(self) -> None:
        """Park conflicts: tag both names (--tag-left / --tag-right), copy both to both sides."""
        if self._guard_dry_run('keep-both'):
            return
        targets = self._get_action_target_entries()
        targets, refused = self._actionable(targets, Side.LEFT, Side.RIGHT)
        resolvable = [(e, e.left_path, e.right_path)
                      for e in targets if e.status == FileStatus.DIFFERENT and e.left_path and e.right_path]
        if not resolvable:
            self._warn_refused(refused, 'parked')
            return
        preview = []
        for e, src, dst in resolvable:
            left_name = tagged_name(src, self._tag_left).name
            right_name = tagged_name(dst, self._tag_right).name
            preview.append(f'{e.rel_path}  →  {left_name} + {right_name}')
        total = 2 * self._sum_sizes((e.side_size(Side.LEFT) or 0) + (e.side_size(Side.RIGHT) or 0)
                                    for e, _, _ in resolvable)
        self.push_screen(ConfirmScreen(f'Keep both versions for {len(resolvable)} file(s)?',
                                       'Renames originals and cross-copies so both sides match.',
                                       action='Keep Both', paths=preview, total_bytes=total),
                         callback=lambda ok: ok and self._do_keep_both(resolvable))

    def _do_keep_both(self, items: list[tuple[FileEntry, Path, Path]]) -> None:
        tasks = []
        for e, src, dst in items:
            l_tag = tagged_name(src, self._tag_left)
            r_tag = tagged_name(dst, self._tag_right)
            tasks.append(BatchTask(
                entry=e,
                checks=(self._unchanged_since_scan(e, Side.LEFT),
                        self._unchanged_since_scan(e, Side.RIGHT),
                        MutationRequirement.absent(l_tag), MutationRequirement.absent(r_tag),
                        MutationRequirement.absent(dst.parent / l_tag.name),
                        MutationRequirement.absent(src.parent / r_tag.name)),
                execute=partial(self._file_ops.keep_both, src, dst, verify_hash=self._algo,
                                tags=(self._tag_left, self._tag_right),
                                follow_symlinks=self._deref),
                on_success=partial(self._keep_both_on_success, e, l_tag.name, r_tag.name),
                label=e.rel_path,
            ))
        self._start_batch(tasks, 'Keeping both', 'parked')
