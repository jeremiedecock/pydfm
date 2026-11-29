# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""PyDuplicateFileManager (pydfm): find duplicated files and directory subtrees.

The library API is :func:`pydfm.core.analyze`, which returns plain data (an
:class:`pydfm.core.Analysis`), and :mod:`pydfm.report` to format it as text or JSON; the
``pydfm`` command (:mod:`pydfm.cli`) is a thin front-end on top of them.
"""

# Single source of the version (PEP 440), read by pyproject.toml and docs/conf.py.
__version__ = "4.0.dev0"

__all__ = ["cli", "core", "report", "scan"]
