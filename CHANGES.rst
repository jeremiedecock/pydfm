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

