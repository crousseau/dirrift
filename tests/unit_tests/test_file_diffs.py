# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.file_diffs."""
import os
from unittest.mock import patch

import pytest

from dirrift.file_diffs import (is_text_file, builtin_diff,
                                 find_diff_tool, available_diff_tools,
                                 DIFF_TOOL_ENV, DIFF_TOOL_CANDIDATES)


class TestIsTextFile:
    @pytest.mark.parametrize('name, content', [
        ('script.py',   b'print("hello")'),
        ('data.json',   b'{"key": "value"}'),
        ('README.md',   b'# Title\n'),
        ('config.toml', b'[section]\nkey = "val"\n'),
        ('notes.txt',   b'plain text'),
        ('no_ext',      b'plain text no extension'),
    ])
    def test_text_files(self, tmp_path, name, content):
        f = tmp_path / name
        f.write_bytes(content)
        assert is_text_file(f) is True

    @pytest.mark.parametrize('name, content', [
        ('data.bin',  bytes(range(256))),
        ('null_only', b'\x00\x00\x00'),
        ('mixed',     b'text\x00binary'),
    ])
    def test_binary_files(self, tmp_path, name, content):
        f = tmp_path / name
        f.write_bytes(content)
        assert is_text_file(f) is False

    def test_missing_unknown_extension_returns_false(self, tmp_path):
        assert is_text_file(tmp_path / 'nonexistent') is False


class TestBuiltinDiff:
    def test_identical_files_empty_output(self, tmp_path):
        left  = tmp_path / 'left.txt'
        right = tmp_path / 'right.txt'
        left.write_text('same\n')
        right.write_text('same\n')
        assert builtin_diff(left, right) == ''

    @pytest.mark.parametrize('left_text, right_text, expect_minus, expect_plus', [
        ('line one\n', 'line two\n',   '-line one', '+line two'),
        ('a\nb\n',     'a\nB\n',       '-b',        '+B'),
        ('old\n',      'new\nline\n',  '-old',      '+new'),
    ])
    def test_diff_content(self, tmp_path, left_text, right_text, expect_minus, expect_plus):
        left  = tmp_path / 'left.txt'
        right = tmp_path / 'right.txt'
        left.write_text(left_text)
        right.write_text(right_text)
        result = builtin_diff(left, right)
        assert expect_minus in result
        assert expect_plus  in result

    def test_output_is_unified_format(self, tmp_path):
        left  = tmp_path / 'left.txt'
        right = tmp_path / 'right.txt'
        left.write_text('a\n')
        right.write_text('b\n')
        assert builtin_diff(left, right).startswith('---')

    def test_paths_appear_in_header(self, tmp_path):
        left  = tmp_path / 'left.txt'
        right = tmp_path / 'right.txt'
        left.write_text('a\n')
        right.write_text('b\n')
        result = builtin_diff(left, right)
        assert str(left)  in result
        assert str(right) in result

    @pytest.mark.parametrize('which_missing', ['left', 'right'])
    def test_missing_file_returns_error_sentinel(self, tmp_path, which_missing):
        left  = tmp_path / 'left.txt'
        right = tmp_path / 'right.txt'
        left.write_text('content\n')
        target = left if which_missing == 'left' else right
        # only write the one that exists
        if which_missing == 'right':
            pass  # right not written → missing
        else:
            left.unlink()
            right.write_text('content\n')
        result = builtin_diff(left, right)
        assert result.startswith('read error:')


class TestFindDiffTool:
    def test_env_var_takes_precedence(self):
        with patch.dict(os.environ, {DIFF_TOOL_ENV: 'my_custom_diff'}):
            assert find_diff_tool() == 'my_custom_diff'

    def test_returns_none_or_string(self):
        result = find_diff_tool()
        assert result is None or isinstance(result, str)

    @pytest.mark.parametrize('bad_val', ['', '   '])
    def test_falsy_env_var_falls_through(self, bad_val):
        with patch.dict(os.environ, {DIFF_TOOL_ENV: bad_val}):
            result = find_diff_tool()
            assert result != bad_val


class TestAvailableDiffTools:
    def test_returns_list(self):
        assert isinstance(available_diff_tools(), list)

    def test_all_returned_tools_are_candidates(self):
        for tool in available_diff_tools():
            assert tool in DIFF_TOOL_CANDIDATES

    def test_all_returned_tools_are_on_path(self):
        import shutil
        for tool in available_diff_tools():
            assert shutil.which(tool.split()[0]) is not None
