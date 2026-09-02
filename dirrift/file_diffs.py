# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""External and built-in diff tool support.

Tool discovery
--------------
``find_diff_tool()``      — resolves $DIRRIFT_DIFF, then first available candidate
``available_diff_tools()`` — all candidates present on PATH

Tool classification
-------------------
``_GUI_PROGS``  — launched detached, polled for early crash (meld, code …)
``_TUI_PROGS``  — terminal suspended, runs in foreground (vimdiff, nvim …)
everything else — output captured and displayed in ``DiffOutputScreen``

Text detection
--------------
``is_text_file()`` — MIME lookup + null-byte sniff; gates diff availability

Built-in diff
-------------
``builtin_diff()`` — stdlib ``difflib.unified_diff``, no external tools needed
"""
from __future__ import annotations

import os
import shutil

import difflib
import mimetypes

from pathlib import Path

from dirrift.utils import fmt_size, MIB, KIB

DIFF_TOOL_ENV        = 'DIRRIFT_DIFF'
DIFF_TOOL_CANDIDATES = ('delta', 'meld', 'code --diff', 'nvim -d', 'vimdiff', 'diff')
_GUI_PROGS = frozenset({'meld', 'kdiff3', 'bcompare', 'code', 'codium', 'opendiff', 'winmerge', 'p4merge'})
_TUI_PROGS = frozenset({'delta', 'vimdiff', 'nvim', 'vim', 'nvi'})

# MIME types that are text but don't start with 'text/'
_TEXT_MIME_EXTRA = frozenset({
    'application/json', 'application/xml', 'application/javascript',
    'application/x-sh', 'application/x-python', 'application/toml',
})


MAX_DIFF_BYTES = 8 * MIB        # difflib is O(n²)-ish on large inputs


def is_text_file(path: Path, sample: int = 8 * KIB) -> bool:
    """Return True if *path* is safe to diff as text.

    Checks the OS MIME database first (covers ~1000 known types).
    Falls back to null-byte sniffing for unknown or missing extensions.
    """
    mime, _ = mimetypes.guess_type(str(path))
    if mime is not None:
        return mime.startswith('text/') or mime in _TEXT_MIME_EXTRA
    try:
        with open(path, 'rb') as fh:
            return b'\x00' not in fh.read(sample)
    except OSError:
        return False


def builtin_diff(left: Path, right: Path, max_bytes: int = MAX_DIFF_BYTES) -> str:
    """Unified diff via stdlib.

    .. note::
        Refuses inputs too large for difflib.
    """
    try:
        for p in (left, right):
            size = p.stat().st_size
            if size > max_bytes:
                return (f'{p.name} is {fmt_size(size)} — larger than the '
                        f'{fmt_size(max_bytes)} built-in diff limit.\n'
                        f'Use an external tool: DIRRIFT_DIFF="vimdiff" or "meld".')
        l_lines = left.read_text(errors='replace').splitlines(keepends=True)
        r_lines = right.read_text(errors='replace').splitlines(keepends=True)
        return ''.join(difflib.unified_diff(l_lines, r_lines, fromfile=str(left), tofile=str(right)))
    except OSError as e:
        return f'read error: {e}'


def find_diff_tool() -> str | None:
    """Resolve diff tool: $DIRRIFT_DIFF first, then first available candidate."""
    tool = os.environ.get(DIFF_TOOL_ENV, '').strip()
    if tool:
        return tool
    for t in DIFF_TOOL_CANDIDATES:
        if shutil.which(t.split()[0]):
            return t
    return None


def available_diff_tools() -> list[str]:
    """All candidates currently available on PATH."""
    return [t for t in DIFF_TOOL_CANDIDATES if shutil.which(t.split()[0])]
