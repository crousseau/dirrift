"""
Session-scoped demo tree fixture.

Builds two realistic music library trees with deterministic differences.
Only runs when tests in tests/demo/ are collected — never slows unit tests.
"""
from __future__ import annotations
import shutil
from collections import namedtuple
import pytest

# import the builders from the standalone script so they stay in sync
from tools.make_demo import build_tree, apply_differences
import random

DemoTrees = namedtuple('DemoTrees', [
    'left', 'right',
    'n_identical', 'n_different', 'n_left_only', 'n_right_only',
])


@pytest.fixture(scope='session')
def demo_trees(tmp_path_factory) -> DemoTrees:
    """Two music library trees with known, deterministic differences.

    Expensive — session-scoped so it only builds once per pytest run.
    Contains proper text files (metadata.json, README.md, catalog.csv)
    suitable for diff tool testing.
    """
    base  = tmp_path_factory.mktemp('dirrift_demo')
    left  = base / 'music_laptop'
    right = base / 'music_nas'

    build_tree(left, salt='shared')
    shutil.copytree(left, right)
    rng = random.Random(42)
    counts = apply_differences(left, right, rng)

    return DemoTrees(left, right, *counts)
