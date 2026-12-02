======================
PyDuplicateFileManager
======================

Copyright (c) 2010-2026 Jérémie Decock

* Source code: https://github.com/jeremiedecock/pydfm
* Issue tracker: https://github.com/jeremiedecock/pydfm/issues

.. begin-intro

.. warning::

    pydfm 4.0 is under development (see ``PLAN.md`` for the roadmap). Its duplicate claims
    are exact as of the scan, but the analyzed trees may change afterwards: never delete
    anything on the sole basis of a report without checking it.


Description
===========

PyDuplicateFileManager (pydfm) finds duplicated files, duplicated directory subtrees
(directories whose recursive content is identical) and similar directories in one or several
directory trees. Unlike usual duplicate file finders, it reports the top-most duplicated
subtrees instead of thousands of individual files.

PyDuplicateFileManager is written in Python and released under the MIT license.


Dependencies
============

Linux and Python 3.13 or later; pydfm itself uses the standard library only, but for its TUI
(``pydfm tui``), which needs Textual_ (the ``tui`` extra). Textual, the build backend and the
development tools are required at the versions packaged in Debian 13 (``~=``), so that Debian
13 provides everything without PyPI. Windows and macOS are not supported.


Installation
============

With pipx
---------

pipx_ installs a command-line application in a virtual environment of its own (add
``--python python3.13`` if the default ``python3`` is older)::

    pipx install "pydfm[tui] @ git+https://github.com/jeremiedecock/pydfm.git"

``[tui]`` adds Textual, which only ``pydfm tui`` needs (without it, ``pipx install
git+https://github.com/jeremiedecock/pydfm.git``).
``pipx reinstall pydfm`` updates it to the latest commit (the version number only changes with
releases) and ``pipx uninstall pydfm`` removes it. pydfm 4.0 is not on PyPI yet: ``pipx install
pydfm`` would install a development version of 2016.

Without pipx, the same with ``pip`` in a virtual environment of your own, whose command is
linked into ``~/.local/bin`` (to update pydfm, run the second command again with
``--force-reinstall``)::

    python3 -m venv ~/.local/lib/pydfm
    ~/.local/lib/pydfm/bin/pip install "pydfm[tui] @ git+https://github.com/jeremiedecock/pydfm.git"
    mkdir -p ~/.local/bin && ln -sf ~/.local/lib/pydfm/bin/pydfm ~/.local/bin/

From the source tree, for development
-------------------------------------

An editable installation runs the source tree itself, so that a change of the code takes
effect at once; the ``dev`` dependency group adds the development tools and Textual
(``--group`` needs ``pip`` 25.1 or later: ``.venv/bin/pip install --upgrade pip``
otherwise)::

    git clone https://github.com/jeremiedecock/pydfm.git
    cd pydfm
    python3 -m venv .venv
    .venv/bin/pip install -e . --group dev

Then, in the virtual environment (``source .venv/bin/activate``), ``just`` runs the checks
(see Development_).

Alternative installations
-------------------------

With Debian 13 packages only, without root
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Nothing is downloaded from PyPI: Debian's ``pip`` installs pydfm from the source tree in a
virtual environment that uses the Debian packages, then its command is linked into
``~/.local/bin`` and its man page copied into ``~/.local/share/man``::

    python3 -m venv --system-site-packages ~/.local/lib/pydfm
    ~/.local/lib/pydfm/bin/pip install --no-index --no-build-isolation .
    mkdir -p ~/.local/bin && ln -sf ~/.local/lib/pydfm/bin/pydfm ~/.local/bin/
    install -D -m 644 man/pydfm.1 ~/.local/share/man/man1/pydfm.1

This needs the packages ``python3-venv`` and ``python3-setuptools``, and ``python3-textual``
for the TUI (to be installed once by the administrator if they are missing). ``--no-index``
keeps ``pip`` away from PyPI: a dependency that Debian does not provide makes the installation
fail instead of being downloaded. ``--no-build-isolation`` builds pydfm with Debian's
``setuptools``, which ``pip`` would otherwise fetch from PyPI. ``--system-site-packages`` lets
pydfm use the Python packages installed with ``apt``. (``pip install --user`` would need
``--break-system-packages``: Debian's Python is externally managed, PEP 668.) Debian's default
``~/.profile`` puts ``~/.local/bin`` in the ``PATH`` at login when that directory exists.

To update pydfm, run the ``pip install`` line again from the updated source tree; with ``-e``
before the ``.`` (an editable installation), the changes of the source tree take effect at
once. To uninstall it, remove ``~/.local/lib/pydfm``, ``~/.local/bin/pydfm`` and
``~/.local/share/man/man1/pydfm.1`` (the catalog, in ``~/.local/share/pydfm``, stays). After an
upgrade to a Debian release with another Python version, remove ``~/.local/lib/pydfm`` and run
the first two commands again.

As a Debian package
~~~~~~~~~~~~~~~~~~~

Build the Debian package from the source tree, then install it as root (with
``python3-textual``, which it recommends)::

    dpkg-buildpackage -us -uc -b
    sudo apt install ../pydfm_4.0~dev0_all.deb

The build needs the packages ``debhelper``, ``dh-python``, ``pybuild-plugin-pyproject``,
``python3-all`` and ``python3-setuptools``, and, for the tests that it runs, ``python3-pytest``,
``python3-hypothesis`` and ``python3-textual``. ``just deb`` builds it in a temporary copy of
the tree instead.

.. _pipx: https://pipx.pypa.io/
.. _Textual: https://textual.textualize.io/


Usage
=====

::

    pydfm scan [--exclude PATTERN]... [--cross-mounts] [--mode MODE] [--rehash] ROOT...
    pydfm report [--json] [--min-size SIZE] [PATH...]
    pydfm similar [--json] [--min-similarity PERCENT] [--min-size SIZE] [--limit N] [PATH...]
    pydfm diff [--json] DIR_A DIR_B
    pydfm where [--json] PATH...
    pydfm tui [--min-size SIZE] [PATH...]
    pydfm forget ROOT...

All but ``forget`` also take the rules of `Ignored entries and atomic units`_:
``--ignore PATTERN`` (repeatable), ``--no-ignore`` and ``--atomic PATTERN`` (repeatable).

``pydfm scan`` walks the given directory trees, which are only read, into a *catalog* that
remembers them (``~/.local/share/pydfm/catalog.sqlite``, or ``--catalog PATH``): the next scans
only read the files that are new or changed, a scan interrupted (Ctrl-C, crash) resumes when
run again, and the trees of disks that are not plugged in any more stay known (volumes are
identified by their file-system UUID, wherever they are mounted). Scanning a directory inside a
root already scanned replaces that part of its snapshot.

A scan reads only the files that may have a copy: a file whose size no other file has (in the
scan or anywhere in the catalog) is unique without being read; large files are first compared
by their head and tail; only the files whose head and tail match another one are hashed in
full (on a collection of photos, about a fifth of the bytes). ``--mode inventory`` reads
every file (for a disk to compare later, once unplugged: the default on removable disks and
for the roots inside the ``inventory`` directories of the configuration), ``--mode preview``
none (candidates only, by size and name). The files are read by several processes on
solid-state disks, one at a time in the order of their data on hard disks
(``--device-type`` when the kind of disk is not detected).

``pydfm report`` prints, from the catalog only, the duplicates among the given paths (scanned
directories, or directories inside them), or among everything the catalog knows:

- the rules in effect, then the groups of duplicated directories (same contents, recursively),
  then of duplicated files outside them, then of the duplicates inside duplicated directories,
  each group with its size, its number of copies, whether the names differ, and sorted by
  recoverable bytes (``--min-size`` leaves the small groups out);
- after the duplicated directories, the directories whose contents all exist elsewhere without
  being exact copies (a subset of another directory, files scattered in several places), then
  those whose contents almost all exist elsewhere (at least 95 % of their bytes) with the list
  of what is found nowhere else, each with the directories holding its copies. Each one is
  judged alone: deleting several of them can lose data, as their copies may be in each other;
- the hard links and hard-linked copies of directories (the same data: nothing to recover);
- the number of empty files and directories (never reported as duplicates), and what the
  ignore rules ignore;
- the errors (unreadable, vanished, or changed during the scan: the analysis is then partial),
  the mount points not entered (``scan --cross-mounts`` enters them) and the entries excluded
  (``scan --exclude``).

``pydfm similar`` lists the pairs of similar directories, by decreasing bytes in common: the
contents of their files are compared, names and organization ignored (two folders holding the
same pictures sorted differently are alike), weighted by size, and the pairs inside a similar
pair, of exact copies, or of a directory and its own subdirectory are left out
(``--min-similarity``, 50 % by default; ``--limit``, 50 pairs by default). ``pydfm diff DIR_A
DIR_B`` lists what differs between two directories: what was renamed or moved (the same
contents at another path), modified (the same path, other contents), and what is only in one
of them (contents found nowhere in the other).

``pydfm where PATH...`` lists every copy of the contents of each file or directory ("is this
also on my backup disk?"); ``pydfm forget ROOT...`` removes roots from the catalog.

``pydfm tui [PATH...]`` browses all of this in the terminal, read-only: an overview of the
roots and of the findings; a tree of the directories in the manner of ``ncdu``, with, for each
entry, its bytes found nowhere else, the bytes that deleting it would free and the share of its
bytes that have a copy; the duplicate groups by section of the report, filtered by size, names
and directory; the redundant directories with their witnesses; the similar directories and
what differs between two of them; and "where else is this?" for any entry. It loads the whole
analysis first, showing its progress. ``?`` shows the keys of each view, ``q`` quits; ``man
pydfm`` lists every key.

Each root of a report shows when it was scanned, and whether its disk is still mounted there:
the claims are exact as of the scans. ``--json``
prints the same data as JSON. The exit status is 0 when the run is complete and found nothing,
1 when duplicates (or similar directories, differences, copies) were found, 2 on usage or
internal errors, 3 when the scan or the analysis is partial. Defaults can be set in ``~/.config/pydfm/config.toml``::

    catalog = "~/pydfm/catalog.sqlite"

    [scan]
    exclude = [".cache", "*.tmp", "~/.local/share/Trash"]
    inventory = ["/media/backup"]

    [report]
    min_size = "1 MiB"

    [rules]
    ignore = ["__pycache__/", "*.py[co]", ".mypy_cache/", ".pytest_cache/", ".ruff_cache/"]
    ignore_cache_tags = true

See ``man pydfm``.

Ignored entries and atomic units
--------------------------------

Some entries do not matter: generated files and caches. The *ignore rules* (``--ignore
PATTERN``, ``ignore`` in the ``[rules]`` of the configuration) name them, and the entries
matching them, everything below them and the directories holding nothing else are analyzed as
if they had been deleted beforehand: they are never compared, never a copy of anything, never
make their directories incomplete nor the analysis partial, and a scan does not read their
files (but in inventory mode). Two copies of a project, one of them holding Python caches, are
then duplicates, "identical except ignored entries": each copy shows the number and bytes of
its ignored entries, and the report gives what each rule ignores and the directories holding
the most of it. Nothing is ignored unless asked (``--no-ignore`` drops the rules of the
configuration); a recommended list, the Python caches then the litter of file managers::

    [rules]
    ignore = [
        "__pycache__/", "*.py[co]", ".mypy_cache/", ".pytest_cache/", ".ruff_cache/",
        ".DS_Store", "Thumbs.db", "desktop.ini", ".directory",
    ]

The patterns are those of ``--exclude``: shell wildcards matching the whole name of an entry
(``*.pyc`` does not match ``x.pyc.orig``), or its absolute path for a pattern with a ``/`` (where
``*`` matches ``/`` too: ``*/docs/_build/``), a trailing ``/`` for directories only (``build/``
does not match a script named ``build``). Each snapshot records the rules of its scans: a
report with other rules sees the files that a scan ignored as never hashed, and says so (scan
again with the same rules). An excluded entry that is also ignored does not make its
directories incomplete: the fast way to leave huge generated trees out (``node_modules/``).
pydfm does not delete anything yet: to clean the Python caches, ``py3clean`` (Debian package
``python3-minimal``) or ``find . -name __pycache__ -prune -exec rm -r {} +``; not
``git clean -X``, as what Git ignores is not always disposable (``.env`` files, local
databases).

``--ignore-cache-tags`` (``ignore_cache_tags = true`` in ``[rules]``) also ignores the cache
directories, those holding a ``CACHEDIR.TAG`` file that starts with the signature of the
`Cache Directory Tagging Specification <https://bford.info/cachedir/>`_
(``Signature: 8a477f597d28d172789f06886806bc55``, which ``tar --exclude-caches``, borg and
restic recognize too). pytest, mypy, ruff and cargo write one: the safe way to ignore the
``target/`` of cargo, or a ``build/``, which a name cannot tell apart from a precious
directory. With this rule, a scan reads the first 43 bytes of these files and records the cache
directories in the catalog: a report with the rule over a scan without it compares them, and
says so (scan again with the rule).

Version-control directories (``.git``, also bare repositories ``NAME.git`` and the ``.git``
file of a submodule, ``.hg``, ``.svn``, ``.bzr``) are *atomic units*: each one is compared
whole, names included, as a single content, and nothing inside it is reported by itself (the
duplicates found only inside repositories are counted, a copy inside one is flagged), so that
two clones of a repository, whose ``.git`` always differ a little, are not duplicates while
their working trees may be. ``--atomic PATTERN`` (``atomic`` in the configuration) adds units:
photo libraries (``*.photoslibrary/``), database clusters, virtual machines. The ignore rules do
not apply inside a unit.


How duplicates are detected
===========================

Two entries are duplicates when they have the same *contents*, names ignored: two regular
files with the same bytes (same size and SHA-256 digest of their content), two directories
whose entries match one to one with the same kind and contents, recursively (a file never
matches a directory, a symbolic link only a symbolic link with the same target, a special file
only a special file of the same type). The report says whether the names differ too.

- **Exact classes, no guess.** One bottom-up pass gives every entry a canonical class
  (Aho-Hopcroft-Ullman naming of unordered trees): directories get no hash of their own, so
  that a directory identity is exactly the multiset of the classes of its entries.
- **Partial reads only split.** Other sizes, or other heads and tails, imply other contents;
  only the full SHA-256 digests tell that two files are the same. A file never hashed
  although another file has its size (a preview, a disk unplugged before being compared) is
  never claimed unique nor a duplicate: the report is then partial.
- **Never a claim on incomplete data.** An entry that could not be read, that vanished or
  changed during the scan, a mount point not entered, an entry excluded or a directory
  reached twice (bind mount) makes every directory holding it unique: it is never reported as
  a duplicate. Files are opened without following links nor blocking, and checked to be still
  the file that was listed before and after being read.
- **A digest is reused only for an unchanged file.** The catalog keeps the digest of every
  file read with its inode, size, modification and change times (the change time cannot be
  set by programs, unlike the modification time that tag editors or ``cp -p`` restore), and
  reuses it only if all of them are unchanged and the file had not changed for a few seconds
  when it was read (a change within the same clock tick keeps the times).
- **The same data is not a duplicate.** Roots are resolved; the same directory reached
  through two roots (symbolic link, bind mount, overlapping roots) is scanned once; hard
  links of a file, and hard-linked copies of a tree (``cp -al``, rsnapshot), are reported as
  the same data, not as duplicates.
- **Top-most groups, nothing hidden.** Copies inside duplicated directories are implied by
  them: each group shows one copy per distinct *position* (a root, or one per kind of parent
  directory) and counts the copies implied by duplicated parents, so that every duplicate is
  either shown or implied by a shown group, and no group is entirely implied by another one.
- **What deleting a directory would lose.** Every content (a file, a symbolic link, a special
  file, an empty directory) is counted at the lowest common ancestor of its copies: a directory
  holds every copy of a content exactly when it holds that ancestor, so that one pass gives,
  for every directory, the contents found nowhere else. A hard link elsewhere keeps the data
  but frees nothing: what deleting a directory frees is counted per inode.
- **Ignored entries as if deleted, atomic units whole.** The ignored entries get no class but
  one of their own each, and the directories are classified without them: every result is the
  result of the analysis of the trees from which they would have been deleted, but the bytes
  freed by deleting a directory. An atomic unit is keyed by its classes names included, never
  equal to anything but an identical unit, and counts as one content when telling what
  deleting a directory would lose: a directory holding a repository is redundant only if an
  identical repository exists elsewhere.
- **Similar directories without comparing every pair.** An index of the entries of each
  directory gives the candidate pairs (an entry held by more than 64 directories, such as an
  icon, gives none); each candidate is measured exactly on the recursive contents of the two
  directories, then its pairs of parent directories as long as they stay similar or get closer,
  so that the same files organized differently are found.


Development
===========

The development tools (``black``, ``isort``, ``mypy``, ``pylint``, ``pytest``, ``pytest-cov``,
``hypothesis``) come either from the ``dev`` dependency group, in the virtual environment of an
editable installation (see Installation), or from the Debian 13 packages of the same versions
(``black``, ``isort``, ``mypy``, ``pylint``, ``python3-pytest``, ``python3-pytest-cov``,
``python3-hypothesis``); ``just`` comes from your distribution. The ``.devcontainer/``
directory describes a ``debian:trixie`` development container providing them all. From the
source tree (in the virtual environment, if any)::

    just              # list the recipes
    just test         # run the tests (just coverage: with a coverage report)
    just lint         # black, isort and pylint (just format: reformat the code)
    just mypy         # type checking
    just run scan DIRECTORY...   # run pydfm from the source tree

``tests/test_regressions.py`` holds one test per verified defect, marked ``xfail`` until
it is fixed; ``tests/test_oracle.py`` checks the analysis against a brute-force oracle on
random trees.
