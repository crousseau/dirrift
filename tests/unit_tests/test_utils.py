# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for dirrift.utils."""
import os

import pytest

from dirrift.utils import fmt_size, fmt_mtime, resolve_workers, on_device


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


class TestOnDevice:
    def test_same_device_as_parent(self, tmp_path):
        f = tmp_path / 'file.txt'
        f.write_text('x')
        assert on_device(f, tmp_path.stat().st_dev) is True

    def test_wrong_device_returns_false(self, tmp_path):
        f = tmp_path / 'file.txt'
        f.write_text('x')
        assert on_device(f, -1) is False

    def test_missing_path_returns_false(self, tmp_path):
        assert on_device(tmp_path / 'nonexistent', 0) is False
