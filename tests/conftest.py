"""Shared lightweight test utilities."""
import logging

import pytest

from pathlib import Path


def write_file(path: Path, content: bytes | str, *, encoding: str = 'utf-8') -> Path:
    """Write *content* to *path*, creating parents.  Returns path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        path.write_text(content, encoding=encoding)
    else:
        path.write_bytes(content)
    return path


@pytest.fixture(autouse=True)
def isolated_log(monkeypatch):
    """No test writes to the user's $DIRRIFT_LOG, and no test leaves a log handler behind.

    ``init_log`` configures the process-wide 'dirrift' logger, which outlives a test.
    Yields that logger.
    """
    monkeypatch.delenv('DIRRIFT_LOG', raising=False)
    logger = logging.getLogger('dirrift')
    saved = (list(logger.handlers), logger.level, logger.propagate)
    yield logger
    for handler in logger.handlers:
        if handler not in saved[0]:
            handler.close()
    logger.handlers[:] = saved[0]
    logger.setLevel(saved[1])
    logger.propagate = saved[2]
