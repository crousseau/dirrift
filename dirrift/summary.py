# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""What the summary bar and confirm dialogs *claim*, as pure functions.

Kept out of ``app`` so the claims can be tested without Textual: these strings
are what a user reads before deciding to delete a tree, so they must never be
more confident than the comparison was.

``bar_widths``        — split the bar's cells between statuses, exactly, never hiding one
``similarity_bar``    — proportional status bar; errors are a red segment, first
``subset_relation``   — "IDENTICAL TREES" / "L ⊆ R" — withheld while anything is unverified
``delete_breakdown``  — what a delete batch is really about to remove
``overwrite_warning`` — what ``<`` / ``>`` destroys
``selection_notes``   — caveats about the selection (off-screen rows, skipped files),
                        shared by every confirm dialog
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable

from dirrift.model import BAR_ORDER, BAR_STYLES, BAR_WIDTH, FileEntry, FileStatus, Side
from dirrift.styling import Sty, styled


def bar_widths(counts: list[int], width: int) -> list[int]:
    """Split *width* cells between *counts*, proportionally, summing to exactly *width*.

    Three guarantees, in priority order:

    1. a zero count gets zero cells — nothing is drawn that is not there;
    2. a non-zero count gets at least one cell — one error in a million stays visible;
    3. the cells add up to *width* exactly — the bar never grows or shrinks.

    Largest-remainder apportionment: floor every exact share, then hand the
    cells left over to the largest fractional parts.  The minimum-one rule can
    over-allocate; the excess is taken back from whoever is furthest above
    their exact share.  Ties go to the earlier entry, so the result is stable.
    """
    total = sum(counts)
    if total == 0 or width <= 0:
        return [0] * len(counts)
    exact = [n * width / total for n in counts]
    alloc = [max(1, int(e)) if n else 0 for n, e in zip(counts, exact)]
    while sum(alloc) < width:                    # give: largest shortfall first
        i = max(range(len(counts)), key=lambda k: (counts[k] > 0, exact[k] - alloc[k], -k))
        alloc[i] += 1
    while sum(alloc) > width:                    # take back: never below the 1-cell floor
        candidates = [k for k in range(len(counts)) if alloc[k] > 1]
        if not candidates:                       # more non-zero statuses than cells
            break
        i = max(candidates, key=lambda k: (alloc[k] - exact[k], -k))
        alloc[i] -= 1
    return alloc


def similarity_bar(counts: Counter, total: int) -> str:
    """Colored proportional bar showing status breakdown, plus the identical share.

    The percentage truncates: it reads 100% only when every file is identical.
    """
    if total == 0:
        return ''
    widths = bar_widths([counts.get(s, 0) for s in BAR_ORDER], BAR_WIDTH)
    parts = []
    for status, w in zip(BAR_ORDER, widths):
        if w:
            role, char = BAR_STYLES[status]
            parts.append(styled(char * w, role))
    pct = counts.get(FileStatus.IDENTICAL, 0) * 100 // total
    return ''.join(parts) + f' {pct}%≡'


def subset_relation(counts: Counter) -> str | None:
    """Set relationship between the trees, or a refusal to claim one.

    An ERROR entry was never compared.  Claiming identity — or a subset — over
    it is exactly the statement someone acts on with ``rm -rf``.
    """
    if counts[FileStatus.ERROR]:
        return styled(f'✗ {counts[FileStatus.ERROR]:,} unverified — no identity claim', Sty.ST_ERROR)
    if counts[FileStatus.DIFFERENT]:
        return None                                       # any diff breaks subset relation
    left_only, right_only = counts[FileStatus.LEFT_ONLY], counts[FileStatus.RIGHT_ONLY]
    if not left_only and not right_only:
        return styled('≡ IDENTICAL TREES', Sty.OK)
    if not left_only:
        return styled(f'L ⊆ R  (left is a subset, {right_only} extra in right)', Sty.ST_RIGHT)
    if not right_only:
        return styled(f'R ⊆ L  (right is a subset, {left_only} extra in left)', Sty.ST_LEFT)
    return None


def _files(n: int) -> str:
    """'1 file', '3 files'."""
    return f'{n:,} file' if n == 1 else f'{n:,} files'


def _singular_or_plural(n: int, singular: str, plural: str) -> str:
    """The word that fits a count of *n*: ``_singular_or_plural(1, 'has', 'have')`` is 'has'."""
    return singular if n == 1 else plural


def _counted(pairs: Iterable[tuple[int, str]]) -> list[str]:
    """Keep the lines whose count is non-zero."""
    return [text for n, text in pairs if n]


def delete_breakdown(entries: Iterable[FileEntry], side: Side) -> list[str]:
    """Plain-text lines describing what deleting *entries* from *side* means.

    Ordered by danger: files with no other copy first.  Lines with a zero count
    are omitted.  Plain text — the dialog renders it with ``markup=False``.
    """
    only_here = {Side.LEFT: FileStatus.LEFT_ONLY, Side.RIGHT: FileStatus.RIGHT_ONLY}[side]
    c = Counter(e.status for e in entries)
    n_only_here, n_errors = c[only_here], c[FileStatus.ERROR]
    n_different, n_identical = c[FileStatus.DIFFERENT], c[FileStatus.IDENTICAL]
    other = side.other.label
    return _counted([
        (n_only_here, f'⚠ {_files(n_only_here)} {_singular_or_plural(n_only_here, "exists", "exist")}'
                      f' ONLY on {side.label} — no other copy,'
                      f' {_singular_or_plural(n_only_here, "it", "they")} will be gone'),
        (n_errors,    f'⚠ {_files(n_errors)} could not be compared (errors) — unverified'),
        (n_different, f'{_files(n_different)} {_singular_or_plural(n_different, "differs", "differ")}'
                      f' from the {other} version (that version stays)'),
        (n_identical, f'{_files(n_identical)} {_singular_or_plural(n_identical, "has", "have")}'
                      f' an identical copy on {other}'),
    ])


def overwrite_warning(lose: Side) -> list[str]:
    """What ``<`` / ``>`` destroys: the losing side's version, with no undo."""
    return [f'The {lose.label} version of each file is replaced and cannot be recovered.']


def selection_notes(n_hidden: int = 0, n_refused: int = 0) -> list[str]:
    """Caveats about the selection itself, shared by every confirm dialog.

    *n_hidden* — targets not on screen (hidden ≡, filtered out, collapsed) but
    included anyway, typically because a directory or stale marks were acted on.
    *n_refused* — targets dropped because one side is not a regular file or link.
    """
    return _counted([
        (n_hidden,  f'{n_hidden:,} of these are not shown right now (hidden ≡, filtered or collapsed)'),
        (n_refused, f'{n_refused:,} non-regular file(s) will be skipped'),
    ])