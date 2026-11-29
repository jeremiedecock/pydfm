Changelog
=========

4.0 (unreleased)
----------------

Development version: see ``PLAN.md`` for the roadmap and the known defects.

Phase 0 (safety net), the analysis and its report being unchanged:

- ``src/`` layout and ``pyproject.toml`` (setuptools) instead of ``setup.py``; Python 3.13 or
  later, type hints checked by mypy (strict), formatting with black and isort, linting with
  pylint.
- A single ``pydfm`` command (console entry point, also ``python3 -m pydfm``) replacing the
  ``pydfm-nox`` script; the Tk GUI (the former ``pydfm`` script) is removed.
- One library function, ``pydfm.core.analyze()``, instead of the pipeline copied in each
  script; ``pydfm.core.report()`` formats its result.
- Tests: one regression test per verified defect (``xfail`` until fixed), a brute-force
  oracle with property-based tests (Hypothesis), golden reports of ``tests/data``, synthetic
  scale tests.
- Debian packaging with dh-python (``debian/``), replacing ``misc/debian/`` and
  ``debian8-dist.sh``; ``misc/tools/check`` removed (its unique count was wrong).
- A ``justfile``, a ``debian:trixie`` development container, GitHub Actions CI, and
  instructions for AI agents (``CLAUDE.md``, ``.claude/skills/``).

Phase 1 (a correct read-only analyzer):

- New analysis: exact canonical classes of files and directories (no more false duplicates
  from symbolic links, special files, empty or unreadable directories, digest confusions or
  MD5 collisions), SHA-256 content digests, groups shown once per distinct position (no
  duplicate hidden inside duplicated directories or with a root, groups collapsed).
- Integrity: roots resolved and scanned once, aliases (bind mounts) and hard links reported
  as the same data, mount points not entered by default (``--cross-mounts``), entries that
  cannot be read or that change during the scan recorded and never claimed as duplicates,
  files opened without following links, blocking or updating their access time.
- Robustness: no error aborts the run any more; exit statuses 0 (nothing found), 1
  (duplicates found), 2 (usage or internal error), 3 (partial analysis).
- New report: sizes, copies, names identical or not, sorted by recoverable bytes, sections
  for the duplicates inside duplicated directories, hard links, empty items, errors and mount
  points not entered; escaped paths; ``--json``; progress on stderr.
- Removed: the digest cache (``--db``, ``--nodb``, ``--printdb``, ``--cleardb``; the catalog
  of phase 2 replaces it), the directory likeness (phase 4 replaces it), the
  ``pydfm.file_hash`` and ``pydfm.database`` modules. Library API: ``pydfm.core.analyze()``,
  ``pydfm.report.format_text()`` and ``to_json()``.

0.1 (2010-02-16)
----------------

Initial version.


0.2 (?)
-------

Changes:

- ?


0.3 (2015-11)
-------------

Changes:

- change the package name (from `clonefinder` to `pydfm`)
- miscellaneous updates and bug fixes

