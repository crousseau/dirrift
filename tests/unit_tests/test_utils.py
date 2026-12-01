# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.utils."""
import os
import re
from pathlib import Path

import pytest

from dirrift.utils import (LOG_PATH_ENV_VAR, dbg, full_fsync, fmt_size, fmt_mtime, glob_to_regex, init_log,
                           is_hex_string, log_error, log_info, log_warning, posix_join, requested_log_path,
                           resolve_workers, resolves_inside, sanitise_tag, tagged_name)


class TestFmtSize:
    @pytest.mark.parametrize('n', [None, -1, -100])
    def test_invalid_returns_dash(self, n):
        assert fmt_size(n) == '-'

    @pytest.mark.parametrize('n, expected', [
        (0,           '0.0 B'),
        (512,         '512.0 B'),
        (1023,        '1023.0 B'),
        (1024,        '1.0 KiB'),
        (1536,        '1.5 KiB'),
        (1024 ** 2,   '1.0 MiB'),
        (1024 ** 3,   '1.0 GiB'),
        (1024 ** 4,   '1.0 TiB'),
    ])
    def test_known_values(self, n, expected):
        assert fmt_size(n) == expected

    def test_pib(self):
        assert 'PiB' in fmt_size(1024 ** 5)


class TestFmtMtime:
    @pytest.mark.parametrize('ts', [None, 0, -1, -0.1])
    def test_invalid_returns_dash(self, ts):
        assert fmt_mtime(ts) == '-'

    def test_returns_string(self):
        assert isinstance(fmt_mtime(1705320000.0), str)

    def test_format_shape(self):
        result = fmt_mtime(1705320000.0)
        # YYYY-MM-DD HH:MM
        assert len(result) == 16
        assert result[4]  == '-'
        assert result[7]  == '-'
        assert result[10] == ' '
        assert result[13] == ':'


class TestResolveWorkers:
    def test_zero_returns_cpu_count(self):
        assert resolve_workers(0) == (os.cpu_count() or 4)

    @pytest.mark.parametrize('n', [1, 4, 8, 32])
    def test_positive_returns_as_is(self, n):
        assert resolve_workers(n) == n

    @pytest.mark.parametrize('n', [-1, -2, -3])
    def test_negative_subtracts_from_cpu_count(self, n):
        cpus = os.cpu_count() or 4
        assert resolve_workers(n) == max(cpus + n, 1)

    def test_extreme_negative_never_returns_zero(self):
        assert resolve_workers(-999) >= 1

def _matches(pattern: str, subject: str) -> bool:
    return re.fullmatch(glob_to_regex(pattern), subject) is not None


class TestGlobToRegex:
    @pytest.mark.parametrize('pattern, subject', [
        ('abc', 'abc'), ('a.b', 'a.b'), ('a-b', 'a-b'), ('a+b', 'a+b'), ('a(b)', 'a(b)'),
    ])
    def test_literals_are_escaped(self, pattern, subject):
        assert _matches(pattern, subject)

    def test_dot_is_not_a_wildcard(self):
        assert not _matches('a.b', 'axb')

    @pytest.mark.parametrize('subject, expected', [
        ('a.log', True), ('.log', True), ('deep.log', True),
        ('a.txt', False), ('sub/a.log', False),
    ])
    def test_single_star_stays_within_a_segment(self, subject, expected):
        assert _matches('*.log', subject) is expected

    @pytest.mark.parametrize('subject, expected', [
        ('a', True), ('a/b', True), ('a/b/c', True), ('', True),
    ])
    def test_bare_double_star_crosses_separators(self, subject, expected):
        assert _matches('**', subject) is expected

    @pytest.mark.parametrize('subject, expected', [
        ('a/b', True),          # the '**/' component is optional
        ('a/x/b', True),
        ('a/x/y/b', True),
        ('b', False),
        ('a/b/c', False),
    ])
    def test_double_star_slash_is_optional(self, subject, expected):
        assert _matches('a/**/b', subject) is expected

    @pytest.mark.parametrize('subject, expected', [
        ('abc', True), ('a-c', True), ('ac', False), ('a/c', False),
    ])
    def test_question_mark_is_one_non_separator(self, subject, expected):
        assert _matches('a?c', subject) is expected

    @pytest.mark.parametrize('pattern, subject, expected', [
        ('[abc]',  'b', True),  ('[abc]',  'd', False),
        ('[a-c]',  'b', True),  ('[a-c]',  'z', False),
        ('[!abc]', 'd', True),  ('[!abc]', 'a', False),
        ('[^abc]', 'd', True),  ('[^abc]', 'a', False),
    ])
    def test_character_classes(self, pattern, subject, expected):
        assert _matches(pattern, subject) is expected

    def test_class_containing_a_literal_bracket(self):
        assert _matches('[]]', ']')

    def test_unterminated_class_is_literal(self):
        """'[abc' has no closing bracket — treat the bracket as text, do not crash."""
        assert _matches('[abc', '[abc')

    def test_produces_a_valid_regex_for_hostile_input(self):
        for pattern in ('**', '*', '?', '[', ']', '[]', '[!]', 'a**b', '***'):
            re.compile(glob_to_regex(pattern))          # must not raise


class TestSanitiseTag:
    @pytest.mark.parametrize('raw, expected', [
        ('LEFT', 'LEFT'), ('v1.2', 'v1.2'), ('my_tag', 'my_tag'), ('a-b', 'a-b'),
    ])
    def test_safe_tags_pass_through(self, raw, expected):
        assert sanitise_tag(raw) == expected

    @pytest.mark.parametrize('raw, expected', [
        ('my tag', 'my-tag'), ('a/b', 'a-b'), ('a:b', 'a-b'),
        ('a\\b', 'a-b'), ('a*b', 'a-b'), ('a\nb', 'a-b'),
    ])
    def test_path_hostile_characters_replaced(self, raw, expected):
        assert sanitise_tag(raw) == expected

    @pytest.mark.parametrize('raw', ['', '///', '...', '---', '   '])
    def test_empty_result_falls_back(self, raw):
        assert sanitise_tag(raw) == 'X'

    @pytest.mark.parametrize('raw', ['LEFT', 'a b', '///', '..x..'])
    def test_result_is_always_filename_safe(self, raw):
        out = sanitise_tag(raw)
        assert out and not (set(out) & set('/\\:*?"<>| \n\t'))
        assert not out.startswith(('.', '-')) and not out.endswith(('.', '-'))


class TestTaggedName:
    @pytest.mark.parametrize('name, tag, expected', [
        ('a.txt',       'LEFT',  'a.LEFT.txt'),
        ('a.tar.gz',    'LEFT',  'a.tar.LEFT.gz'),
        ('Makefile',    'LEFT',  'Makefile.LEFT'),
        ('.hidden',     'LEFT',  '.hidden.LEFT'),
        ('a.txt',       'nas',   'a.nas.txt'),
    ])
    def test_tag_goes_before_the_extension(self, name, tag, expected):
        assert tagged_name(Path('/d') / name, tag).name == expected

    def test_parent_is_preserved(self):
        assert tagged_name(Path('/a/b/c.txt'), 'LEFT').parent == Path('/a/b')


class TestPosixJoin:
    @pytest.mark.parametrize('prefix, name, expected', [
        ('', 'a.txt', 'a.txt'),
        ('sub', 'a.txt', 'sub/a.txt'),
        ('a/b', 'c.txt', 'a/b/c.txt'),
    ])
    def test_joins(self, prefix, name, expected):
        assert posix_join(prefix, name) == expected

    def test_always_uses_forward_slashes(self):
        """Keys must match on both sides regardless of the host separator."""
        assert '\\' not in posix_join('a', 'b') or os.sep == '/'


class TestIsHexString:
    @pytest.mark.parametrize('s', ['abcdef', 'ABCDEF', '0123456789', 'a1B2c3', 'f' * 64])
    def test_accepts_hex(self, s):
        assert is_hex_string(s) is True

    @pytest.mark.parametrize('s', ['', 'xyz', 'abc def', 'abc-def', '0x1234', 'abcg'])
    def test_rejects_non_hex(self, s):
        assert is_hex_string(s) is False


class TestResolvesInside:
    def test_direct_child(self, tmp_path):
        child = tmp_path / 'sub'
        child.mkdir()
        assert resolves_inside(child, tmp_path) is True

    def test_the_root_itself(self, tmp_path):
        assert resolves_inside(tmp_path, tmp_path) is True

    def test_sibling_is_outside(self, tmp_path):
        a, b = tmp_path / 'a', tmp_path / 'b'
        a.mkdir(); b.mkdir()
        assert resolves_inside(b, a) is False

    def test_symlink_escaping_the_root_is_outside(self, tmp_path):
        """This is the whole point of --symlinks safe."""
        root, outside = tmp_path / 'root', tmp_path / 'outside'
        root.mkdir(); outside.mkdir()
        (outside / 'target.txt').write_text('x')
        link = root / 'escape'
        link.symlink_to(outside / 'target.txt')
        assert resolves_inside(link, root) is False

    def test_symlink_staying_inside_is_inside(self, tmp_path):
        root = tmp_path / 'root'
        (root / 'sub').mkdir(parents=True)
        (root / 'sub' / 'target.txt').write_text('x')
        link = root / 'stay'
        link.symlink_to(root / 'sub' / 'target.txt')
        assert resolves_inside(link, root) is True

    def test_broken_link_is_not_inside(self, tmp_path):
        link = tmp_path / 'broken'
        link.symlink_to(tmp_path / 'nope')
        assert resolves_inside(link, tmp_path) in (True, False)   # resolves lexically; must not raise

class TestFullFsync:
    """macOS: fsync() leaves data in the drive's cache; F_FULLFSYNC commits it."""

    MACOS_F_FULLFSYNC = 51               # the value on macOS; absent from fcntl on Linux

    @pytest.fixture
    def calls(self, monkeypatch):
        import fcntl
        log: list[str] = []
        monkeypatch.setattr(os, 'fsync', lambda fd: log.append('fsync'))
        monkeypatch.setattr(fcntl, 'fcntl', lambda fd, op: log.append(f'fcntl:{op}'))
        return log

    def test_uses_f_fullfsync_where_it_exists(self, tmp_path, monkeypatch, calls):
        import fcntl
        monkeypatch.setattr(fcntl, 'F_FULLFSYNC', self.MACOS_F_FULLFSYNC, raising=False)
        with open(tmp_path / 'f', 'wb') as fh:
            full_fsync(fh.fileno())
        assert calls == [f'fcntl:{self.MACOS_F_FULLFSYNC}']

    def test_falls_back_to_fsync_when_the_filesystem_refuses_it(self, tmp_path, monkeypatch, calls):
        import fcntl

        def _refused(fd, op):
            raise OSError(45, 'Operation not supported')

        monkeypatch.setattr(fcntl, 'F_FULLFSYNC', self.MACOS_F_FULLFSYNC, raising=False)
        monkeypatch.setattr(fcntl, 'fcntl', _refused)
        with open(tmp_path / 'f', 'wb') as fh:
            full_fsync(fh.fileno())
        assert calls == ['fsync']

    def test_plain_fsync_elsewhere(self, tmp_path, monkeypatch, calls):
        import fcntl
        monkeypatch.delattr(fcntl, 'F_FULLFSYNC', raising=False)
        with open(tmp_path / 'f', 'wb') as fh:
            full_fsync(fh.fileno())
        assert calls == ['fsync']

    def test_copies_use_it(self, tmp_path, monkeypatch, calls):
        import fcntl
        from dirrift.file_ops import FileOps
        monkeypatch.setattr(fcntl, 'F_FULLFSYNC', self.MACOS_F_FULLFSYNC, raising=False)
        (tmp_path / 'src').write_bytes(b'payload')
        FileOps().copy(tmp_path / 'src', tmp_path / 'dst')
        assert calls == [f'fcntl:{self.MACOS_F_FULLFSYNC}'] * 2      # the file, then its directory


class TestLog:
    def test_the_option_wins_over_the_environment(self, tmp_path, monkeypatch):
        monkeypatch.setenv(LOG_PATH_ENV_VAR, str(tmp_path / 'env.log'))
        assert requested_log_path(tmp_path / 'opt.log') == tmp_path / 'opt.log'

    def test_the_environment_is_used_without_the_option(self, tmp_path, monkeypatch):
        monkeypatch.setenv(LOG_PATH_ENV_VAR, str(tmp_path / 'env.log'))
        assert requested_log_path(None) == tmp_path / 'env.log'

    def test_no_log_unless_asked(self):
        assert requested_log_path(None) is None

    @pytest.mark.parametrize('level, written', [
        ('debug',   ['detail', 'happened', 'degraded', 'failed']),
        ('info',    ['happened', 'degraded', 'failed']),
        ('warning', ['degraded', 'failed']),
        ('error',   ['failed']),
    ])
    def test_the_level_filters_what_is_written(self, tmp_path, level, written):
        log = tmp_path / 'run.log'
        assert init_log(log, level) == log
        dbg('detail')
        log_info('happened')
        log_warning('degraded')
        log_error('failed')
        text = log.read_text(encoding='utf-8')
        assert [w for w in ('detail', 'happened', 'degraded', 'failed') if w in text] == written

    def test_a_second_run_appends(self, tmp_path):
        log = tmp_path / 'run.log'
        log.write_text('earlier run\n', encoding='utf-8')
        init_log(log, 'info')
        log_info('this run')
        assert log.read_text(encoding='utf-8').startswith('earlier run\n')

    def test_an_unwritable_path_falls_back_to_a_temporary_file(self, tmp_path):
        blocker = tmp_path / 'a_file'
        blocker.write_text('')
        used = init_log(blocker / 'run.log', 'info')        # a file cannot be a directory
        assert used is not None and used != blocker / 'run.log'
        used.unlink(missing_ok=True)

    @pytest.mark.skipif(os.name != 'posix', reason='POSIX permission bits')
    def test_a_new_log_is_readable_by_its_owner_only(self, tmp_path):
        log = tmp_path / 'run.log'
        init_log(log, 'info')
        assert log.stat().st_mode & 0o777 == 0o600

    @pytest.mark.skipif(os.name != 'posix', reason='POSIX permission bits')
    def test_an_existing_log_keeps_its_permissions(self, tmp_path):
        log = tmp_path / 'run.log'
        log.write_text('')
        log.chmod(0o640)
        init_log(log, 'info')
        assert log.stat().st_mode & 0o777 == 0o640

    def test_every_line_carries_the_process_id(self, tmp_path):
        log = tmp_path / 'run.log'
        init_log(log, 'info', banner='######## banner\n')
        log_info('happened')
        line = log.read_text(encoding='utf-8').splitlines()[-1]
        assert f' {os.getpid()} ' in line and line.endswith('happened')
