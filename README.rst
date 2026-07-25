========
dirrift
========

Parallel binary folder diff TUI — compare two directory trees side-by-side
with parallel checksumming.  Inspired by **meld** and **ncdu**.

.. contents:: Table of Contents
   :local:
   :depth: 2


Why
===

You have two copies of a large folder (backups, NAS mirrors, laptop vs desktop)
and need to understand what differs, what's missing, and resolve conflicts —
without waiting hours for a sequential diff or trusting timestamps alone.

dirrift hashes files in parallel, uses an optional cache to skip unchanged files,
and gives you a keyboard-driven TUI to review and act on differences.


Quick start
===========

::

    # compare two directories
    python dirrift.py ~/photos/laptop ~/photos/nas

    # read-only mode (no delete/copy/resolve allowed)
    python dirrift.py -n ~/docs/v1 ~/docs/v2

    # use faster xxh64 hashing with 8 threads
    python dirrift.py -H xxh64 -j 8 ~/data/a ~/data/b

    # non-interactive: dump diff to stdout as TSV
    python dirrift.py --report ~/src/main ~/src/fork > diff.tsv


Install
=======

**Requirements**: Python 3.10+, ``textual``, ``polars``

::

    pip install textual polars

**Optional dependencies**:

.. list-table::
   :header-rows: 1
   :widths: 15 40 30

   * - Package
     - Purpose
     - Install
   * - ``xxhash``
     - Faster hashing (recommended for large trees)
     - ``pip install xxhash``
   * - ``meld``
     - GUI diff tool
     - ``apt install meld``
   * - ``vimdiff``
     - TUI diff tool
     - Ships with ``vim``

Set ``$DIRRIFT_DIFF`` to override the auto-detected diff tool::

    export DIRRIFT_DIFF="code --diff"


Usage
=====

Interactive (TUI)
-----------------

::

    python dirrift.py [options] <left> <right>

The TUI shows a table of all files found in either tree.  Each row shows:

- **Status**: ``≡ SAME``, ``≠ DIFF``, ``← LEFT`` (only on left), ``→ RIGHT`` (only on right)
- **Path**: relative path from root
- **L Size / R Size**: file sizes on each side
- **L mtime / R mtime**: modification times

The summary bar at the bottom shows counts, a similarity bar, and subset
detection (``L ⊆ R``, ``R ⊆ L``, or ``≡ IDENTICAL TREES``).


Non-interactive (script mode)
-----------------------------

::

    python dirrift.py --report <left> <right>
    python dirrift.py --report --report-fmt csv <left> <right> > diff.csv

When ``--report`` is passed or stdout is not a TTY, dirrift prints a
parseable diff and exits.  Formats: ``tsv`` (default), ``csv``.


Cache workflow
--------------

For very large trees (100k+ files), pre-compute hashes once and reuse them::

    # build cache (standalone, no comparison)
    python dirrift.py --make-cache nas.csv /mnt/nas/photos

    # use cache for comparison (skips files with matching path+size+mtime)
    python dirrift.py --cache nas.csv /mnt/nas/photos ~/photos

    # append newly hashed files to existing cache
    python dirrift.py --cache nas.csv --update-cache /mnt/nas/photos ~/photos

    # cache was built from a different mount point
    python dirrift.py --cache old.csv --cache-root /mnt/nas /media/backup ~/local

The cache is a semicolon-separated CSV with columns:
``file``, ``hash``, ``size_bytes``, ``mtime``.

.. WARNING::
    ⚠ The cache must have been built with the same hash algorithm you pass via
    ``--hash``.  dirrift does **not** verify this — mismatched algorithms will
    silently produce wrong results.


Options
=======

.. list-table::
   :header-rows: 1
   :widths: 30 50

   * - Flag
     - Description
   * - ``-H``, ``--hash ALGO``
     - Hash algorithm: ``xxh64`` ``xxh128`` ``md5`` ``sha1`` ``sha256`` (default: ``xxh64``)
   * - ``-j``, ``--jobs N``
     - Worker threads. ``0`` = auto, negative = cpu_count − N (e.g. ``-2``)
   * - ``--chunk-size N``
     - Hash read chunk in bytes (default: 1 MiB)
   * - ``--cache PATH``
     - CSV with pre-computed hashes
   * - ``--cache-sep CHAR``
     - Separator for cache CSV (default: ``;``)
   * - ``--cache-root DIR``
     - Prepend to file paths in cache CSV
   * - ``--update-cache``
     - Append newly computed hashes to cache file
   * - ``--make-cache OUTFILE``
     - Hash directory/ies → write cache CSV, then exit
   * - ``-n``, ``--dry-run``
     - Read-only mode — all mutations disabled
   * - ``-x``, ``--same-fs``
     - Do not cross filesystem boundaries
   * - ``-i``, ``--show-identical``
     - Show identical files on startup (hidden by default)
   * - ``--report``
     - Non-interactive: print diff to stdout and exit
   * - ``--report-fmt FMT``
     - Output format: ``tsv`` (default), ``csv``


Keybindings
===========

Navigation
----------

.. list-table::
   :widths: 20 50

   * - ``↑`` / ``k``
     - Move up
   * - ``↓`` / ``j``
     - Move down
   * - ``g``
     - Jump to top
   * - ``G``
     - Jump to bottom

Selection
---------

.. list-table::
   :widths: 20 50

   * - ``space``
     - Toggle mark on current row
   * - ``Shift+↓`` / ``J``
     - Mark + move down (ranger style)
   * - ``Shift+↑`` / ``K``
     - Mark + move up (ranger style)
   * - ``u``
     - Unmark all

Search & filter
---------------

.. list-table::
   :widths: 20 50

   * - ``/``
     - Search — jump to match (vim/less)
   * - ``n`` / ``N``
     - Next / previous match
   * - ``f``
     - Filter — hide non-matching rows (htop)

Actions
-------

Actions apply to marked rows, or to the current row if nothing is marked.
In tree mode, acting on a directory applies to all its children.

.. list-table::
   :widths: 20 50

   * - ``d``
     - Delete from LEFT side
   * - ``D``
     - Delete from RIGHT side
   * - ``c``
     - Copy to the side where file is missing
   * - ``<``
     - Resolve: keep RIGHT, overwrite left
   * - ``>``
     - Resolve: keep LEFT, overwrite right
   * - ``b``
     - Keep both — rename with ``.LEFT`` / ``.RIGHT`` suffixes and cross-copy
   * - ``o``
     - Open in diff tool (text files only)

Display
-------

.. list-table::
   :widths: 20 50

   * - ``i``
     - Toggle show/hide identical files
   * - ``t``
     - Toggle tree / list view
   * - ``s``
     - Cycle sort column
   * - ``S``
     - Reverse sort direction

Tree mode
---------

.. list-table::
   :widths: 20 50

   * - ``←`` / ``left``
     - Collapse directory or navigate to parent
   * - ``→`` / ``right``
     - Expand directory
   * - ``E``
     - Expand all
   * - ``C``
     - Collapse all

Other
-----

.. list-table::
   :widths: 20 50

   * - ``r``
     - Re-scan both directories
   * - ``?``
     - Help overlay
   * - ``q``
     - Quit


Concepts
========

Why hashing, not timestamps
----------------------------

Timestamps lie.  ``rsync`` preserves mtime, ``cp -a`` preserves mtime,
restoring from backup preserves mtime — but the content may have diverged.
A file that was independently edited on two machines can have the same mtime
and size but different content.

dirrift hashes every file with matching size on both sides and only marks
them identical when the digests match.  This is slower than mtime comparison
but always correct.

For large trees, the cache workflow amortises the cost: hash once, compare
many times.


Resolution strategies
---------------------

When two files differ, you have four choices:

1. **Keep LEFT** (``>``) — overwrite right with left's version
2. **Keep RIGHT** (``<``) — overwrite left with right's version
3. **Delete one side** (``d`` / ``D``) — remove from left or right
4. **Keep both** (``b``) — rename with ``.LEFT`` / ``.RIGHT`` suffixes and
   cross-copy so both sides have both versions, then sort it out later

Option 4 is useful when you have a large folder with 3 files totalling a few MB
that differ and you just want to sync now and decide later.


Overlap detection
-----------------

If one directory is inside the other (e.g. comparing ``/data`` with
``/data/backup``), dirrift automatically excludes the nested directory
from the parent's scan to avoid comparing a tree against itself.


Subset detection
----------------

After scanning, the summary bar reports set relationships:

- **≡ IDENTICAL TREES** — every file matches
- **L ⊆ R** — left is a perfect subset of right (right has extra files)
- **R ⊆ L** — right is a perfect subset of left (left has extra files)

This only triggers when there are zero ``DIFFERENT`` files — any content
mismatch breaks the subset relation.


Diff tool integration
---------------------

Press ``o`` on a ``DIFFERENT`` file to open it in an external diff tool.
dirrift auto-detects available tools and classifies them:

- **GUI** (meld, VS Code, kdiff3): launched detached, polled for early crash
- **TUI** (vimdiff, nvim -d): terminal is suspended, resumes after quit
- **CLI** (diff, or fallback): output captured and shown in a scrollable
  syntax-highlighted overlay using Python's ``difflib``

Override with ``$DIRRIFT_DIFF``::

    export DIRRIFT_DIFF="meld"
    export DIRRIFT_DIFF="code --diff"
    export DIRRIFT_DIFF="nvim -d"

Only text files can be diffed — binary files are detected via MIME type
lookup (``mimetypes`` stdlib) with null-byte sniffing as fallback.


Debug log
---------

dirrift writes diagnostic output to ``/tmp/dirrift.log``.  This survives
Textual's stream hijacking and is useful for troubleshooting cache misses,
scan counts, and batch operation failures.


Architecture
============

::

    dirrift.py
    ├── Styling         Sty enum, styled()/sty(), dark/light themes
    ├── Domain model    FileEntry, DirNode, ScannedFile, Side, FileStatus
    ├── HashCache       CSV-backed hash cache with write-back
    ├── FileOps         @_mutates-decorated disk mutations (delete/copy/keep_both)
    ├── Scanner         scan_directory(), _detect_overlap()
    ├── Comparator      compare_directories() with parallel hashing
    ├── Batch framework BatchTask + _run_batch() with ThreadPoolExecutor
    ├── TUI screens     HelpScreen, ConfirmScreen, DiffToolScreen, DiffOutputScreen, …
    ├── DirRift (App)   Main Textual app — navigation, marking, actions
    └── CLI             parse_args(), main(), report()

All disk mutations go through ``FileOps``.  The ``@_mutates`` decorator
gates every write method on ``dry_run`` — in read-only mode, any attempt
to modify the filesystem raises ``RuntimeError``.

Batch operations (delete, copy, resolve, keep-both) are parallelised via
``_run_batch()`` using ``ThreadPoolExecutor``.  I/O runs in worker threads;
state mutations (``on_success`` callbacks) execute on the main thread after
all I/O completes.

Acknowledgements
================

Developed at
`Laboratory of structural plasticity <https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity>`_,
`Paris Brain Institute <https://parisbraininstitute.org>`_.

License
=======

This project is licensed under the GNU General Public License v3.0 or later.
See `LICENSE <LICENSE>`_ for the full text.
