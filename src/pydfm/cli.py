# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""The ``pydfm`` command: find duplicated files and directories."""

__all__ = ["main"]

import argparse
import os
import sys
import warnings
from collections.abc import Sequence
from typing import Any

from pydfm import __version__
from pydfm.core import analyze, number_of_files, report
from pydfm.database import clear_db, get_default_db_path, print_db

PROG_DESCRIPTION = "Find duplicated files and directories."


def custom_formatwarning(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    message: Warning | str,
    category: type[Warning],  # pylint: disable=unused-argument
    filename: str,  # pylint: disable=unused-argument
    lineno: int,  # pylint: disable=unused-argument
    line: str | None = None,  # pylint: disable=unused-argument
) -> str:
    """Ignore everything except the message."""
    return "Warning: " + str(message) + "\n"


class RootPathsAction(argparse.Action):  # pylint: disable=too-few-public-methods
    """Argparse's action class for 'root_paths' arguments."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | Sequence[Any] | None,
        option_string: str | None = None,
    ) -> None:
        if not namespace.printdb and not namespace.cleardb and not values:
            parser.error("too few arguments")
        else:
            namespace.root_paths = values


def build_parser() -> argparse.ArgumentParser:
    """Return the parser of the command line options."""
    parser = argparse.ArgumentParser(prog="pydfm", description=PROG_DESCRIPTION)

    parser.add_argument("--db", "-d", help="database path", metavar="STRING")
    parser.add_argument("--nodb", "-n", help="don't use database file", action="store_true")
    parser.add_argument(
        "--printdb", "-p", help="print the database content and exit", action="store_true"
    )
    parser.add_argument(
        "--cleardb", "-c", help="remove the database content and exit", action="store_true"
    )
    parser.add_argument("--version", "-v", action="version", version="%(prog)s " + __version__)
    parser.add_argument(
        "root_paths", help="root directory", nargs="*", metavar="DIRECTORY", action=RootPathsAction
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Parse the program options and launch the Duplicate File Manager.

    Return the exit status (usage errors exit with status 2 through argparse).
    """
    warnings.formatwarning = custom_formatwarning

    parser = build_parser()
    args = parser.parse_args(argv)

    # SET DB_PATH
    db_path: str | None = None
    if not args.nodb:
        if args.db is None:
            db_path = get_default_db_path()
        else:
            if not os.path.isfile(args.db):  # D3: dbm.dumb creates PATH.dat, not PATH.
                parser.error(f"{args.db} is not a file.")
            db_path = args.db

    # PRINT_DB AND EXIT IF REQUESTED
    if args.printdb:
        print_db(db_path)
        return 0

    # CLEAR_DB AND EXIT IF REQUESTED
    if args.cleardb:
        clear_db(db_path)
        return 0

    # CHECK ROOT_PATHS
    root_paths = args.root_paths
    for path in root_paths:
        if not os.path.isdir(path):
            parser.error(f"{path} is not a directory.")

    # PRINT SOME INFORMATION
    print("Using", db_path, "database")
    print("Number of files to analize:", number_of_files(root_paths))
    print()

    # ANALYZE FILES AND DISPLAY DUPLICATED FILES AND DIRECTORIES
    print(report(analyze(root_paths, db_path)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
