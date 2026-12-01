# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""TUI behaviour that protects data or a finished comparison, driven through Textual's pilot.

Every test runs the real app on real temporary trees.  ``FileOps(dry_run=False)`` is
used where the test is about what actually happens on disk.
"""
from __future__ import annotations

import threading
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


async def _confirm(pilot) -> None:
    """Press the dialog's action button (focus starts on Cancel, by design)."""
    await pilot.click('#confirm')
    await pilot.pause()


async def _move_to(app: DirRift, pilot, rel_path: str) -> None:
    for i, item in enumerate(app._visible):
        if item.rel_path == rel_path:
            app.query_one('DataTable').move_cursor(row=i)
            await pilot.pause()
            return
    raise AssertionError(f'{rel_path} not visible')


async def test_deleting_an_identical_file_from_left_keeps_the_right_copy(tmp_path):
    left = _tree(tmp_path / 'l', f='same')
    right = _tree(tmp_path / 'r', f='same')
    app = _app(str(left), str(right), '-i')
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await _move_to(app, pilot, 'f')
        await pilot.press('d')
        assert isinstance(app.screen, ConfirmScreen)
        await _confirm(pilot)
        await _wait_until_idle(app, pilot)
        await pilot.press('q')
    assert not (left / 'f').exists()
    assert (right / 'f').read_text() == 'same'


async def test_enter_on_the_delete_dialog_cancels(tmp_path):
    left = _tree(tmp_path / 'l', f='same')
    right = _tree(tmp_path / 'r', f='same')
    app = _app(str(left), str(right), '-i')
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await pilot.press('d')
        await pilot.press('enter')
        await pilot.pause()
        await pilot.press('q')
    assert (left / 'f').exists() and (right / 'f').exists()


async def test_typing_d_in_the_filter_box_does_not_start_a_delete(tmp_path):
    left = _tree(tmp_path / 'l', f='same', dd='x')
    right = _tree(tmp_path / 'r', f='same')
    app = _app(str(left), str(right), '-i')
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await pilot.press('f')                     # filter modal
        for key in 'dD':
            await pilot.press(key)
        assert not isinstance(app.screen, ConfirmScreen)
        await pilot.press('escape')
        await pilot.press('q')
    assert (left / 'f').exists() and (left / 'dd').exists()


async def test_keys_pressed_on_an_open_dialog_do_not_stack_a_second_action(tmp_path):
    left = _tree(tmp_path / 'l', f='same')
    right = _tree(tmp_path / 'r', f='same')
    app = _app(str(left), str(right), '-i')
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await pilot.press('d')
        depth = len(app.screen_stack)
        await pilot.press('D')                     # would be "delete from RIGHT"
        await pilot.press('r')                     # would be a rescan
        assert len(app.screen_stack) == depth
        await pilot.press('escape')
        await pilot.press('q')
    assert (left / 'f').exists() and (right / 'f').exists()


async def test_a_directory_in_tree_mode_includes_hidden_identical_files_and_says_so(tmp_path):
    left = _tree(tmp_path / 'l', d__same='same', d__diff='aaaa')
    right = _tree(tmp_path / 'r', d__same='same', d__diff='bbbb')
    app = _app(str(left), str(right))              # identical rows hidden
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await pilot.press('t')
        await _move_to(app, pilot, 'd')            # the DirNode
        await pilot.press('d')
        dialog = app.screen
        assert isinstance(dialog, ConfirmScreen)
        assert len(dialog._paths) == 2
        assert 'not shown' in dialog._detail
        await pilot.press('escape')
        await pilot.press('q')


async def test_copy_to_the_missing_side(tmp_path):
    left = _tree(tmp_path / 'l', sub__new='payload')
    right = _tree(tmp_path / 'r')
    app = _app(str(left), str(right))
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await _move_to(app, pilot, 'sub/new')
        await pilot.press('c')
        await _confirm(pilot)
        await _wait_until_idle(app, pilot)
        await pilot.press('q')
    assert (right / 'sub' / 'new').read_text() == 'payload'


async def test_keep_left_overwrites_right(tmp_path):
    left = _tree(tmp_path / 'l', f='left')
    right = _tree(tmp_path / 'r', f='rght')
    app = _app(str(left), str(right))
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await _move_to(app, pilot, 'f')
        await pilot.press('greater_than_sign')
        await _confirm(pilot)
        await _wait_until_idle(app, pilot)
        await pilot.press('q')
    assert (right / 'f').read_text() == 'left' and (left / 'f').read_text() == 'left'


async def test_keep_both_parks_both_versions_on_both_sides(tmp_path):
    left, right = _tree(tmp_path / 'l'), _tree(tmp_path / 'r')
    (left / 'f.txt').write_text('left')
    (right / 'f.txt').write_text('rght')
    app = _app(str(left), str(right))
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await _move_to(app, pilot, 'f.txt')
        await pilot.press('b')
        await _confirm(pilot)
        await _wait_until_idle(app, pilot)
        await pilot.press('q')
    for side in (left, right):
        assert (side / 'f.LEFT.txt').read_text() == 'left'
        assert (side / 'f.RIGHT.txt').read_text() == 'rght'
        assert not (side / 'f.txt').exists()


async def test_a_delete_through_two_paths_to_one_directory_is_refused(tmp_path):
    """--symlinks always: left/sub is right/sub.  The identical "copies" are one file."""
    left = _tree(tmp_path / 'l')
    right = _tree(tmp_path / 'r', sub__f='only copy')
    (left / 'sub').symlink_to(right / 'sub', target_is_directory=True)
    app = _app(str(left), str(right), '-i', '--symlinks', 'always')
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await _move_to(app, pilot, 'sub/f')
        await pilot.press('d')
        await _confirm(pilot)
        await _wait_until_idle(app, pilot)
        await pilot.press('q')
    assert (right / 'sub' / 'f').read_text() == 'only copy'


async def test_deleting_the_file_a_followed_symlink_points_to_is_refused(tmp_path):
    """--symlinks always: left/f is a link to right/f.  Deleting right/f leaves nothing."""
    left = _tree(tmp_path / 'l')
    right = _tree(tmp_path / 'r', f='only copy')
    (left / 'f').symlink_to(right / 'f')
    app = _app(str(left), str(right), '-i', '--symlinks', 'always')
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await _move_to(app, pilot, 'f')
        await pilot.press('D')
        if isinstance(app.screen, ConfirmScreen):
            await _confirm(pilot)
            await _wait_until_idle(app, pilot)
        await pilot.press('q')
    assert (right / 'f').read_text() == 'only copy'


async def test_deleting_an_unchanged_followed_symlink_removes_the_link_only(tmp_path):
    """--symlinks safe: left/f is a link to left/real.  It used to be refused as "changed"."""
    left = _tree(tmp_path / 'l', real='same content')
    right = _tree(tmp_path / 'r', f='same content', real='same content')
    (left / 'f').symlink_to('real')               # the link is 4 bytes, its target 12
    app = _app(str(left), str(right), '-i', '--symlinks', 'safe')
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await _move_to(app, pilot, 'f')
        await pilot.press('d')
        await _confirm(pilot)
        await _wait_until_idle(app, pilot)
        assert not isinstance(app.screen, ConfirmScreen)       # no failure report
        await pilot.press('q')
    assert not (left / 'f').is_symlink()
    assert (left / 'real').read_text() == 'same content' and (right / 'f').read_text() == 'same content'


async def test_copy_to_the_missing_side_does_not_write_through_a_symlinked_directory(tmp_path):
    """--symlinks never: right/data is a link, not part of the tree; its target must stay untouched."""
    left = _tree(tmp_path / 'l', data__f='payload')
    right = _tree(tmp_path / 'r')
    outside = _tree(tmp_path / 'elsewhere')
    (right / 'data').symlink_to(outside, target_is_directory=True)
    app = _app(str(left), str(right))
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await _move_to(app, pilot, 'data/f')
        await pilot.press('c')
        await _confirm(pilot)
        await _wait_until_idle(app, pilot)
        await pilot.press('enter')                 # dismiss the failure report
        await pilot.press('q')
    assert list(outside.iterdir()) == []


COPY_HOLD_TIMEOUT_S = 5


def _hold_copies(app: DirRift, monkeypatch) -> threading.Event:
    """Make every copy wait until the returned event is set, so a test can act mid-batch."""
    copy_may_finish = threading.Event()
    real_copy = app._file_ops.copy

    def _held_copy(*args, **kwargs):
        copy_may_finish.wait(timeout=COPY_HOLD_TIMEOUT_S)
        return real_copy(*args, **kwargs)

    monkeypatch.setattr(app._file_ops, 'copy', _held_copy)
    return copy_may_finish


async def test_q_during_a_batch_does_not_spoil_the_exit_code_once_the_batch_is_over(tmp_path, monkeypatch):
    """The first q only warns.  It used to leave the app thinking no comparison had completed: exit 2."""
    left = _tree(tmp_path / 'l', new='payload')
    right = _tree(tmp_path / 'r')
    app = _app(str(left), str(right))
    copy_may_finish = _hold_copies(app, monkeypatch)
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await _move_to(app, pilot, 'new')
        await pilot.press('c')
        await _confirm(pilot)
        assert app._busy
        await pilot.press('q')                     # warns, does not quit
        assert app.return_code is None
        copy_may_finish.set()
        await _wait_until_idle(app, pilot)
        await pilot.press('q')
    assert app.return_code == 0                    # the trees are now identical


async def test_a_second_q_during_a_batch_abandons_it_with_exit_code_2(tmp_path, monkeypatch):
    left = _tree(tmp_path / 'l', new='payload')
    right = _tree(tmp_path / 'r')
    app = _app(str(left), str(right))
    copy_may_finish = _hold_copies(app, monkeypatch)
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await _move_to(app, pilot, 'new')
        await pilot.press('c')
        await _confirm(pilot)
        await pilot.press('q')
        await pilot.press('q')
        copy_may_finish.set()                      # let the worker thread end
    assert app.return_code == 2


NARROW_TERMINAL = (80, 24)         # narrower than the table: the table can scroll sideways


async def test_left_and_right_fold_and_unfold_a_directory_in_tree_mode(tmp_path):
    """Even when the table is wider than the window, where the table used to take the keys to scroll."""
    left = _tree(tmp_path / 'l', d__f='aaaa')
    right = _tree(tmp_path / 'r', d__f='bbbb')
    app = _app(str(left), str(right))
    async with app.run_test(size=NARROW_TERMINAL) as pilot:
        await _wait_until_idle(app, pilot)
        await pilot.press('t')
        await _move_to(app, pilot, 'd')
        await pilot.press('left')
        assert 'd' in app._collapsed
        await pilot.press('right')
        assert 'd' not in app._collapsed
        await pilot.press('q')


async def test_left_and_right_still_scroll_a_wide_table_in_list_mode(tmp_path):
    long_name = 'n' * 200
    left = _tree(tmp_path / 'l', **{long_name: 'aaaa'})
    right = _tree(tmp_path / 'r', **{long_name: 'bbbb'})
    app = _app(str(left), str(right))
    async with app.run_test(size=NARROW_TERMINAL) as pilot:
        await _wait_until_idle(app, pilot)
        table = app.query_one('DataTable')
        await pilot.press('right')
        await pilot.pause()
        assert table.scroll_x > 0
        await pilot.press('left')
        await pilot.pause()
        assert table.scroll_x == 0
        await pilot.press('q')


async def test_the_keep_both_dialog_shows_the_names_that_will_be_created(tmp_path):
    left, right = _tree(tmp_path / 'l'), _tree(tmp_path / 'r')
    (left / 'f.txt').write_text('left')
    (right / 'f.txt').write_text('rght')
    app = _app(str(left), str(right), '--tag-left', 'laptop', '--tag-right', 'nas')
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await _move_to(app, pilot, 'f.txt')
        await pilot.press('b')
        dialog = app.screen
        assert isinstance(dialog, ConfirmScreen)
        assert any('f.laptop.txt' in line and 'f.nas.txt' in line for line in dialog._paths)
        await _confirm(pilot)
        await _wait_until_idle(app, pilot)
        await pilot.press('q')
    assert (left / 'f.laptop.txt').read_text() == 'left' and (left / 'f.nas.txt').read_text() == 'rght'


async def test_left_and_right_fold_and_unfold_a_directory_in_tree_mode(tmp_path):
    left = _tree(tmp_path / 'l', d__f='aaaa')
    right = _tree(tmp_path / 'r', d__f='bbbb')
    app = _app(str(left), str(right))
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await pilot.press('t')
        await _move_to(app, pilot, 'd')
        await pilot.press('left')
        assert 'd' in app._collapsed
        await pilot.press('right')
        assert 'd' not in app._collapsed
        await pilot.press('q')


async def test_left_and_right_still_scroll_a_wide_table_in_list_mode(tmp_path):
    long_name = 'n' * 200
    left = _tree(tmp_path / 'l', **{long_name: 'aaaa'})
    right = _tree(tmp_path / 'r', **{long_name: 'bbbb'})
    app = _app(str(left), str(right))
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        table = app.query_one('DataTable')
        await pilot.press('right')
        await pilot.pause()
        assert table.scroll_x > 0
        await pilot.press('left')
        await pilot.pause()
        assert table.scroll_x == 0
        await pilot.press('q')


async def test_the_keep_both_dialog_shows_the_names_that_will_be_created(tmp_path):
    left, right = _tree(tmp_path / 'l'), _tree(tmp_path / 'r')
    (left / 'f.txt').write_text('left')
    (right / 'f.txt').write_text('rght')
    app = _app(str(left), str(right), '--tag-left', 'laptop', '--tag-right', 'nas')
    async with app.run_test() as pilot:
        await _wait_until_idle(app, pilot)
        await _move_to(app, pilot, 'f.txt')
        await pilot.press('b')
        dialog = app.screen
        assert isinstance(dialog, ConfirmScreen)
        assert any('f.laptop.txt' in line and 'f.nas.txt' in line for line in dialog._paths)
        await _confirm(pilot)
        await _wait_until_idle(app, pilot)
        await pilot.press('q')
    assert (left / 'f.laptop.txt').read_text() == 'left' and (left / 'f.nas.txt').read_text() == 'rght'
