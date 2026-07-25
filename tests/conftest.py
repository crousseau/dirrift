"""Shared lightweight test utilities."""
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
