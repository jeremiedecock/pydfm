# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""The ``pydfm`` command: find duplicated files and directories."""

__all__ = ["EXIT_DUPLICATES", "EXIT_ERROR", "EXIT_NOTHING", "EXIT_PARTIAL", "main"]

import argparse
import io
import json
import os
import sys
import time
import traceback
from collections.abc import Sequence
from typing import TextIO

from pydfm import __version__
from pydfm.core import Analysis, analyze
from pydfm.report import format_size, format_text, to_json
from pydfm.scan import Hooks, Progress

EXIT_NOTHING = 0
"""The analysis is complete and found no duplicate."""
EXIT_DUPLICATES = 1
"""The analysis is complete and found duplicates."""
EXIT_ERROR = 2
"""Usage or internal error."""
EXIT_PARTIAL = 3
"""Some entries could not be analyzed (see the errors of the report)."""
EXIT_INTERRUPTED = 130

EPILOG = f"""\
exit status: {EXIT_NOTHING} no duplicate found, {EXIT_DUPLICATES} duplicates found, \
{EXIT_ERROR} usage or internal error, {EXIT_PARTIAL} partial analysis (some entries could not \
be analyzed: see the errors at the end of the report)"""


class _ProgressLine:
    """Live progress on a terminal (nothing when the stream is not a terminal)."""

    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self.enabled = stream.isatty()
        self.last = 0.0
        self.phase = ""
        self.phase_start = 0.0
        self.shown = False

    def __call__(self, progress: Progress) -> None:
        now = time.monotonic()
        if progress.phase != self.phase:
            self.phase, self.phase_start = progress.phase, now
        if not self.enabled or now - self.last < 0.25:
            return
        self.last = now
        if progress.phase == "scan":
            text = f"Scanning: {progress.entries:,} entries"
        else:
            text = (
                f"Reading: {progress.files_done:,}/{progress.files_total:,} files, "
                f"{format_size(progress.bytes_done)}/{format_size(progress.bytes_total)}"
            )
            elapsed = now - self.phase_start
            if elapsed > 1 and progress.bytes_done:
                rate = progress.bytes_done / elapsed
                eta = int((progress.bytes_total - progress.bytes_done) / rate)
                text += f", {format_size(int(rate))}/s, ETA {eta // 3600}:{eta // 60 % 60:02}"
                text += f":{eta % 60:02}"
        self.stream.write(f"\r{text}\x1b[K")
        self.stream.flush()
        self.shown = True

    def clear(self) -> None:
        """Erase the progress line."""
        if self.shown:
            self.stream.write("\r\x1b[K")
            self.stream.flush()


def build_parser() -> argparse.ArgumentParser:
    """Return the parser of the command line options."""
    parser = argparse.ArgumentParser(
        prog="pydfm",
        description="Find duplicated directories and files (exact contents, names ignored). "
        "The analyzed trees are only read.",
        epilog=EPILOG,
    )
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument(
        "--cross-mounts",
        action="store_true",
        help="enter the mount points found below the directories (not entered by default)",
    )
    parser.add_argument("--version", "-v", action="version", version="%(prog)s " + __version__)
    parser.add_argument("roots", nargs="+", metavar="DIRECTORY", help="a directory to analyze")
    return parser


def exit_status(analysis: Analysis) -> int:
    """The exit status for ``analysis``."""
    if analysis.partial:
        return EXIT_PARTIAL
    return EXIT_DUPLICATES if analysis.found else EXIT_NOTHING


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ``pydfm`` command and return its exit status (argparse exits on usage errors)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    for path in args.roots:
        if not os.path.isdir(path):
            parser.error(f"{path} is not a directory")
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")
    progress = _ProgressLine(sys.stderr)
    try:
        try:
            analysis = analyze(
                args.roots, cross_mounts=args.cross_mounts, hooks=Hooks(progress=progress)
            )
        finally:
            progress.clear()
        if args.json:
            output = json.dumps(to_json(analysis), indent=2, ensure_ascii=True) + "\n"
        else:
            output = format_text(analysis)
        sys.stdout.write(output)
        sys.stdout.flush()
    except KeyboardInterrupt:
        print("pydfm: interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED
    except BrokenPipeError:
        # The reader went away (e.g. "pydfm DIR | head"): silence the final flush.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return EXIT_ERROR
    except Exception:  # pylint: disable=broad-exception-caught
        # Never let a crash read as "duplicates found" (1 is Python's status for uncaught
        # exceptions).
        print(f"pydfm: internal error\n{traceback.format_exc()}", file=sys.stderr, end="")
        return EXIT_ERROR
    return exit_status(analysis)


if __name__ == "__main__":
    sys.exit(main())
