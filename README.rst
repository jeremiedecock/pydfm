======================
PyDuplicateFileManager
======================

Copyright (c) 2010-2026 Jérémie Decock

* Source code: https://github.com/jeremiedecock/pydfm
* Issue tracker: https://github.com/jeremiedecock/pydfm/issues

.. begin-intro

.. warning::

    pydfm 4.0 is under development. Its analysis is still the one of version 3.0, whose
    reports contain known false positives (listed in ``PLAN.md``, with the roadmap): never
    take them as a proof that something can be deleted.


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

    pydfm --nodb DIRECTORY...

prints the groups of duplicated directories, the likeness of the directories holding
duplicated files, and the groups of duplicated files. Without ``--nodb``, the digests are
cached in ``~/.pydfm.dat`` (``.dir``, ``.bak``), or next to ``--db PATH``. See ``man pydfm``.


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
    just run --nodb DIRECTORY...   # run pydfm from the source tree

``tests/test_regressions.py`` holds one test per verified defect, marked ``xfail`` until
it is fixed.
