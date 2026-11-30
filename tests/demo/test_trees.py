"""
Smoke tests for the demo fixture.

Validates that the generated trees have the expected structure,
status distribution, and diffable text content.  These tests also
serve as a sanity check before recording the demo GIF.
"""
from __future__ import annotations
import mimetypes
from collections import Counter
from pathlib import Path

import pytest

from dirrift.scanner import scan_directory, compare_directories
from dirrift.model import FileStatus


def test_both_sides_exist(demo_trees):
    assert demo_trees.left.is_dir()
    assert demo_trees.right.is_dir()


def test_expected_status_counts(demo_trees):
    dt = demo_trees
    assert dt.n_left_only  > 0,  'should have left-only files'
    assert dt.n_right_only > 0,  'should have right-only files'
    assert dt.n_different  > 0,  'should have differing files'
    assert dt.n_identical  > dt.n_different, 'most files should be identical'


def test_compare_agrees_with_fixture(demo_trees):
    """compare_directories() must agree with apply_differences() counts."""
    dt = demo_trees
    left  = scan_directory(dt.left)
    right = scan_directory(dt.right)
    entries = compare_directories(left, right, algo='md5', workers=4)   # md5: no [fast] extra needed
    c = Counter(e.status for e in entries)

    assert c[FileStatus.LEFT_ONLY]  == dt.n_left_only
    assert c[FileStatus.RIGHT_ONLY] == dt.n_right_only
    assert c[FileStatus.DIFFERENT]  >= dt.n_different


def test_text_files_are_proper_utf8(demo_trees):
    """Text files must be valid UTF-8 with real content and no null bytes."""
    text_files = [
        f for f in demo_trees.left.rglob('*')
        if f.is_file()
        and (mimetypes.guess_type(str(f))[0] or '').startswith('text/')
        or f.suffix in ('.json', '.md', '.csv', '.m3u', '.txt')
    ]
    assert len(text_files) >= 10, 'need enough text files to test diffing'
    for f in text_files[:10]:
        content = f.read_bytes()
        assert b'\x00' not in content, f'{f.name} contains null bytes'
        text = content.decode('utf-8')      # raises if invalid UTF-8
        assert len(text.strip()) > 0, f'{f.name} is empty'


def test_some_text_files_differ(demo_trees):
    """At least some text files (metadata.json, README.md) differ between sides."""
    different_text: list[Path] = []
    for lf in demo_trees.left.rglob('*.json'):
        rf = demo_trees.right / lf.relative_to(demo_trees.left)
        if rf.exists() and lf.read_bytes() != rf.read_bytes():
            different_text.append(lf)
    assert len(different_text) > 0, 'need differing text files for diff tool tests'


def test_tree_depth(demo_trees):
    """Files should be nested at least 2 levels deep (artist/album/track)."""
    depths = [len(f.relative_to(demo_trees.left).parts)
              for f in demo_trees.left.rglob('*') if f.is_file()]
    assert max(depths) >= 3, 'expected artist/album/track nesting'


@pytest.mark.slow
def test_stable_path_fixture(demo_trees_stable):
    """/tmp/dirrift_demo exists and matches the session fixture structure."""
    assert demo_trees_stable.is_dir()
    assert (demo_trees_stable / 'music_laptop').is_dir()
    assert (demo_trees_stable / 'music_nas').is_dir()
