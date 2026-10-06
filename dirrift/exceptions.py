from __future__ import annotations


class DirriftError(Exception):
    pass


class AliasError(DirriftError, OSError):
    """Both sides are one object on disk: deleting "the copy" deletes the original.

    Raised before the unlink when it can be detected, after it when it cannot.
    Either way the batch that hits it must stop: the cause is the trees, not
    the file, and every remaining delete would fail the same way.
    """
