# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""Path inclusion / exclusion rules.

Rules
-----
``Rule``       — one parsed pattern: text, negation, scope, dir-only flag
``PathRules``  — ordered rule list, gitignore semantics (last match wins)
``_Matcher``   — fast path used when no rule negates: literals in a set,
                 wildcards fused into one alternation per bucket

Defaults
--------
``DEFAULT_EXCLUDES``   — pathological filesystem entries + desktop metadata
``load_exclude_file``  — read patterns from a file, one per line
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from dirrift.utils import glob_to_regex

# Tier 1 — pathological: these break or explode a scan
_EXCLUDES_FILESYSTEM = (
    '.snapshot/',                    # NetApp — N read-only copies of the whole tree
    '.zfs/',                         # ZFS snapshots — same
    '.nfs*',                         # NFS silly-rename; appear/vanish mid-scan
    '.fuse_hidden*',                 # FUSE deleted-but-open
    'lost+found/',                   # fsck recovery, root-owned, unreadable
    '$RECYCLE.BIN/',                 # Windows
    'System Volume Information/',    # Windows
    '.Trash-*/',                     # freedesktop trash
    '*.dirrift_tmp',                 # dirrift's own temp files (on interrupted copies)
    '.dirrift-conflicts.jsonl',      # dirrift's own conflict log
)

# Tier 2 — desktop metadata: irrelevant to content comparison, but harmless if scanned
_EXCLUDES_DESKTOP = (
    '.DS_Store',                     # macOS Finder, one per browsed directory
    '._*',                           # macOS AppleDouble sidecars
    '.Spotlight-V100/', '.fseventsd/', '.TemporaryItems/', '.DocumentRevisions-V100/',
    '.Trashes/', '.apdisk', '__MACOSX/',
    'Thumbs.db', 'ehthumbs.db', 'desktop.ini',   # Windows
)

DEFAULT_EXCLUDES = _EXCLUDES_FILESYSTEM + _EXCLUDES_DESKTOP

# TODO: add EXCLUDE_VCS = ('.git/', '.svn/', '.hg/') behind --exclude-vcs

# REFACTOR: to model ??
Scope = Literal['anchored', 'pathwise', 'basename']

_META = re.compile(r'[*?\[]')


# RAFACTOR: to model ??
@dataclass(frozen=True)
class Rule:
    pattern:  str
    negate:   bool    # '!' prefix — re-include
    scope:    Scope
    dir_only: bool


def _usable(raw: str) -> bool:
    """Blank lines and ``#`` comments are dropped; ``!`` is never a comment."""
    p = raw.strip()
    if not p or p.startswith('#'):
        return False
    return bool(p.lstrip('!').strip().strip('/'))


def _parse(raw: str) -> Rule:
    p = raw.strip()
    negate = p.startswith('!')
    if negate:
        p = p[1:].strip()
    dir_only = p.endswith('/')
    p = p.rstrip('/')
    anchored = p.startswith('/')
    p = p.lstrip('/')          # the '/' is an anchoring marker, not text to match
    if anchored:
        scope: Scope = 'anchored'
    elif '/' in p:
        scope = 'pathwise'
    else:
        scope = 'basename'
    return Rule(p, negate, scope, dir_only)


def _source(rule: Rule) -> str:
    """Regex source for *rule*, unanchored at both ends (callers fullmatch)."""
    body = glob_to_regex(rule.pattern)
    if rule.scope == 'pathwise':
        return '(?:.*/)?' + body       # match at any depth
    return body


@lru_cache(maxsize=4096)
def _compiled(source: str) -> re.Pattern[str]:
    return re.compile(source)


def _matches(rule: Rule, rel: str, name: str, is_dir: bool) -> bool:
    if rule.dir_only and not is_dir:
        return False
    subject = name if rule.scope == 'basename' else rel
    return _compiled(_source(rule)).fullmatch(subject) is not None


class _Matcher:
    """Bucketed matcher — only valid when no rule negates.

    A single fused alternation cannot express *last match wins*, so ``PathRules``
    only builds one when every rule excludes.  Buckets are keyed by
    ``(scope, dir_only)``; literals go in a set, wildcards into one regex.
    """

    __slots__ = ('_lit', '_rx')

    def __init__(self, rules: tuple[Rule, ...]) -> None:
        self._lit: dict[tuple[Scope, bool], set[str]] = {}
        parts:     dict[tuple[Scope, bool], list[str]] = {}
        for r in rules:
            key = (r.scope, r.dir_only)
            # 'pathwise' literals still need the (?:.*/)? prefix — not a set lookup
            if r.scope == 'pathwise' or _META.search(r.pattern):
                parts.setdefault(key, []).append(_source(r))
            else:
                self._lit.setdefault(key, set()).add(r.pattern)
        self._rx: dict[tuple[Scope, bool], re.Pattern[str]] = {
            key: re.compile('|'.join(f'(?:{s})' for s in srcs))
            for key, srcs in parts.items()
        }

    def any_match(self, rel: str, name: str, is_dir: bool) -> bool:
        for dir_only in ((False, True) if is_dir else (False,)):
            if name in self._lit.get(('basename', dir_only), ()):
                return True
            if rel in self._lit.get(('anchored', dir_only), ()):
                return True
            rx = self._rx.get(('basename', dir_only))
            if rx is not None and rx.fullmatch(name):
                return True
            for scope in ('anchored', 'pathwise'):
                rx = self._rx.get((scope, dir_only))
                if rx is not None and rx.fullmatch(rel):
                    return True
        return False


class PathRules:
    """Ordered path rules, gitignore-style: last match wins, ``!`` re-includes.

    - trailing ``/``  → directories only (pruned, not descended into)
    - leading  ``/``  → anchored at the root
    - embedded ``/``  → matched against the root-relative path
    - otherwise       → matched against the basename at any depth
    - ``*`` stays within a segment; ``**`` crosses separators
    - leading ``!``   → re-include a path a previous rule skipped

    .. NOTE::
        A file cannot be re-included if a parent directory was skipped by a
        directory rule — the walk never descends into it.  Same constraint as
        ``.gitignore``.
    """

    __slots__ = ('patterns', 'rules', 'hits', '_fast', '_ordered')

    def __init__(self, patterns: tuple[str, ...] = ()) -> None:
        self.patterns = tuple(patterns)
        self.rules = tuple(_parse(p) for p in patterns if _usable(p))
        self.hits = 0
        if any(r.negate for r in self.rules):
            self._fast, self._ordered = None, self.rules      # correctness path
        else:
            self._fast, self._ordered = _Matcher(self.rules), None          # speed path

    def __bool__(self) -> bool:
        return bool(self.rules)

    def __len__(self) -> int:
        return len(self.rules)

    def skips(self, rel: str, name: str, is_dir: bool) -> bool:
        if self._fast is not None:
            hit = self._fast.any_match(rel, name, is_dir)
        else:
            hit = False
            for r in self._ordered:                # last match wins
                if _matches(r, rel, name, is_dir):
                    hit = not r.negate
        if hit:
            self.hits += 1
        return hit


def load_exclude_file(path: Path) -> tuple[str, ...]:
    """Read patterns from *path*, one per line.  Blanks and ``#`` are dropped."""
    lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
    return tuple(ln for ln in (l.strip() for l in lines) if _usable(ln))