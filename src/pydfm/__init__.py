# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""PyDuplicateFileManager (pydfm): find duplicated files and directory subtrees.

The library API is :func:`pydfm.core.analyze` (and :func:`pydfm.core.report` to format its
result as text); the ``pydfm`` command (:mod:`pydfm.cli`) is a thin front-end on top of it.
"""

# Single source of the version (PEP 440), read by pyproject.toml and docs/conf.py.
__version__ = "4.0.dev0"

__all__ = ["core", "database", "file_hash"]
