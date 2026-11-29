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

Linux and Python 3.13 or later (the standard library only). The target platform is Debian 13
with its system Python; Windows and macOS are not supported.


Installation
============

Build the Debian package from the source tree, then install it::

    dpkg-buildpackage -us -uc -b
    sudo apt install ../pydfm_4.0~dev0_all.deb

The build needs the packages ``debhelper``, ``dh-python``, ``pybuild-plugin-pyproject``,
``python3-all``, ``python3-setuptools``, ``python3-pytest`` and ``python3-hypothesis``.
``just deb`` builds it in a temporary copy of the tree instead.


Usage
=====

::

    pydfm scan [--exclude PATTERN]... [--cross-mounts] [--mode MODE] [--rehash] ROOT...
    pydfm report [--json] [--min-size SIZE] [PATH...]
    pydfm where [--json] PATH...
    pydfm forget ROOT...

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

- the groups of duplicated directories (same contents, recursively), then of duplicated files
  outside them, then of the duplicates inside duplicated directories, each group with its size,
  its number of copies, whether the names differ, and sorted by recoverable bytes
  (``--min-size`` leaves the small groups out);
- the hard links and hard-linked copies of directories (the same data: nothing to recover);
- the number of empty files and directories (never reported as duplicates);
- the errors (unreadable, vanished, or changed during the scan: the analysis is then partial),
  the mount points not entered (``scan --cross-mounts`` enters them) and the entries excluded
  (``scan --exclude``).

``pydfm where PATH...`` lists every copy of the contents of each file or directory ("is this
also on my backup disk?"); ``pydfm forget ROOT...`` removes roots from the catalog.

Each root of a report shows when it was scanned, and whether its disk is still mounted there:
the claims are exact as of the scans. ``--json``
prints the same data as JSON. The exit status is 0 when the run is complete and found nothing,
1 when duplicates (or copies) were found, 2 on usage or internal errors, 3 when the scan or the
analysis is partial. Defaults can be set in ``~/.config/pydfm/config.toml``::

    catalog = "~/pydfm/catalog.sqlite"

    [scan]
    exclude = [".cache", "*.tmp", "~/.local/share/Trash"]
    inventory = ["/media/backup"]

    [report]
    min_size = "1 MiB"

See ``man pydfm``.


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


Development
===========

The development tools are Debian packages too (``black``, ``isort``, ``mypy``, ``pylint``,
``python3-pytest``, ``python3-pytest-cov``, ``python3-hypothesis``, ``just``); the
``.devcontainer/`` directory describes a ``debian:trixie`` development container providing
them. From the source tree::

    just              # list the recipes
    just test         # run the tests (just coverage: with a coverage report)
    just lint         # black, isort and pylint (just format: reformat the code)
    just mypy         # type checking
    just run scan DIRECTORY...   # run pydfm from the source tree

``tests/test_regressions.py`` holds one test per verified defect, marked ``xfail`` until
it is fixed; ``tests/test_oracle.py`` checks the analysis against a brute-force oracle on
random trees.
