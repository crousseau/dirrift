# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the exception hierarchy.

``cli.main`` and ``app._load_cache_step`` both catch ``DirriftError`` and turn it
into a message.  Anything that escapes that base class surfaces as a traceback
over a half-drawn TUI, so the hierarchy is load-bearing rather than decorative.
"""
from __future__ import annotations

import pytest

from dirrift.exceptions import DirriftError
from dirrift.hashing import CacheAlgoError, CacheFormatError

CACHE_ERRORS = (CacheAlgoError, CacheFormatError)


class TestBase:
    def test_is_an_exception(self):
        assert issubclass(DirriftError, Exception)

    def test_is_not_a_bare_exception(self):
        """`except Exception` must not be the only way to catch these."""
        assert DirriftError is not Exception

    def test_carries_a_message(self):
        assert str(DirriftError('something went wrong')) == 'something went wrong'

    def test_is_raisable_and_catchable(self):
        with pytest.raises(DirriftError):
            raise DirriftError('x')


class TestCacheErrors:
    @pytest.mark.parametrize('exc_type', CACHE_ERRORS)
    def test_subclasses_the_base(self, exc_type):
        assert issubclass(exc_type, DirriftError)

    @pytest.mark.parametrize('exc_type', CACHE_ERRORS)
    def test_caught_by_the_base_handler(self, exc_type):
        """This is exactly what cli.main does."""
        with pytest.raises(DirriftError):
            raise exc_type('detail')

    @pytest.mark.parametrize('exc_type', CACHE_ERRORS)
    def test_message_is_preserved(self, exc_type):
        assert str(exc_type('cache is stale')) == 'cache is stale'

    def test_the_two_cache_errors_are_distinct(self):
        """A malformed file and a wrong algorithm call for different advice."""
        assert CacheAlgoError is not CacheFormatError
        assert not issubclass(CacheAlgoError, CacheFormatError)
        assert not issubclass(CacheFormatError, CacheAlgoError)

    @pytest.mark.parametrize('exc_type', CACHE_ERRORS)
    def test_can_be_caught_specifically(self, exc_type):
        other = next(e for e in CACHE_ERRORS if e is not exc_type)
        with pytest.raises(exc_type):
            try:
                raise exc_type('x')
            except other:
                pytest.fail('caught by the wrong handler')

    @pytest.mark.parametrize('exc_type', CACHE_ERRORS)
    def test_chaining_preserves_the_cause(self, exc_type):
        """`raise … from exc` — the original OSError must stay reachable in the log."""
        try:
            try:
                raise OSError('disk error')
            except OSError as exc:
                raise exc_type('cache unreadable') from exc
        except DirriftError as final:
            assert isinstance(final.__cause__, OSError)


class TestNotAnOsError:
    @pytest.mark.parametrize('exc_type', (DirriftError, *CACHE_ERRORS))
    def test_does_not_masquerade_as_an_oserror(self, exc_type):
        """Several call sites catch OSError separately, for genuine I/O failures."""
        assert not issubclass(exc_type, OSError)
