# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""Manage the database (``dbm.dumb``) caching the computed file digests.

Known defects (PLAN.md): the cache never hits (D1), its default location is not
XDG-compliant (D4), clearing it is quadratic (D5) and its values are printed as raw
``bytes`` reprs (D7). It is to be removed in phase 1 and replaced by the catalog of phase 2.
"""

__all__ = ["get_default_db_path", "print_db", "clear_db"]

import dbm.dumb
import os


def get_default_db_path() -> str:
    """Return the default database path (``~/.pydfm``)."""
    return os.path.join(os.path.expanduser("~"), ".pydfm")


def print_db(db_path: str | None) -> None:
    """Print the database content."""
    if db_path is None:
        print("No database.")
        return

    db = dbm.dumb.open(db_path, "c")
    if len(db) == 0:
        print("Empty database.")
    else:
        for file_path, file_attributes in list(db.items()):
            file_mtime, file_size, file_md5 = file_attributes.split()
            # D7: the values are bytes, printed as b'...' reprs.
            print(f"{file_path!s} {file_mtime!s} {file_size!s} {file_md5!s}")
        print(len(db), "files are recorded in", db_path)
    db.close()


def clear_db(db_path: str | None) -> None:
    """Remove the database content."""
    if db_path is None:
        print("No database.")
        return

    print("Clear ", db_path)
    db = dbm.dumb.open(db_path, "c")
    db.clear()  # D5: quadratic, removing the three files would be instant.
    db.close()
