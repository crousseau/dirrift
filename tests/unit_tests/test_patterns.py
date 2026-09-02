# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.patterns — gitignore-style include/exclude rules."""
from __future__ import annotations

import pytest

from dirrift.patterns import (DEFAULT_EXCLUDES, PathRules, _parse, _usable, load_exclude_file)

#: appended to force PathRules onto the ordered path; cannot match a real name
_NEVER = '!__dirrift_never_matches__'


def _fast_and_slow(patterns: tuple[str, ...]) -> tuple[PathRules, PathRules]:
    """Same rules, once through the bucketed matcher and once through last-match-wins."""
    fast = PathRules(patterns)
    slow = PathRules(patterns + (_NEVER,))
    assert fast._fast is not None, 'expected the fast path'
    assert slow._fast is None,     'expected the ordered path'
    return fast, slow


# ── _usable ───────────────────────────────────────────────────────────────────

class TestUsable:
    @pytest.mark.parametrize('raw', ['*.log', '  *.log  ', '!keep.log', '/build/', 'a/b/c'])
    def test_accepts_real_patterns(self, raw):
        assert _usable(raw) is True

    @pytest.mark.parametrize('raw', ['', '   ', '\t', '# comment', '   # indented'])
    def test_rejects_blank_and_comments(self, raw):
        assert _usable(raw) is False

    @pytest.mark.parametrize('raw', ['!', '! ', '/', '!/', '///'])
    def test_rejects_patterns_with_no_body(self, raw):
        assert _usable(raw) is False

    def test_bang_is_not_a_comment(self):
        """Only '#' comments — '!' always negates."""
        assert _usable('!#notacomment') is True


# ── _parse ────────────────────────────────────────────────────────────────────

class TestParse:
    @pytest.mark.parametrize('raw, pattern, negate, scope, dir_only', [
        ('*.log',       '*.log',  False, 'basename', False),
        ('!*.log',      '*.log',  True,  'basename', False),
        ('build/',      'build',  False, 'basename', True),
        ('!build/',     'build',  True,  'basename', True),
        ('/build',      'build',  False, 'anchored', False),
        ('/build/',     'build',  False, 'anchored', True),
        ('a/b',         'a/b',    False, 'pathwise', False),
        ('a/b/',        'a/b',    False, 'pathwise', True),
        ('/a/b',        'a/b',    False, 'anchored', False),
        ('!  spaced  ', 'spaced', True,  'basename', False),
    ])
    def test_parses(self, raw, pattern, negate, scope, dir_only):
        r = _parse(raw)
        assert (r.pattern, r.negate, r.scope, r.dir_only) == (pattern, negate, scope, dir_only)

    def test_leading_slash_is_an_anchor_not_text(self):
        """'/build' must not try to match a path literally beginning with a slash."""
        assert _parse('/build').pattern == 'build'


# ── scope semantics ───────────────────────────────────────────────────────────

class TestBasenameScope:
    @pytest.mark.parametrize('rel, name, expected', [
        ('app.log',            'app.log',  True),
        ('var/app.log',        'app.log',  True),
        ('a/b/c/deep.log',     'deep.log', True),
        ('app.log.bak',        'app.log.bak', False),
        ('notes.txt',          'notes.txt',   False),
    ])
    def test_matches_at_any_depth(self, rel, name, expected):
        assert PathRules(('*.log',)).skips(rel, name, False) is expected


class TestAnchoredScope:
    @pytest.mark.parametrize('rel, name, expected', [
        ('build',      'build', True),
        ('src/build',  'build', False),
        ('a/b/build',  'build', False),
    ])
    def test_matches_only_at_root(self, rel, name, expected):
        assert PathRules(('/build',)).skips(rel, name, True) is expected


class TestPathwiseScope:
    @pytest.mark.parametrize('rel, expected', [
        ('src/gen',        True),
        ('a/src/gen',      True),      # pathwise rules float to any depth
        ('a/b/src/gen',    True),
        ('src/other',      False),
        ('gen',            False),
    ])
    def test_matches_subpath_at_any_depth(self, rel, expected):
        assert PathRules(('src/gen',)).skips(rel, rel.rsplit('/', 1)[-1], False) is expected


class TestDirOnly:
    def test_matches_directory(self):
        assert PathRules(('build/',)).skips('build', 'build', True) is True

    def test_does_not_match_file_of_same_name(self):
        assert PathRules(('build/',)).skips('build', 'build', False) is False

    def test_plain_rule_matches_both(self):
        rules = PathRules(('build',))
        assert rules.skips('build', 'build', True)  is True
        assert rules.skips('build', 'build', False) is True


# ── glob metacharacters ───────────────────────────────────────────────────────

class TestGlobs:
    @pytest.mark.parametrize('pattern, rel, expected', [
        ('*.log',      'a.log',        True),
        ('*.log',      '.log',         True),      # empty stem is still a match
        ('a?c.txt',    'abc.txt',      True),
        ('a?c.txt',    'ac.txt',       False),
        ('[abc].txt',  'b.txt',        True),
        ('[abc].txt',  'd.txt',        False),
        ('[!abc].txt', 'd.txt',        True),
        ('[!abc].txt', 'a.txt',        False),
    ])
    def test_basename_globs(self, pattern, rel, expected):
        assert PathRules((pattern,)).skips(rel, rel, False) is expected

    @pytest.mark.parametrize('rel, expected', [
        ('src/a.log',       True),
        ('src/deep/a.log',  False),     # '*' does not cross a separator
    ])
    def test_single_star_stays_in_segment(self, rel, expected):
        assert PathRules(('src/*.log',)).skips(rel, rel.rsplit('/', 1)[-1], False) is expected

    @pytest.mark.parametrize('rel, expected', [
        ('a/b',        True),           # '**/' is an optional component
        ('a/x/b',      True),
        ('a/x/y/z/b',  True),
        ('b',          False),
        ('a/b/c',      False),
    ])
    def test_double_star_crosses_separators(self, rel, expected):
        assert PathRules(('a/**/b',)).skips(rel, rel.rsplit('/', 1)[-1], False) is expected


# ── negation / last match wins ────────────────────────────────────────────────

class TestNegation:
    def test_reinclude_after_exclude(self):
        rules = PathRules(('*.log', '!keep.log'))
        assert rules.skips('keep.log', 'keep.log', False) is False
        assert rules.skips('drop.log', 'drop.log', False) is True

    def test_order_matters_last_match_wins(self):
        """Reversing the pair means the broad rule fires last and wins."""
        rules = PathRules(('!keep.log', '*.log'))
        assert rules.skips('keep.log', 'keep.log', False) is True

    def test_reinclude_then_reexclude(self):
        rules = PathRules(('build/', '!build/', 'build/'))
        assert rules.skips('build', 'build', True) is True

    def test_negation_disables_the_fast_path(self):
        assert PathRules(('*.log',))._fast is not None
        assert PathRules(('*.log', '!k.log'))._fast is None


# ── fast path must agree with the ordered path ────────────────────────────────

class TestMatcherEquivalence:
    CASES = [
        ('app.log',          'app.log',  False),
        ('var/app.log',      'app.log',  False),
        ('build',            'build',    True),
        ('src/build',        'build',    True),
        ('src/gen',          'gen',      False),
        ('a/src/gen',        'gen',      False),
        ('deep/a/b/x.tmp',   'x.tmp',    False),
        ('notes.txt',        'notes.txt', False),
        ('.DS_Store',        '.DS_Store', False),
    ]

    @pytest.mark.parametrize('rel, name, is_dir', CASES)
    def test_same_verdict(self, rel, name, is_dir):
        patterns = ('*.log', '/build', 'src/gen', '*.tmp', '.DS_Store')
        fast, slow = _fast_and_slow(patterns)
        assert fast.skips(rel, name, is_dir) == slow.skips(rel, name, is_dir)


# ── bookkeeping ───────────────────────────────────────────────────────────────

class TestPathRulesObject:
    def test_empty_is_falsy(self):
        assert not PathRules(())

    def test_populated_is_truthy(self):
        assert PathRules(('*.log',))

    def test_len_counts_usable_rules_only(self):
        assert len(PathRules(('*.log', '', '# comment', 'build/'))) == 2

    def test_patterns_are_kept_verbatim(self):
        """Session clones rules per scanner from .patterns — it must survive round-trip."""
        raw = ('*.log', '# comment', '!keep.log')
        assert PathRules(raw).patterns == raw

    def test_hits_counts_skips_only(self):
        rules = PathRules(('*.log',))
        rules.skips('a.log',  'a.log',  False)
        rules.skips('b.txt',  'b.txt',  False)
        rules.skips('c.log',  'c.log',  False)
        assert rules.hits == 2

    def test_no_rules_never_skips(self):
        assert PathRules(()).skips('anything', 'anything', False) is False


# ── defaults ──────────────────────────────────────────────────────────────────

class TestDefaultExcludes:
    def test_all_are_usable(self):
        assert all(_usable(p) for p in DEFAULT_EXCLUDES)

    @pytest.mark.parametrize('pattern', [p for p in DEFAULT_EXCLUDES if p.endswith('/')])
    def test_trailing_slash_means_dir_only(self, pattern):
        assert _parse(pattern).dir_only is True

    @pytest.mark.parametrize('rel, name, is_dir', [
        ('.snapshot',                   '.snapshot',   True),
        ('lost+found',                  'lost+found',  True),
        ('.DS_Store',                   '.DS_Store',   False),
        ('deep/nested/.DS_Store',       '.DS_Store',   False),
        ('Thumbs.db',                   'Thumbs.db',   False),
        ('._resource',                  '._resource',  False),
        ('x.dirrift_tmp',               'x.dirrift_tmp', False),
        ('.nfs00000abc',                '.nfs00000abc',  False),
    ])
    def test_skips_known_junk(self, rel, name, is_dir):
        assert PathRules(DEFAULT_EXCLUDES).skips(rel, name, is_dir) is True

    @pytest.mark.parametrize('rel, name, is_dir', [
        ('report.pdf',        'report.pdf',  False),
        ('src',               'src',         True),
        ('.gitignore',        '.gitignore',  False),   # dotfiles are not junk by default
        ('data/.env',         '.env',        False),
        ('snapshot.tar',      'snapshot.tar', False),  # not '.snapshot/'
    ])
    def test_keeps_ordinary_entries(self, rel, name, is_dir):
        assert PathRules(DEFAULT_EXCLUDES).skips(rel, name, is_dir) is False


# ── load_exclude_file ─────────────────────────────────────────────────────────

class TestLoadExcludeFile:
    def test_reads_patterns(self, tmp_path):
        f = tmp_path / 'excludes.txt'
        f.write_text('*.log\nbuild/\n', encoding='utf-8')
        assert load_exclude_file(f) == ('*.log', 'build/')

    def test_drops_blanks_and_comments(self, tmp_path):
        f = tmp_path / 'excludes.txt'
        f.write_text('# header\n\n*.log\n   \n# another\nbuild/\n', encoding='utf-8')
        assert load_exclude_file(f) == ('*.log', 'build/')

    def test_strips_surrounding_whitespace(self, tmp_path):
        f = tmp_path / 'excludes.txt'
        f.write_text('   *.log   \n\tbuild/\t\n', encoding='utf-8')
        assert load_exclude_file(f) == ('*.log', 'build/')

    def test_keeps_negations(self, tmp_path):
        f = tmp_path / 'excludes.txt'
        f.write_text('*.log\n!keep.log\n', encoding='utf-8')
        assert load_exclude_file(f) == ('*.log', '!keep.log')

    def test_empty_file_yields_empty_tuple(self, tmp_path):
        f = tmp_path / 'excludes.txt'
        f.write_text('', encoding='utf-8')
        assert load_exclude_file(f) == ()

    def test_missing_file_raises_oserror(self, tmp_path):
        """cli.parse_args turns this into a p.error() — it must be an OSError."""
        with pytest.raises(OSError):
            load_exclude_file(tmp_path / 'nope.txt')

    def test_undecodable_bytes_do_not_raise(self, tmp_path):
        """errors='replace' — a stray latin-1 line must not kill the run."""
        f = tmp_path / 'excludes.txt'
        f.write_bytes(b'*.log\n\xff\xfe bad\n')
        assert '*.log' in load_exclude_file(f)
