#!/usr/bin/env python3
# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# Paris Brain Institute (Institut du Cerveau) — Laboratory of structural plasticity
# https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity
# SPDX-License-Identifier: GPL-3.0-or-later
"""Deterministic two-tree generator for tests, manual runs and GIF recording.

``CATALOGUE``          — artist → album → track names, the shape of the tree
``build_tree``         — write one full library under a root; binary audio +
                         diffable text files (metadata.json, README.md, catalog.csv)
``apply_differences``  — turn an identical copy into a realistic diff:
                         left-only, right-only, same-size content changes,
                         and text-file edits.  Returns the four status counts.

Content is keyed on path+salt via sha256, so two runs with the same salt
produce byte-identical trees and the status counts are reproducible.

Runnable directly::

    python tools/make_demo.py                # ~50 MB total
    python tools/make_demo.py --audio-kb 500 # ~500 MB
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import shutil
import sys
from pathlib import Path

# ── catalogue ────────────────────────────────────────────────────────────────

CATALOGUE: dict[str, dict[str, list[str]]] = {
    'Beethoven': {
        'Symphony No 9':   ['01 - Allegro.flac', '02 - Scherzo.flac',
                            '03 - Adagio.flac', '04 - Ode to Joy.flac'],
        'Piano Sonatas':   ['01 - Moonlight.flac', '02 - Pathetique.flac',
                            '03 - Appassionata.flac'],
        'String Quartets': ['01 - Op 18 No 1.flac', '02 - Op 59 No 1.flac', '03 - Op 131.flac'],
    },
    'Mozart': {
        'Requiem':              ['01 - Introitus.flac', '02 - Kyrie.flac',
                                 '03 - Dies Irae.flac', '04 - Lacrimosa.flac'],
        'Piano Concerto No 21': ['01 - Allegro.flac', '02 - Andante.flac',
                                 '03 - Allegro Vivace.flac'],
        'Symphony No 40':       ['01 - Molto Allegro.flac', '02 - Andante.flac',
                                 '03 - Menuetto.flac', '04 - Allegro Assai.flac'],
    },
    'Bach': {
        'Goldberg Variations':   [f'{i+1:02d} - Variation {i}.flac' for i in range(30)],
        'Cello Suites':          [f'{i+1:02d} - Suite {i+1}.flac' for i in range(6)],
        'Well Tempered Clavier': [f'{i+1:02d} - Prelude and Fugue {i+1}.flac' for i in range(12)],
    },
    'Coltrane': {
        'A Love Supreme': ['01 - Acknowledgement.flac', '02 - Resolution.flac',
                           '03 - Pursuance.flac', '04 - Psalm.flac'],
        'Giant Steps':    ['01 - Giant Steps.flac', '02 - Cousin Mary.flac',
                           '03 - Countdown.flac', '04 - Spiral.flac'],
        'Blue Train':     ['01 - Blue Train.flac', "02 - Moment's Notice.flac",
                           '03 - Locomotion.flac', "04 - I'm Old Fashioned.flac"],
    },
    'Miles Davis': {
        'Kind of Blue': ['01 - So What.flac', '02 - Freddie Freeloader.flac',
                         '03 - Blue in Green.flac', '04 - All Blues.flac'],
        'Bitches Brew': ["01 - Pharaoh's Dance.flac", '02 - Bitches Brew.flac',
                         '03 - Spanish Key.flac', '04 - Miles Runs the Voodoo Down.flac'],
    },
    'Led Zeppelin': {
        'Led Zeppelin IV':   ['01 - Black Dog.flac', '02 - Rock and Roll.flac',
                              '03 - The Battle of Evermore.flac', '04 - Stairway to Heaven.flac',
                              '05 - Misty Mountain Hop.flac', '06 - Four Sticks.flac',
                              '07 - Going to California.flac', '08 - When the Levee Breaks.flac'],
        'Physical Graffiti': ['01 - Custard Pie.flac', '02 - The Rover.flac',
                              '03 - In My Time of Dying.flac', '04 - Houses of the Holy.flac',
                              '05 - Trampled Under Foot.flac', '06 - Kashmir.flac'],
    },
}

DEFAULT_AUDIO_RANGE = (50_000, 200_000)      # ~50 MB for both trees
REALISTIC_AUDIO_RANGE = (15_000_000, 80_000_000)  # ~10 GB — use with care


# ── deterministic content ─────────────────────────────────────────────────────

def _fake_bytes(path: str, size: int, salt: str = '') -> bytes:
    """Deterministic pseudo-random bytes keyed on path + salt."""
    h = hashlib.sha256(f'{path}:{salt}'.encode()).digest()
    return (h * (size // len(h) + 1))[:size]


def _metadata_json(artist: str, album: str, tracks: list[str], salt: str) -> str:
    """Album metadata as JSON — fields vary with salt so LEFT/RIGHT can diverge."""
    rng = random.Random(f'{artist}:{album}:{salt}')
    return json.dumps({
        'artist':     artist,
        'album':      album,
        'year':       rng.randint(1950, 2023),
        'tracks':     [{'number': i + 1, 'title': t.split(' - ', 1)[-1].removesuffix('.flac')}
                       for i, t in enumerate(tracks)],
        'bitrate':    rng.choice([320, 256, 192, 'lossless']),
        'source':     rng.choice(['CD', 'vinyl', 'digital download', 'streaming']),
        'remastered': rng.choice([True, False]),
        'notes':      (f'Ripped on {rng.randint(2010, 2024)}-'
                       f'{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}'),
    }, indent=2) + '\n'


def _album_readme(artist: str, album: str, salt: str) -> str:
    """Per-album markdown README — a good showcase target for the diff viewer."""
    rng = random.Random(f'{artist}:{album}:{salt}:readme')
    lines = [
        f'# {artist} — {album}', '',
        (f'Added to library: {rng.randint(2010, 2024)}-'
         f'{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}'),
        f'Format: FLAC {rng.choice(["16bit/44.1kHz", "24bit/96kHz", "24bit/192kHz"])}',
        f'Source: {rng.choice(["CD rip", "Vinyl rip", "HDtracks", "Bandcamp", "Qobuz"])}',
        '', '## Notes', '',
        rng.choice([
            'Excellent pressing, no surface noise.',
            'Some minor crackle on track 3.',
            'Perfect digital transfer.',
            'Remaster sounds slightly compressed but overall excellent.',
            'Original pressing, dynamic range intact.',
            f'Volume normalised to {rng.randint(-14, -8)} LUFS.',
        ]),
    ]
    if rng.random() > 0.5:
        lines += ['', f'Tags verified: {rng.choice(["MusicBrainz", "Discogs", "manual"])}']
    return '\n'.join(lines) + '\n'


def _catalog_csv(salt: str) -> str:
    """Whole-library CSV index — multi-line text diff target."""
    rng = random.Random(salt)
    lines = ['artist,album,tracks,format,size_mb,rating']
    for artist, albums in CATALOGUE.items():
        for album, tracks in albums.items():
            lines.append(','.join([artist, album, str(len(tracks)),
                                   rng.choice(['FLAC', 'MP3 320', 'MP3 256']),
                                   str(rng.randint(50, 500)), str(rng.randint(3, 5))]))
    return '\n'.join(lines) + '\n'


def _playlist_m3u(salt: str) -> str:
    """M3U playlist referencing real tracks in the tree."""
    rng = random.Random(salt)
    lines = ['#EXTM3U', f'# Generated playlist — {salt}', '']
    for artist, albums in CATALOGUE.items():
        for album, tracks in albums.items():
            for t in rng.sample(tracks, min(2, len(tracks))):
                lines.append(f'#EXTINF:-1,{artist} - {t.removesuffix(".flac")}')
                lines.append(f'{artist}/{album}/{t}')
    return '\n'.join(lines) + '\n'


# ── tree builder ──────────────────────────────────────────────────────────────

def build_tree(root: Path, salt: str, audio_size_range: tuple[int, int] = DEFAULT_AUDIO_RANGE) -> None:
    """Write a complete fake music library under *root*.

    *audio_size_range* bounds the fake audio file sizes in bytes.  The default
    keeps both trees under ~50 MB; pass ``REALISTIC_AUDIO_RANGE`` for real sizes.
    """
    root.mkdir(parents=True, exist_ok=True)
    rng = random.Random(salt)
    lo, hi = audio_size_range

    for artist, albums in CATALOGUE.items():
        for album, tracks in albums.items():
            d = root / artist / album
            d.mkdir(parents=True, exist_ok=True)

            for track in tracks:                                    # binary audio
                key = f'{artist}/{album}/{track}'
                (d / track).write_bytes(_fake_bytes(key, rng.randint(lo, hi), salt))

            cover_key = f'{artist}/{album}/cover.jpg'                # binary image
            (d / 'cover.jpg').write_bytes(
                _fake_bytes(cover_key, max(2048, rng.randint(lo // 10, hi // 10)), salt))

            (d / 'metadata.json').write_text(_metadata_json(artist, album, tracks, salt), encoding='utf-8')
            (d / 'README.md').write_text(_album_readme(artist, album, salt), encoding='utf-8')

    (root / 'catalog.csv').write_text(_catalog_csv(salt), encoding='utf-8')
    (root / 'playlist.m3u').write_text(_playlist_m3u(salt), encoding='utf-8')
    (root / 'notes.txt').write_text(f'Music library — {salt}\nLast updated: see git log\n', encoding='utf-8')


# ── difference injection ──────────────────────────────────────────────────────

def apply_differences(left: Path, right: Path, rng: random.Random) -> tuple[int, int, int, int]:
    """Diverge two identical trees in a controlled way.

    Returns ``(n_identical, n_different, n_left_only, n_right_only)`` matching
    exactly what ``compare_directories`` should report afterwards.
    """
    all_files = sorted(f.relative_to(right) for f in right.rglob('*') if f.is_file())
    rng.shuffle(all_files)
    n = len(all_files)

    n_left_only = max(1, n * 8 // 100)                              # delete from right
    for rel in all_files[:n_left_only]:
        (right / rel).unlink()

    n_right_only = max(1, n * 8 // 100)                             # delete from left
    for rel in all_files[n_left_only: n_left_only + n_right_only]:
        (left / rel).unlink()

    new_imports = [("_new_imports/Beethoven - Wellington's Victory.flac", False),
                   ('_new_imports/notes.txt', True)]
    for rel, is_text in new_imports:                                # right-only additions
        p = right / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if is_text:
            p.write_text('Newly acquired — not yet in left library\n', encoding='utf-8')
        else:
            p.write_bytes(_fake_bytes(rel, rng.randint(80_000, 200_000), 'new'))
        n_right_only += 1

    remaining = all_files[n_left_only + n_right_only:]
    audio = [f for f in remaining if f.suffix == '.flac' and (right / f).exists()]
    n_different = max(1, len(audio) * 10 // 100)
    for rel in audio[:n_different]:                                 # same size, new content
        target = right / rel
        target.write_bytes(_fake_bytes(str(rel), target.stat().st_size, 'MODIFIED'))

    text_targets = [f for f in remaining
                    if f.name in ('metadata.json', 'README.md') and (right / f).exists()]
    for rel in text_targets[:max(1, len(text_targets) * 20 // 100)]:  # text edits
        parts = rel.parts
        if len(parts) < 3:
            continue
        artist, album = parts[0], parts[1]
        tracks = CATALOGUE.get(artist, {}).get(album, [])
        target = right / rel
        if rel.name == 'metadata.json':
            target.write_text(_metadata_json(artist, album, tracks, 'MODIFIED'), encoding='utf-8')
        else:
            target.write_text(_album_readme(artist, album, 'MODIFIED'), encoding='utf-8')
        n_different += 1

    n_identical = n - n_left_only - (n_right_only - len(new_imports)) - n_different
    return n_identical, n_different, n_left_only, n_right_only


# ── script entry point ────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description='Generate two demo directory trees.')
    p.add_argument('--out', type=Path, default=Path('demo_data'), help='output base dir')
    p.add_argument('--audio-kb', type=int, default=100, help='KB per fake track (default: 100)')
    p.add_argument('--realistic', action='store_true', help='use 15–80 MB tracks (~10 GB total) ⚠')
    opts = p.parse_args(argv)

    base, left, right = opts.out, opts.out / 'music_laptop', opts.out / 'music_nas'
    rng_range = REALISTIC_AUDIO_RANGE if opts.realistic else (opts.audio_kb * 1024, opts.audio_kb * 2048)

    n_tracks = sum(len(t) for a in CATALOGUE.values() for t in a.values())
    print(f'Estimated total: ~{n_tracks * rng_range[1] * 2 / 1_000_000:.0f} MB', file=sys.stderr)

    if base.exists():
        shutil.rmtree(base)
    print(f'Building LEFT  {left}', file=sys.stderr)
    build_tree(left, salt='shared', audio_size_range=rng_range)
    print(f'Building RIGHT {right}', file=sys.stderr)
    shutil.copytree(left, right)

    print('Applying differences…', file=sys.stderr)
    ni, nd, nl, nr = apply_differences(left, right, random.Random(42))
    print(f'\n  ≡ {ni} identical  ≠ {nd} different  ← {nl} left-only  → {nr} right-only', file=sys.stderr)
    print(f'\nTry:  python -m dirrift {left} {right}', file=sys.stderr)


if __name__ == '__main__':
    main()
