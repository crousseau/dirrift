# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.styling."""
import pytest
from dirrift.styling import Sty, set_theme, sty, styled, pygments_theme, _THEMES, _PYGMENTS_FALLBACK


class TestSty:
    def test_all_roles_defined(self):
        expected = {'OK', 'WARN', 'ERR', 'INFO', 'MUTED', 'ACCENT',
                    'ST_SAME', 'ST_DIFF', 'ST_LEFT', 'ST_RIGHT'}
        assert {m.name for m in Sty} == expected

    def test_roles_are_unique(self):
        values = [m.value for m in Sty]
        assert len(values) == len(set(values))


class TestThemes:
    @pytest.mark.parametrize('theme_name', list(_THEMES))
    def test_theme_covers_all_roles(self, theme_name):
        theme = _THEMES[theme_name]
        for role in Sty:
            assert role in theme, f'{theme_name} missing role {role}'

    @pytest.mark.parametrize('theme_name', list(_THEMES))
    def test_all_values_are_strings(self, theme_name):
        for role, val in _THEMES[theme_name].items():
            assert isinstance(val, str), f'{role} → {val!r} is not a string'

    @pytest.mark.parametrize('theme_name', list(_THEMES))
    def test_set_theme(self, theme_name):
        set_theme(theme_name)
        assert sty(Sty.OK) == _THEMES[theme_name][Sty.OK]
        set_theme('dark')  # restore

    def test_dark_and_light_differ(self):
        diffs = [r for r in Sty if _THEMES['dark'][r] != _THEMES['light'][r]]
        assert diffs, 'dark and light themes are identical'


class TestStyFn:
    def setup_method(self):
        set_theme('dark')

    @pytest.mark.parametrize('role', list(Sty))
    def test_returns_nonempty_string(self, role):
        result = sty(role)
        assert isinstance(result, str) and result

    def test_matches_active_theme(self):
        assert sty(Sty.ERR) == _THEMES['dark'][Sty.ERR]


class TestStyled:
    def setup_method(self):
        set_theme('dark')

    @pytest.mark.parametrize('role', list(Sty))
    def test_wraps_text_for_all_roles(self, role):
        result = styled('hello', role)
        colour = _THEMES['dark'][role]
        assert result == f'[{colour}]hello[/{colour}]'

    def test_empty_text(self):
        colour = _THEMES['dark'][Sty.WARN]
        assert styled('', Sty.WARN) == f'[{colour}][/{colour}]'

    def test_changes_with_theme(self):
        dark = styled('x', Sty.ST_DIFF)
        set_theme('light')
        light = styled('x', Sty.ST_DIFF)
        set_theme('dark')
        assert dark != light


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
    def test_known_theme_maps_correctly(self, textual_theme, expected):
        class FakeApp:
            theme = textual_theme
        assert pygments_theme(FakeApp()) == expected

    @pytest.mark.parametrize('bad', ['unknown-theme', '', 'DARK', 'nord2'])
    def test_unknown_theme_falls_back(self, bad):
        class FakeApp:
            theme = bad
        assert pygments_theme(FakeApp()) == _PYGMENTS_FALLBACK

    def test_missing_theme_attr_falls_back(self):
        assert pygments_theme(object()) == _PYGMENTS_FALLBACK
