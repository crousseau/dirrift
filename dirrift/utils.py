# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""
General-purpose helpers with no domain knowledge.

``fmt_size``      — bytes → human-readable string  (1.2 MiB, 934.0 B …)
``fmt_mtime``     — epoch float → readable timestamp  (2024-03-15 14:22)
``resolve_workers`` — interprets --jobs value: 0=auto, negative=cpu−N
``on_device``     — stat-based same-filesystem guard for --same-fs walks
"""
from __future__ import annotations

import os
from datetime import datetime

from pathlib import Path

# ── debug log (survives Textual's stream hijacking) ──────────────────────────
_DBG = open('/tmp/dirrift.log', 'w')

SIZE_UNITS = ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB')
SIZE_BASE  = 1024


def dbg(msg: str) -> None:
    _DBG.write(msg + '\n')
    _DBG.flush()


def fmt_size(n: int | None) -> str:
    """Human-readable size using binary units."""
    if n is None or n < 0:
        return '-'
    val = float(n)
    for unit in SIZE_UNITS[:-1]:
        if abs(val) < SIZE_BASE:
            return f'{val:.1f} {unit}'
        val /= SIZE_BASE
    return f'{val:.1f} {SIZE_UNITS[-1]}'


def fmt_mtime(ts: float | None) -> str:
    """Human-readable mtime.  Returns '-' for None/zero."""
    if ts is None or ts <= 0:
        return '-'
    return datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M')


def resolve_workers(n: int) -> int:
    """Resolve worker count.  0 = auto, negative = cpu_count − |n|."""
    cpus = os.cpu_count() or 4
    if n < 0:
        return max(cpus + n, 1)
    return cpus if n == 0 else n


def on_device(path: Path, dev: int) -> bool:
    """True when *path* lives on filesystem device *dev*."""
    try:
        return path.stat().st_dev == dev
    except OSError:
        return False
