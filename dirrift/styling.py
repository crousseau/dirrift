# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""Semantic colour roles and Rich markup helpers.

``Sty`` maps human intent (OK, WARN, ST_DIFF …) to Rich style strings.
``styled(text, role)`` wraps text in Rich markup tags.
``sty(role)`` returns the raw style string for ``Text(style=…)`` calls.
Themes are swapped at runtime via ``set_theme()`` — called by the app's
``watch_dark()`` reactor on Ctrl-D.
``pygments_theme(app)`` maps the active Textual theme to the closest
Pygments theme name for syntax-highlighted diff output.
"""
from __future__ import annotations

from enum import Enum, auto
from typing import TYPE_CHECKING

from rich.markup import escape as _escape

if TYPE_CHECKING:
    from textual.app import App


class Sty(Enum):
    """Semantic colour roles — no raw colour strings outside _THEMES."""
    OK = auto(); WARN = auto(); ERR = auto(); INFO = auto()
    MUTED = auto(); ACCENT = auto()
    ST_SAME = auto(); ST_DIFF = auto(); ST_LEFT = auto(); ST_RIGHT = auto(); ST_ERROR = auto()


_THEMES: dict[str, dict[Sty, str]] = {
    'dark': {
        Sty.OK: 'green', Sty.WARN: 'yellow', Sty.ERR: 'red',
        Sty.INFO: 'blue', Sty.MUTED: 'dim', Sty.ACCENT: 'bold',
        Sty.ST_SAME: 'dim', Sty.ST_DIFF: 'bold yellow',
        Sty.ST_LEFT: 'bold cyan', Sty.ST_RIGHT: 'bold medium_purple',
        Sty.ST_ERROR: 'bold red',
    },
    'light': {
        Sty.OK: 'dark_green', Sty.WARN: 'dark_orange', Sty.ERR: 'red3',
        Sty.INFO: 'dark_blue', Sty.MUTED: 'dim', Sty.ACCENT: 'bold',
        Sty.ST_SAME: 'dim', Sty.ST_DIFF: 'bold dark_orange',
        Sty.ST_LEFT: 'bold dark_cyan', Sty.ST_RIGHT: 'bold purple',
        Sty.ST_ERROR: 'bold red',
    },
}

_active_theme: dict[Sty, str] = _THEMES['dark']


def set_theme(name: str) -> None:
    global _active_theme
    _active_theme = _THEMES[name]


def sty(role: Sty) -> str:
    """Raw Rich style string for *role* — use with ``Text(style=…)``."""
    return _active_theme[role]


def styled(text: str, role: Sty) -> str:
    """Wrap *text* in Rich markup for the given semantic *role*."""
    s = _active_theme[role]
    return f'[{s}]{text}[/{s}]'


def fmt(template: str, *args: object, role: Sty | None = None) -> str:
    """Interpolate *args* into *template*, escaping every argument.

    The template is ours — markup allowed.  The arguments are data — never
    markup.  This is the inverse default of an f-string: you cannot inject a
    filename without going through the escape.

        fmt('file gone: {}', p.name, role=Sty.ERR)
        fmt('{} failed ({}): {}', prog, rc, err[:120], role=Sty.ERR)
    """
    safe = tuple(_escape(str(a)) for a in args)
    out = template.format(*safe)
    return styled(out, role) if role is not None else out


def as_plain(text: object, role: Sty | None = None) -> str:
    """Render *text* as literal characters, never as Rich markup.

    Paths, exception messages and subprocess output are **data**.  Interpolated
    raw, a filename like ``report[final].txt`` silently loses ``[final]``, and
    ``foo[/].bar`` raises MarkupError — from inside a progress callback, which
    aborts the surrounding hash pass.

    Pass *role* to colour it at the same time::

        as_plain(path)                      # safe, unstyled
        as_plain(f'file gone: {p.name}', Sty.ERR)
    """
    safe = _escape(str(text))
    return styled(safe, role) if role is not None else safe

# ── pygments theme mapping (for DiffOutputScreen) ────────────────────────────
_TEXTUAL_TO_PYGMENTS = {
    'textual-dark':     'ansi_dark',
    'textual-light':    'ansi_light',
    'nord':             'nord',
    'gruvbox':          'gruvbox-dark',
    'dracula':          'dracula',
    'monokai':          'monokai',
    'tokyo-night':      'one-dark',
    'catppuccin-mocha': 'one-dark',
    'solarized-light':  'solarized-light',
    'solarized-dark':   'solarized-dark',
}
_PYGMENTS_FALLBACK = 'ansi_dark'


def pygments_theme(app: App) -> str:
    """Best-effort Pygments theme matching the active Textual theme."""
    name = getattr(app, 'theme', None)
    return _TEXTUAL_TO_PYGMENTS.get(name, _PYGMENTS_FALLBACK)
