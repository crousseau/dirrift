========
dirrift
========

Parallel binary folder diff TUI — compare two directory trees side-by-side
with parallel checksumming.  Inspired by **meld** and **ncdu**.

.. image:: https://raw.githubusercontent.com/crousseau/dirrift/main/docs/demo.gif
   :alt: dirrift on two music libraries: the colours, a copy, a text diff, keep both, tree view, a guarded delete

.. contents:: Table of Contents
   :local:
   :depth: 2

.. |defhash| replace:: ``md5``

Why
===

You have two copies of a large folder (backups, NAS mirrors, laptop vs desktop)
and need to understand what differs, what's missing, and resolve conflicts —
without waiting hours for a sequential diff or trusting timestamps alone.

dirrift gives you a keyboard-driven TUI to review and act on the differences, and:

- **Correct** — files are compared by content, never by timestamps.  Only files
  of the same size are hashed, and two files are identical only when their
  hashes match.
- **Fast on big trees** — files are hashed in parallel (``-j``), with ``xxh64``
  as a faster option, and files whose sizes differ are never read.
  ``--make-cache`` hashes a tree once; later runs only read what is new or
  changed, even after the tree moved to another mount point (``--cache-root``).
- **Robust on big trees** — files are read in 1 MiB chunks, so a huge file
  needs no more memory than a small one.  Scanning and hashing run in
  background threads with a progress display, and an unreadable file or
  directory becomes an error row instead of stopping the run.
- **Safe to act on** — ``-n`` is read-only.  Nothing is replaced or deleted if
  it changed since the scan, the delete dialog says which files have no other
  copy, and every change on disk is written to the log.
- **Answers "is my backup complete?"** — the summary says when one tree is a
  subset of the other (``L ⊆ R``).  A tree nested inside the other (``/data``
  and ``/data/backup``) is left out of the parent's scan, and the same folder
  reached twice (symlink, bind mount, a share mounted twice) is refused.
- **Scriptable** — ``--report`` writes TSV, CSV or JSON, and the exit code says
  identical (0), different (1) or failed (2): ready for cron and CI.


Quick start
===========

::

    # compare two directories
    dirrift ~/photos/laptop ~/photos/nas

    # read-only mode (no delete/copy/resolve allowed)
    dirrift -n ~/docs/v1 ~/docs/v2

    # faster xxh64 hashing with 8 threads  (needs: pip install "dirrift[fast]")
    dirrift -H xxh64 -j 8 ~/data/a ~/data/b

    # non-interactive: dump diff to stdout as TSV
    dirrift --report ~/src/main ~/src/fork > diff.tsv

From a source checkout, without installing, use ``python -m dirrift`` in place
of ``dirrift``.


Try it on fake data
===================

From a source checkout, ``tests/demo/manual_test.py`` builds two fake music
libraries in ``/tmp/dirrift_manual_test`` (rebuilt on every run, unless
``--keep``) and opens dirrift on them::

    python tests/demo/manual_test.py --small --dry-run   # 5 files; nothing can change
    python tests/demo/manual_test.py --small             # the same 5 files, actions allowed
    python tests/demo/manual_test.py                     # a whole fake library, about 40 MB
    python tests/demo/manual_test.py --keep              # reopen the last trees as they are

``--small`` holds one file of each kind: ``same.txt`` and ``sub/nested.txt``
(identical, hidden until you press ``i``), ``diff.txt`` (different),
``left_only.txt`` and ``right_only.txt``.  Things to try, checking the result
with ``ls`` in another terminal:

- ``d`` on ``same.txt``: the dialog says the file has an identical copy on
  the right; afterwards only that copy is left;
- ``d`` on ``left_only.txt``: the dialog warns that this is the only copy;
- ``c`` on ``left_only.txt``: it is copied to the right;
- ``>`` on ``diff.txt``: the left version overwrites the right one, after a
  warning that the right one cannot be recovered;
- ``b`` on ``diff.txt``: both versions end up on both sides, as
  ``diff.LEFT.txt`` and ``diff.RIGHT.txt``.

``python tools/record_demo.py`` re-records the animation above.


Install
=======

**Requirements**: Python 3.10+, ``textual``, ``rich``, ``pyarrow``

::

    pip install dirrift

    # with faster xxhash algorithms
    pip install "dirrift[fast]"

    # development install
    git clone https://github.com/crousseau/dirrift
    cd dirrift
    pip install -e ".[dev]"
    pytest

Conda users::

    conda env create -f environment.yml
    conda activate dirrift_env

**Optional dependencies**:

.. list-table::
   :header-rows: 1
   :widths: 15 40 30

   * - Package
     - Purpose
     - Install
   * - ``xxhash``
     - Faster hashing (recommended for large local trees. Default: |defhash|)
     - ``pip install "dirrift[fast]"``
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

    dirrift [options] <left> <right>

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

    dirrift --report <left> <right>
    dirrift --report --report-fmt csv <left> <right> > diff.csv

When ``--report`` is passed or stdout is not a TTY, dirrift prints a
parseable diff and exits.  Formats: ``tsv`` (default), ``csv``, ``json``.
A file name that is not valid UTF-8 (latin-1 names from old Samba or Windows
shares) is written as its original bytes in TSV/CSV, and as ``\udcXX`` escapes
in JSON.

Exit codes:

.. list-table::
   :header-rows: 1
   :widths: 10 60

   * - Code
     - Meaning
   * - ``0``
     - Trees are identical (or ``--make-cache`` completed, or the TUI exited normally)
   * - ``1``
     - Differences found
   * - ``2``
     - Error — bad arguments, missing or unmounted directory, unavailable hash
       algorithm, unusable cache, cache not written.  A failure never exits with
       ``1``, so ``1`` always means the comparison ran and found differences.

::

    dirrift --report ~/a ~/b > diff.tsv || echo "trees differ (or failed)"


Cache workflow
--------------

For very large trees (100k+ files), pre-compute hashes once and reuse them::

    # build cache (standalone, no comparison)
    dirrift --make-cache nas.csv /mnt/nas/photos

    # use cache for comparison (skips files with matching path+size+mtime)
    dirrift --cache nas.csv /mnt/nas/photos ~/photos

    # append newly hashed files to existing cache
    dirrift --cache nas.csv --update-cache /mnt/nas/photos ~/photos

    # cache was built when the tree lived at a different mount point
    dirrift --cache nas.csv --cache-root /media/backup /media/backup ~/local

The cache is a semicolon-separated CSV.  ``--cache-sep`` changes the separator.
It needs a path, a hash, a size **and a modification-time** column; a cache
without mtimes is refused, because path and size alone would let a file edited
in place keep its old digest and be reported identical to a copy it no longer
matches.  Rebuild such a cache with ``--make-cache``.

Files whose name is not valid UTF-8 are left out of the caches dirrift writes
(the CSV is UTF-8); they are simply hashed again on every run.

.. NOTE::
    dirrift checks that the cache's digests match the algorithm it is about to
    use: first by digest width, then by re-hashing a few files the cache already
    knows.  If the cache was built with a different algorithm, dirrift says so and
    stops — or, if you did not pass ``-H`` explicitly, adopts the cache's
    algorithm and tells you::

        $ dirrift --cache lab_inventory.csv /mnt/nas/photos ~/photos
        note: cache is sha256 — using -H sha256 (5/5 sampled digests verified)

    Caches written by ``--make-cache`` record their algorithm in a header line, so
    no probing is needed.  For an unlabelled cache whose files are not reachable
    locally, dirrift cannot verify anything; pass ``--cache-algo ALGO`` to assert
    what it was built with.

.. NOTE::
    The cache trusts ``size`` + ``mtime`` to decide whether a file changed —
    the same assumption the *Why hashing, not timestamps* section rejects.
    A file replaced by same-size content with a preserved mtime (``cp -a``,
    ``rsync --size-only``, restore-from-backup) will produce a stale cache hit.
    Rebuild the cache if you suspect this.


Options
=======

.. list-table::
   :header-rows: 1
   :widths: 30 50

   * - Flag
     - Description
   * - ``-H``, ``--hash ALGO``
     - Hash algorithm: ``md5`` ``sha1`` ``sha256`` ``xxh64`` ``xxh128``
       (default: |defhash| — see `Choosing a hash algorithm`_)
   * - ``--cache-algo ALGO``
     - Assert the algorithm used to build ``--cache`` (skips verification)
   * - ``-j``, ``--jobs N``
     - Worker threads. ``0`` = auto, negative = cpu_count − N (e.g. ``-2``)
   * - ``--chunk-size N``
     - Hash read chunk in bytes (default: 1 MiB)
   * - ``--cache PATH``
     - CSV with pre-computed hashes
   * - ``--cache-out-path CSV``
     - Where to write updated hashes (default: the ``--cache`` file itself).
       Writing back to the same file **appends**; writing to a different file
       produces a complete cache in dirrift's own format, dropping any extra
       columns the source had.
   * - ``--cache-sep CHAR``
     - Separator for cache CSV (default: ``;``)
   * - ``--cache-root DIR``
     - Root the cache's paths are relative to
   * - ``--update-cache``
     - Append newly computed hashes to cache file (requires ``--cache``)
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
     - Output format: ``tsv`` (default), ``csv``, ``json``
   * - ``--log-file FILE``
     - Append a log to ``FILE`` (default: ``$DIRRIFT_LOG``, else no log — see `Log`_)
   * - ``--log-level LEVEL``
     - ``debug``, ``info`` (default: includes every change made on disk), ``warning``, ``error``
   * - ``--version``
     - Print version and exit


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
     - Keyboard reference, in two pages: ``←`` ``→`` turn the page, ``↑`` ``↓`` scroll, any other key closes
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


Choosing a hash algorithm
-------------------------

The default is |defhash|: it needs no third-party dependency and is often fast
enough.  Rough single-core throughput (note dirrift is explicitly multithreaded):

.. list-table::
   :header-rows: 1
   :widths: 15 20 45

   * - Algorithm
     - Throughput
     - Notes
   * - ``xxh64``
     - ~10 GB/s
     - Fastest; needs ``pip install "dirrift[fast]"``
   * - ``xxh128``
     - ~8 GB/s
     - Wider digest, same speed class
   * - ``md5``
     - ~500 MB/s
     - Default; stdlib
   * - ``sha256``
     - ~200 MB/s
     - Cryptographic; slowest

For large trees on fast local storage the hash becomes the bottleneck — use
``-H xxh64``.  Over a network filesystem, I/O dominates and the default is fine.

.. WARNING::
    ``md5`` and ``sha1`` are used here as **integrity checksums, not
    tamper-evidence**.  Both have practical collision attacks: a motivated
    party can craft two different files with the same digest, which dirrift
    would report as ``≡ SAME``.  This is irrelevant for detecting accidental
    divergence between two copies of a folder.  If you need to prove that
    archived data has not been deliberately altered, use ``-H sha256``.


Resolution strategies
---------------------

When two files differ, you have four choices:

1. **Keep LEFT** (``>``) — overwrite right with left's version
2. **Keep RIGHT** (``<``) — overwrite left with right's version
3. **Delete one side** (``d`` / ``D``) — remove from left or right
4. **Keep both** (``b``) — rename with ``.LEFT`` / ``.RIGHT`` suffixes and
   cross-copy so both sides have both versions, then sort it out later

Option 4 is useful when you have a large folder with 3 files totalling a few MB
that differ and you just want to sync now and decide later.  The suffixes
follow ``--tag-left`` / ``--tag-right``.  Two limits:

- If one of the cross-copies fails (disk full, permissions), the renames are
  **not** undone: both versions are still there, under their suffixed names,
  and the summary lists the failure.
- The four target names are checked microseconds before the renames, and a
  rename replaces an existing name.  A file created under exactly one of those
  names in that window would be replaced.  The cross-copies themselves never
  replace anything.


Overlap detection
-----------------

If one directory is inside the other (e.g. comparing ``/data`` with
``/data/backup``), dirrift automatically excludes the nested directory
from the parent's scan to avoid comparing a tree against itself.

If both arguments are the *same* directory — the same path twice, a symlink,
a bind mount, or the same network share mounted at two places — dirrift
refuses to start: every file would look identical, and deleting "the
duplicate" would delete the only copy.


Before a delete
---------------

Deleting one side of an ``≡ SAME`` pair is only safe if the other copy is
really there.  Immediately before each delete dirrift therefore re-checks
the copy that stays — a ``stat``, not a re-hash, so it costs nothing on
large trees:

- it must still have the size and mtime recorded at scan time;
- it must not be the very same file reached through a second path
  (hard links in different directories are fine — removing one link loses
  nothing), nor a symlink leading to the file about to be deleted;
- after the delete it must still exist.  If it does not, the two trees
  share storage: the batch stops at once and nothing else is attempted.

The confirmation dialog says what the batch really contains — how many files
have an identical copy, how many exist **only** on the side being deleted,
how many could not be verified, and how many are not currently on screen
(hidden ``≡`` rows, filtered or collapsed) but included anyway.

Copies and overwrites write to a temporary file, verify its hash, flush it to
disk (``fsync``) and only then rename it into place, so a crash or power cut
leaves either the old version or the new one, never an empty file.

A copy never replaces something it did not check.  Copying to the missing side
fails if a file appeared there while the copy ran; an overwrite (``<`` / ``>``)
fails if the version being replaced was modified while the copy ran.  With
``--symlinks never``, a copy to the missing side does not write through a
symlinked directory into wherever it points.

With ``--symlinks safe`` or ``always``, a followed link is compared through the
file it points to, and that file is what the re-check looks at.  An action on
the link itself changes the link, never its target: a delete removes the link,
an overwrite replaces the link with a regular file, keep-both renames the link.


Subset detection
----------------

After scanning, the summary bar reports set relationships:

- **≡ IDENTICAL TREES** — every file matches
- **L ⊆ R** — left is a perfect subset of right (right has extra files)
- **R ⊆ L** — right is a perfect subset of left (left has extra files)

This only triggers when there are zero ``DIFFERENT`` files — any content
mismatch breaks the subset relation.  It is also withheld while any entry is
in error (unreadable, not traversed, failed to hash): an entry that was never
compared cannot be part of an identity claim.  Errors are counted in the summary
bar (``✗``) and drawn as a red segment of the similarity bar.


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


Log
===

dirrift writes a log only when asked to, to the first of:

1. ``--log-file FILE``
2. ``$DIRRIFT_LOG``, if set

Without either, nothing is written.  The file is appended to, so the record of
earlier runs is kept.  Each run opens with a banner, written whatever the log
level, and every line carries the process id, so runs sharing a file can be
told apart::

    ######## 2026-11-30 17:30:34  dirrift 0.2.0  pid 41237  level info ########
    # dirrift --symlinks safe /mnt/nas/photos /data/photos
    2026-11-30 17:30:35,012 INFO    41237 MainThread   init: L=/mnt/nas/photos ...

The log survives Textual's stream hijacking.

``--log-level`` sets the least severe messages written:

- ``error``: an operation failed, or a check refused to go ahead;
- ``warning``: something was skipped or degraded, but the run carried on
  correctly (an unreadable file, cache rows dropped, a weaker ``fsync``);
- ``info`` (the default): scan and cache summaries, and **every change made on
  disk** — each delete, copy, overwrite, keep-both rename and removed empty
  directory, with its full path;
- ``debug``: troubleshooting detail (cache keys, fallbacks taken).

If the file cannot be written, dirrift says so on stderr and logs to a private
temporary file instead, or, failing that, runs without a log — a missing log
never prevents a comparison.

.. IMPORTANT::
    The log contains the full path of every file involved.  It is off unless
    you ask for it with ``--log-file`` or ``$DIRRIFT_LOG``.  dirrift creates it
    readable by you only (mode 600); an existing file keeps its permissions.



Known limitations
=================

These are deliberate design choices, not open bugs.

- **Directories are not entries.**  Only files are compared, so a directory
  that exists on one side only and is empty is not reported.  Directories left
  empty by a delete are removed only with ``--prune-empty-dirs``.  A path that
  is a directory on one side and a file on the other is reported ``DIFFERENT``
  but cannot be resolved with ``c`` / ``<`` / ``>``.
- **Symlinks are compared by target, not by content** (``--symlinks never``,
  the default): two links agree only if they point to the same path, and
  neither side is dereferenced.  See ``--symlinks safe`` / ``always``.
- **Non-regular files** (FIFOs, sockets, device nodes) are not compared and are
  reported with an error status.
- **A small set of paths is excluded by default** — snapshot directories and
  filesystem bookkeeping.  See ``--no-default-excludes``.
- **The cache trusts size + mtime** (see `Cache workflow`_).  A file replaced by
  same-size content with a preserved mtime — ``cp -a``, ``rsync --size-only``,
  restore-from-backup — will produce a stale cache hit.  Rebuild the cache if
  you suspect this or just if you want to be sure. Beware this may take a long
  time on large trees.
- **Tested on Linux only.**  macOS should work but is untested, in particular
  on case-insensitive APFS (two names differing only by case) and with HFS+
  Unicode-normalised names.  Windows is untested.


Architecture
============

::

    dirrift/
    ├── __main__.py      python -m dirrift
    ├── cli.py           parse_args(), main(), report()
    ├── app.py           DirRift — Textual app: navigation, marking, actions
    ├── screens.py       HelpScreen, ConfirmScreen, DiffToolScreen, DiffOutputScreen, …
    ├── scanner.py       scan_directory(), _detect_overlap(), compare_directories()
    ├── hashing.py       hash_file(), parallel pipeline, HashCache
    ├── file_ops.py      @_mutates-decorated disk mutations (delete/copy/keep_both)
    ├── file_diffs.py    diff-tool discovery/classification, is_text_file(), builtin_diff()
    ├── model.py         FileEntry, DirNode, ScannedFile, Side, FileStatus, BatchTask
    ├── summary.py       similarity bar, subset claim, delete breakdown
    ├── styling.py       Sty enum, styled()/sty(), dark/light themes
    └── utils.py         fmt_size(), fmt_mtime(), resolve_workers(), dbg()

All disk mutations go through ``FileOps``.  The ``@_mutates`` decorator
gates every write method on ``dry_run`` — in read-only mode, any attempt
to modify the filesystem raises ``RuntimeError``.

Batch operations (delete, copy, resolve, keep-both) are parallelised via
``_run_batch()`` using ``ThreadPoolExecutor``.  I/O runs in worker threads;
state mutations (``on_success`` callbacks) execute on the main thread after
all I/O completes.


Development
===========

Parts of this codebase were written with AI assistance (Anthropic's Claude),
which was also used for code review and bug hunting.  Every change is
reviewed and tested by the author before it is merged, and the author
maintains the code.

From a source checkout::

    pip install -e ".[dev]"
    pytest -q                                   # the whole suite, about 20 s
    ruff check dirrift/                         # as CI does
    git config core.hooksPath .githooks         # once per clone: checks commit messages

Commit subjects read ``PREFIX: area; what changes``, for example
``BUGFIX: cache; a 32-digit cache is no longer confirmed as md5``.  The
prefixes, and what each one means, are listed at the top of
``.githooks/commit-msg``, which refuses a subject without one.


Acknowledgements
================

Developed at
`Laboratory of structural plasticity <https://parisbraininstitute.org/paris-brain-institute-research-teams/plastic-laboratory-brain-plasticity>`_,
`Paris Brain Institute <https://parisbraininstitute.org>`_.

License
=======

This project is licensed under the GNU General Public License v3.0 or later.
See `LICENSE <LICENSE>`_ for the full text.
