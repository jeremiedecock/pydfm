.. currentmodule:: pydfm

=================
Developer's notes
=================

Source code
~~~~~~~~~~~

The source code is currently `available on GitHub`_ under the terms and
conditions of the :ref:`MIT license <license>`. Fork away!


Bug reports
~~~~~~~~~~~

To search for bugs or report them, please use the PyDFM Bug Tracker at:

    https://github.com/jeremiedecock/pydfm/issues



Contribute
~~~~~~~~~~

PyDFM is written for Python 3.13 and later, with the standard library only. Its development
tools are ``black`` and ``isort`` (format), ``pylint`` (lint), ``mypy`` (strict type checking),
``pytest`` with ``pytest-cov`` and ``hypothesis`` (tests), held at the versions of Debian 13:
the ``dev`` dependency group of ``pyproject.toml`` installs them from PyPI in an editable
installation (see the README), and Debian 13 provides them as packages (the development
container, the CI). Their configuration is in ``pyproject.toml``; ``just`` lists the recipes
that run them.

`PLAN.md`_ holds the verified defects and the evolution plan. Every defect has a regression
test in ``tests/test_regressions.py`` (marked ``xfail`` until it is fixed), the analysis is
checked against a brute-force oracle on random trees (``tests/test_oracle.py``), and golden
reports record the results on ``tests/data/test1`` ... ``test6`` (regenerated with
``PYDFM_UPDATE_GOLDEN=1``).


Release
~~~~~~~

A release sets its version in ``src/pydfm/__init__.py`` (the single source of the version), in
``debian/changelog`` and in ``CHANGES.rst``, then is committed and tagged (e.g. ``v4.0``).

pydfm is published on PyPI by hand, from the developer's machine, with the Debian packages
``python3-build``, ``python3-setuptools`` and ``twine``: nothing is downloaded from PyPI. Build
from a clean clone of the tag (``MANIFEST.in`` grafts whole directories, untracked files
included) into a directory of its own (``dist/`` also receives the ``.deb`` of ``just deb``)::

    git clone --branch v4.0 https://github.com/jeremiedecock/pydfm.git pydfm-release
    cd pydfm-release
    python3 -m build --no-isolation --outdir dist/pypi
    twine check dist/pypi/*
    twine upload dist/pypi/*

``--no-isolation`` builds with Debian's ``setuptools``. ``twine upload`` asks for the user name
``__token__`` and, as the password, a PyPI API token restricted to the ``pydfm`` project
(better typed when asked than stored in ``~/.pypirc``).

Later: publishing from the CI
-----------------------------

PyPI's *trusted publishing* lets the CI publish when a release tag is pushed, with no token
stored anywhere (neither on the developer's machine nor on GitHub):

1. on PyPI, in the publishing settings of the ``pydfm`` project, add a trusted publisher:
   GitHub, owner ``jeremiedecock``, repository ``pydfm``, workflow ``release.yml``,
   environment ``pypi``;
2. on GitHub (Settings, Environments), create the environment ``pypi``, limited to the release
   tags (``v*``), with the developer as required reviewer if each publication is to be
   approved;
3. add ``.github/workflows/release.yml``: a first job builds the distributions in
   ``debian:trixie`` as above and keeps them as an artifact; a second one, in the environment
   ``pypi`` with the ``id-token: write`` permission, publishes them with
   ``pypa/gh-action-pypi-publish`` (pinned to the commit of a release: it handles the
   publication credential), which also uploads their attestations::

    name: Release

    on:
      push:
        tags: ["v*"]

    permissions:
      contents: read

    jobs:
      build:
        runs-on: ubuntu-24.04
        container: debian:trixie
        steps:
          - run: >-
              apt-get update && apt-get install -y --no-install-recommends
              ca-certificates git python3-build python3-setuptools
          - uses: actions/checkout@v4
          - run: python3 -m build --no-isolation --outdir dist/pypi
          - uses: actions/upload-artifact@v4
            with:
              name: dist
              path: dist/pypi/

      publish:
        needs: build
        runs-on: ubuntu-24.04
        environment: pypi
        permissions:
          id-token: write
        steps:
          - uses: actions/download-artifact@v4
            with:
              name: dist
              path: dist/
          - uses: pypa/gh-action-pypi-publish@COMMIT  # the commit of a release, not a tag


Changes
~~~~~~~

.. include:: ../CHANGES.rst
   :start-line: 2


.. _available on GitHub: https://github.com/jeremiedecock/pydfm
.. _PLAN.md: https://github.com/jeremiedecock/pydfm/blob/master/PLAN.md

