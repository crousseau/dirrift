#!/usr/bin/env python3
# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build fake trees with known contents, then open the TUI on them.

    python tests/demo/manual_test.py --small            # 5 files, instant
    python tests/demo/manual_test.py --small --dry-run  # safe to hammer d/D/c/b
    python tests/demo/manual_test.py --audio-kb 200     # full library, ~100 MB
    python tests/demo/manual_test.py --keep             # reuse last build

Not collected by pytest (no `test_` prefix on the callable).
"""
from __future__ import annotations

import argparse
import random
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))   # repo root

from tools.make_demo import CATALOGUE, REALISTIC_AUDIO_RANGE, apply_differences, build_tree

BASE  = Path('/tmp/dirrift_manual_test')
LEFT  = BASE / 'music_laptop'
RIGHT = BASE / 'music_nas'


def build_small(left: Path, right: Path) -> None:
    """Five files covering every status — instant, ideal for UI checks."""
    for root in (left, right):
        (root / 'sub').mkdir(parents=True, exist_ok=True)
        (root / 'same.txt').write_text('identical content\n')
        (root / 'sub' / 'nested.txt').write_text('also identical\n')
    (left  / 'diff.txt').write_text('left ver')      # same size as right → needs hash
    (right / 'diff.txt').write_text('rght ver')
    (left  / 'left_only.txt').write_text('only on left\n')
    (right / 'right_only.txt').write_text('only on right\n')
    print('  ≡ 2 identical   ≠ 1 different   ← 1 left-only   → 1 right-only', file=sys.stderr)


def build_full(left: Path, right: Path, audio_kb: int, realistic: bool) -> None:
    rng_range = REALISTIC_AUDIO_RANGE if realistic else (audio_kb * 1024, audio_kb * 2048)
    n_tracks = sum(len(t) for a in CATALOGUE.values() for t in a.values())
    print(f'  estimated total: ~{n_tracks * rng_range[1] * 2 / 1_000_000:.0f} MB', file=sys.stderr)
    build_tree(left, salt='shared', audio_size_range=rng_range)
    shutil.copytree(left, right)
    ni, nd, nl, nr = apply_differences(left, right, random.Random(42))
    print(f'  ≡ {ni} identical   ≠ {nd} different   ← {nl} left-only   → {nr} right-only',
          file=sys.stderr)


def run() -> None:
    p = argparse.ArgumentParser(description='Build fake trees and launch the dirrift TUI.')
    p.add_argument('--small', action='store_true', help='5-file tree instead of full library')
    p.add_argument('--keep', action='store_true', help='reuse existing trees, skip rebuild')
    p.add_argument('--dry-run', action='store_true', help='open TUI read-only')
    p.add_argument('--show-identical', action='store_true', help='show ≡ rows on startup')
    p.add_argument('--audio-kb', type=int, default=100, help='KB per fake track (default: 100)')
    p.add_argument('--realistic', action='store_true', help='15–80 MB tracks (~10 GB) ⚠')
    p.add_argument('--hash', default='md5', help='hash algorithm (default: md5)')
    opts = p.parse_args()

    if BASE.exists() and opts.keep:
        print(f'Reusing {BASE}', file=sys.stderr)
    else:
        if BASE.exists():
            shutil.rmtree(BASE)
        LEFT.mkdir(parents=True)
        print(f'Building trees in {BASE}', file=sys.stderr)
        if opts.small:
            build_small(LEFT, RIGHT)
        else:
            build_full(LEFT, RIGHT, opts.audio_kb, opts.realistic)

    print(f'\nL: {LEFT}\nR: {RIGHT}\n' + '─' * 60, file=sys.stderr)

    from dirrift.cli import main as cli_main                # late — keeps --help fast
    argv = [str(LEFT), str(RIGHT), '-H', opts.hash]
    if opts.dry_run:
        argv.append('--dry-run')
    if opts.show_identical:
        argv.append('--show-identical')
    cli_main(argv)


if __name__ == '__main__':
    run()
