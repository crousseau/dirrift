# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.styling — semantic colour roles and safe rendering.

Two rendering paths exist for a reason.  ``styled`` produces Rich *markup* and
is only safe for text dirrift wrote itself; ``as_plain`` and ``fmt`` produce a
``Text`` object and are the only safe way to display a filename, because a file
called ``[red]x`` must not be able to colour the status bar.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from rich.text import Text

from dirrift.styling import (Sty, _PYGMENTS_FALLBACK, _THEMES, as_plain, fmt,
                             pygments_theme, set_theme, sty, styled)


@pytest.fixture(autouse=True)
def dark_theme():
    """Every test starts from a known theme, whatever the previous one did."""
    set_theme('dark')
    yield
    set_theme('dark')


# ══════════════════════════════════════════════════════════════════════════════
#  Roles and themes
# ══════════════════════════════════════════════════════════════════════════════

class TestSty:
    def test_expected_roles_exist(self):
        assert {m.name for m in Sty} >= {
            'OK', 'WARN', 'ERR', 'INFO', 'MUTED', 'ACCENT',
            'ST_SAME', 'ST_DIFF', 'ST_LEFT', 'ST_RIGHT', 'ST_ERROR'}

    def test_values_are_unique(self):
        assert len({m.value for m in Sty}) == len(list(Sty))


class TestThemes:
    @pytest.mark.parametrize('theme_name', list(_THEMES))
    @pytest.mark.parametrize('role', list(Sty))
    def test_every_theme_defines_every_role(self, theme_name, role):
        """A missing role is a KeyError at render time, in a worker thread."""
        assert role in _THEMES[theme_name]

    @pytest.mark.parametrize('theme_name', list(_THEMES))
    def test_values_are_non_empty_strings(self, theme_name):
        assert all(isinstance(v, str) and v for v in _THEMES[theme_name].values())

    def test_both_dark_and_light_exist(self):
        assert {'dark', 'light'} <= set(_THEMES)

    @pytest.mark.parametrize('theme_name', list(_THEMES))
    def test_set_theme_switches_the_active_map(self, theme_name):
        set_theme(theme_name)
        assert sty(Sty.OK) == _THEMES[theme_name][Sty.OK]

    def test_themes_actually_differ(self):
        differing = [r for r in Sty if _THEMES['dark'][r] != _THEMES['light'][r]]
        assert differing


class TestStyFn:
    @pytest.mark.parametrize('role', list(Sty))
    def test_returns_a_non_empty_string(self, role):
        assert isinstance(sty(role), str) and sty(role)

    def test_reflects_the_active_theme(self):
        set_theme('light')
        assert sty(Sty.ERR) == _THEMES['light'][Sty.ERR]

    def test_output_is_usable_as_a_rich_style(self):
        """`Text(style=…)` must accept it verbatim — a bad value raises at render."""
        for role in Sty:
            Text('x', style=sty(role))


# ══════════════════════════════════════════════════════════════════════════════
#  styled — markup, for text dirrift controls
# ══════════════════════════════════════════════════════════════════════════════

class TestStyled:
    @pytest.mark.parametrize('role', list(Sty))
    def test_wraps_in_matching_tags(self, role):
        colour = _THEMES['dark'][role]
        assert styled('hello', role) == f'[{colour}]hello[/{colour}]'

    def test_empty_text(self):
        colour = _THEMES['dark'][Sty.WARN]
        assert styled('', Sty.WARN) == f'[{colour}][/{colour}]'

    def test_follows_a_theme_change(self):
        before = styled('x', Sty.ST_DIFF)
        set_theme('light')
        assert styled('x', Sty.ST_DIFF) != before

    def test_returns_a_str_not_a_text(self):
        """Callers concatenate these with '  '.join — a Text would break that."""
        assert isinstance(styled('x', Sty.OK), str)


# ══════════════════════════════════════════════════════════════════════════════
#  as_plain — Text, for anything the user named
# ══════════════════════════════════════════════════════════════════════════════

def render(markup: str) -> Text:
    """Parse *markup* the way Static.update() will.

    Asserting on the rendered result rather than on the escape syntax means the
    test pins the security property, not the implementation.
    """
    return Text.from_markup(markup)


def styles_of(markup: str) -> set[str]:
    return {span.style for span in render(markup).spans}

class TestAsPlain:
    def test_returns_markup_as_a_str(self):
        """Callers splice this into f-strings and '  '.join — a Text would not survive."""
        assert isinstance(as_plain('hello'), str)

    def test_plain_content_round_trips(self):
        assert render(as_plain('hello')).plain == 'hello'

    def test_markup_in_the_input_is_neutralised(self):
        """A file called '[red]evil' must not repaint the status bar."""
        assert render(as_plain('[red]evil[/red]')).plain == '[red]evil[/red]'

    def test_markup_in_the_input_applies_no_style(self):
        assert styles_of(as_plain('[red]evil[/red]')) == set()

    @pytest.mark.parametrize('hostile', [
        '[bold]', '[/]', '[link=http://x]y[/link]', '[#ff0000]', '[on blue]',
        '[blink]', '[reverse]x', '[[nested]]',
    ])
    def test_hostile_markup_survives_verbatim(self, hostile):
        assert render(as_plain(hostile)).plain == hostile

    def test_accepts_a_path(self):
        p = Path('/tmp/[weird]/name.txt')
        assert render(as_plain(p)).plain == str(p)

    def test_role_applies_a_style(self):
        assert sty(Sty.ERR) in styles_of(as_plain('x', Sty.ERR))

    def test_role_does_not_disturb_the_content(self):
        assert render(as_plain('x', Sty.ERR)).plain == 'x'

    def test_role_styles_hostile_content_without_interpreting_it(self):
        """The role is ours, the text is not — both must hold at once."""
        out = as_plain('[red]evil', Sty.MUTED)
        assert render(out).plain == '[red]evil'
        assert sty(Sty.MUTED) in styles_of(out)

    def test_without_a_role_no_style_is_applied(self):
        assert styles_of(as_plain('x')) == set()

    def test_empty_input(self):
        assert render(as_plain('')).plain == ''


class TestFmt:
    def test_returns_markup_as_a_str(self):
        assert isinstance(fmt('hello {}', 'world'), str)

    def test_substitutes_positionally(self):
        assert render(fmt('a {} c', 'b')).plain == 'a b c'

    def test_multiple_placeholders(self):
        assert render(fmt('{} and {}', 'x', 'y')).plain == 'x and y'

    def test_markup_in_an_argument_is_inert(self):
        """The template is ours; the arguments are whatever the filesystem holds."""
        assert render(fmt('file: {}', '[red]evil')).plain == 'file: [red]evil'

    def test_argument_markup_applies_no_style(self):
        assert styles_of(fmt('file: {}', '[red]evil')) == set()

    @pytest.mark.parametrize('hostile', ['[bold]', '[/]', '[on blue]x'])
    def test_hostile_arguments(self, hostile):
        assert render(fmt('note: {}', hostile)).plain == f'note: {hostile}'

    def test_accepts_non_string_arguments(self):
        assert render(fmt('{} files', 42)).plain == '42 files'

    def test_accepts_a_path_argument(self):
        p = Path('/a/[b].txt')
        assert render(fmt('gone: {}', p)).plain == f'gone: {p}'

    def test_accepts_an_exception_argument(self):
        """OSError messages carry the filename — and therefore arbitrary brackets."""
        assert 'boom' in render(fmt('failed: {}', OSError('boom'))).plain

    def test_exception_message_with_brackets_is_inert(self):
        exc = OSError("cannot open '[weird]/f.txt'")
        assert '[weird]' in render(fmt('failed: {}', exc)).plain

    def test_role_applies_a_style(self):
        assert sty(Sty.WARN) in styles_of(fmt('x {}', 'y', role=Sty.WARN))

    def test_no_arguments(self):
        assert render(fmt('static text')).plain == 'static text'


# ══════════════════════════════════════════════════════════════════════════════
#  pygments_theme
# ══════════════════════════════════════════════════════════════════════════════

class _App:
    def __init__(self, theme=None):
        if theme is not None:
            self.theme = theme


class TestPygmentsTheme:
    @pytest.mark.parametrize('textual_theme, expected', [
        ('textual-dark',     'ansi_dark'),
        ('textual-light',    'ansi_light'),
        ('nord',             'nord'),
        ('gruvbox',          'gruvbox-dark'),
        ('dracula',          'dracula'),
        ('monokai',          'monokai'),
        ('tokyo-night',      'one-dark'),
        ('catppuccin-mocha', 'one-dark'),
        ('solarized-light',  'solarized-light'),
        ('solarized-dark',   'solarized-dark'),
    ])
    def test_known_themes_map(self, textual_theme, expected):
        assert pygments_theme(_App(textual_theme)) == expected

    @pytest.mark.parametrize('unknown', ['not-a-theme', '', 'DARK', 'nord2', 'custom'])
    def test_unknown_theme_falls_back(self, unknown):
        assert pygments_theme(_App(unknown)) == _PYGMENTS_FALLBACK

    def test_missing_attribute_falls_back(self):
        """Textual versions differ on whether App.theme exists at all."""
        assert pygments_theme(_App()) == _PYGMENTS_FALLBACK

    def test_never_raises(self):
        for app in (_App(), _App(''), _App(None), object()):
            assert isinstance(pygments_theme(app), str)

    def test_result_is_a_real_pygments_style(self):
        """A bad name raises inside Syntax at render time — in the middle of a dialog."""
        from pygments.styles import get_style_by_name
        for textual_theme in ('textual-dark', 'nord', 'unknown-theme'):
            name = pygments_theme(_App(textual_theme))
            if not name.startswith('ansi_'):        # ansi_* are Rich's, not Pygments'
                get_style_by_name(name)