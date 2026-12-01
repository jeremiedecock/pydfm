# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""The ``pydfm`` command: scan directory trees into a catalog, then find their duplicates.

Subcommands: ``scan`` (walk trees into the catalog, reading only the new and changed files
that may have a copy),
``report`` (the duplicates among what the catalog knows), ``similar`` (the pairs of similar
directories), ``diff`` (what differs between two directories), ``where`` (every copy of some
files or directories), ``tui`` (browse them in the terminal: :mod:`pydfm.tui`, which needs
Textual) and ``forget`` (remove roots from the catalog). The rules of PLAN.md 2.3.10 (the
``[rules]`` of the configuration, ``--ignore``, ``--ignore-cache-tags``, ``--no-ignore`` and
``--atomic``) apply to all of them but ``forget``.
"""

__all__ = [
    "EXIT_DUPLICATES",
    "EXIT_ERROR",
    "EXIT_INTERRUPTED",
    "EXIT_NOTHING",
    "EXIT_PARTIAL",
    "build_parser",
    "main",
]

import argparse
import io
import json
import os
import sys
import time
import traceback
from collections.abc import Sequence
from typing import Any, TextIO

from pydfm import __version__
from pydfm.catalog import Catalog, CatalogError
from pydfm.compare import MIN_SIMILARITY, compare, similar
from pydfm.config import Config, ConfigError, load_config, parse_size
from pydfm.contents import MODES
from pydfm.core import Analysis
from pydfm.devices import ReadPolicy
from pydfm.report import (
    comparison_to_json,
    format_comparison,
    format_locations,
    format_scan,
    format_similar,
    format_size,
    format_text,
    locations_to_json,
    similar_to_json,
    to_json,
)
from pydfm.rules import BUILTIN_ATOMIC, Rules
from pydfm.scan import Hooks, Kind, Progress

EXIT_NOTHING = 0
"""Complete, and no duplicate found (``report``) or no copy (``where``); ``scan``: complete."""
EXIT_DUPLICATES = 1
"""Complete, and duplicates found (``report``) or copies found (``where``)."""
EXIT_ERROR = 2
"""Usage or internal error."""
EXIT_PARTIAL = 3
"""Some entries could not be scanned or analyzed (see the errors)."""
EXIT_INTERRUPTED = 130

EPILOG = f"""\
exit status: {EXIT_NOTHING} complete (and, for report, similar, diff and where, nothing \
found), {EXIT_DUPLICATES} duplicates, similar directories, differences or copies found, \
{EXIT_ERROR} usage or internal error, \
{EXIT_PARTIAL} partial (some entries could not be scanned or analyzed: see the errors), \
{EXIT_INTERRUPTED} interrupted. Files: the catalog in $XDG_DATA_HOME/pydfm/catalog.sqlite \
(~/.local/share/pydfm/), the configuration in $XDG_CONFIG_HOME/pydfm/config.toml \
(~/.config/pydfm/)."""

TUI_EPILOG = f"""\
exit status: {EXIT_NOTHING} once quit, {EXIT_ERROR} usage or internal error (Textual missing, no \
terminal, no catalog). Files: as for the other commands (see pydfm --help)."""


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
            step = "small files, heads and tails" if progress.step == 1 else "candidates in full"
            text = (
                f"Reading ({step}): {progress.files_done:,}/{progress.files_total:,} files, "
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


def _positive(text: str) -> int:
    try:
        value = int(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"invalid number: {text!r}") from error
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1: {text}")
    return value


def _percentage(text: str) -> float:
    try:
        value = float(text.removesuffix("%"))
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"invalid percentage: {text!r}") from error
    if not 0 < value <= 100:
        raise argparse.ArgumentTypeError(f"must be more than 0 and at most 100: {text}")
    return value / 100


def _count_or_all(text: str) -> int:
    try:
        value = int(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"invalid number: {text!r}") from error
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be 0 (all) or more: {text}")
    return value


def _size(text: str) -> int:
    try:
        return parse_size(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def build_parser() -> argparse.ArgumentParser:
    """Return the parser of the command line options."""
    parser = argparse.ArgumentParser(
        prog="pydfm",
        description="Find duplicated directories and files (exact contents, names ignored). "
        "The analyzed trees are only read.",
        epilog=EPILOG,
    )
    parser.add_argument("--version", "-v", action="version", version="%(prog)s " + __version__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--catalog",
        metavar="PATH",
        help="the catalog to use (default: $XDG_DATA_HOME/pydfm/catalog.sqlite)",
    )
    common.add_argument(
        "--config",
        metavar="PATH",
        help="the configuration file (default: $XDG_CONFIG_HOME/pydfm/config.toml)",
    )
    rules = argparse.ArgumentParser(add_help=False)
    rules.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="PATTERN",
        help="analyze the entries whose name (or absolute path, for a pattern with a /) matches "
        "PATTERN as if they had been deleted: never compared, never a copy, their files not read "
        "by a scan (shell wildcards; a trailing / for directories only; added to the ignore "
        "rules of the configuration; repeatable)",
    )
    rules.add_argument(
        "--ignore-cache-tags",
        action="store_true",
        help="analyze the directories holding a valid CACHEDIR.TAG file (caches, "
        "https://bford.info/cachedir/) as if they had been deleted, as --ignore does; a scan "
        "reads these files (their first 43 bytes) only with this rule (ignore_cache_tags in "
        "the configuration)",
    )
    rules.add_argument(
        "--no-ignore",
        action="store_true",
        help="drop the ignore rules of the configuration, ignore_cache_tags included (those of "
        "--ignore and --ignore-cache-tags still apply)",
    )
    rules.add_argument(
        "--atomic",
        action="append",
        default=[],
        metavar="PATTERN",
        help="compare the entries matching PATTERN whole, as single contents, and report "
        "nothing inside them by itself (atomic units, added to the built-in "
        f"{', '.join(BUILTIN_ATOMIC)} and to those of the configuration; repeatable)",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    scan = commands.add_parser(
        "scan",
        parents=[common, rules],
        help="scan directory trees into the catalog",
        description="Scan directory trees into the catalog: only the files that are new or "
        "changed since a previous scan, and that may have a copy (another file has the same "
        "size), are read; by their head and tail first when large; never the files that the "
        "ignore rules ignore (but with --mode inventory). An interrupted scan resumes when run "
        "again. The trees are only read.",
        epilog=EPILOG,
    )
    scan.add_argument(
        "--cross-mounts",
        action="store_true",
        default=None,
        help="enter the mount points found below the roots (not entered by default)",
    )
    scan.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="PATTERN",
        help="do not scan the entries whose name (or absolute path, for a pattern with a /) "
        "matches PATTERN (shell wildcards; a trailing / for directories only); their "
        "directories are never duplicates (repeatable)",
    )
    scan.add_argument(
        "--mode",
        choices=MODES,
        help="what to read: nothing (preview: duplicates only suspected, by size and name), "
        "the files that may have a copy (analysis), or every file (inventory, for a disk to "
        "compare later once unplugged); default: inventory for the roots of the inventory "
        "directories of the configuration and on removable disks, analysis otherwise",
    )
    scan.add_argument(
        "--rehash", action="store_true", help="read again what is needed (ignore the digests known)"
    )
    scan.add_argument(
        "--device-type",
        choices=("hdd", "ssd", "nvme"),
        help="the kind of disk holding the roots, when not detected (e.g. behind a USB "
        "bridge): one reader in disk order for hdd, several for ssd and nvme",
    )
    scan.add_argument(
        "--readers", type=_positive, metavar="N", help="files read at the same time on each disk"
    )
    scan.add_argument("roots", nargs="+", metavar="ROOT", help="a directory to scan")
    scan.set_defaults(run=_scan)

    report = commands.add_parser(
        "report",
        parents=[common, rules],
        help="report the duplicates known to the catalog",
        description="Report the duplicated directories and files among PATHs (scanned "
        "directories, or directories inside them), or in the whole catalog, as of their scans.",
        epilog=EPILOG,
    )
    report.add_argument("--json", action="store_true", help="print the report as JSON")
    report.add_argument(
        "--min-size",
        type=_size,
        metavar="SIZE",
        help="leave out the groups of less than SIZE per copy (e.g. 1MiB)",
    )
    report.add_argument("paths", nargs="*", metavar="PATH", help="a directory in the catalog")
    report.set_defaults(run=_report)

    similar_parser = commands.add_parser(
        "similar",
        parents=[common, rules],
        help="list the pairs of similar directories",
        description="List the pairs of similar directories among PATHs (scanned directories, or "
        "directories inside them), or in the whole catalog, as of their scans, by decreasing "
        "bytes in common: the contents of their files are compared, names and organization "
        "ignored. Exact copies (see pydfm report), a directory and its own subdirectories, and "
        "the pairs inside a similar pair are left out.",
        epilog=EPILOG,
    )
    similar_parser.add_argument("--json", action="store_true", help="print the pairs as JSON")
    similar_parser.add_argument(
        "--min-similarity",
        type=_percentage,
        default=MIN_SIMILARITY,
        metavar="PERCENT",
        help="the bytes in common over the bytes of either directory, at least (default: "
        f"{round(MIN_SIMILARITY * 100)}%%)",
    )
    similar_parser.add_argument(
        "--min-size",
        type=_size,
        metavar="SIZE",
        help="leave out the pairs of directories of less than SIZE (e.g. 1MiB)",
    )
    similar_parser.add_argument(
        "--limit",
        type=_count_or_all,
        default=50,
        metavar="N",
        help="show the first N pairs only (default: 50; 0: all)",
    )
    similar_parser.add_argument(
        "paths", nargs="*", metavar="PATH", help="a directory in the catalog"
    )
    similar_parser.set_defaults(run=_similar)

    diff = commands.add_parser(
        "diff",
        parents=[common, rules],
        help="list what differs between two directories",
        description="List what differs between the contents of two directories of the "
        "catalog, as of their scans: the entries renamed or moved (the same contents at another "
        "path), modified (the same path, other contents), only in one of them (contents found "
        "nowhere in the other), or whose contents are not known.",
        epilog=EPILOG,
    )
    diff.add_argument("--json", action="store_true", help="print the differences as JSON")
    diff.add_argument("dir_a", metavar="DIR_A", help="a directory in the catalog")
    diff.add_argument("dir_b", metavar="DIR_B", help="another directory in the catalog")
    diff.set_defaults(run=_diff)

    where = commands.add_parser(
        "where",
        parents=[common, rules],
        help="list every copy of files or directories",
        description="List every copy, in the whole catalog, of the contents of each PATH (a "
        "file or a directory in the catalog), as of their scans.",
        epilog=EPILOG,
    )
    where.add_argument("--json", action="store_true", help="print the copies as JSON")
    where.add_argument("paths", nargs="+", metavar="PATH", help="a file or directory")
    where.set_defaults(run=_where)

    tui = commands.add_parser(
        "tui",
        parents=[common, rules],
        help="browse the duplicates known to the catalog in the terminal",
        description="Browse in the terminal what report, similar, diff and where tell of PATHs "
        "(scanned directories, or directories inside them), or of the whole catalog, as of "
        "their scans: an interactive and read-only front-end, which needs Textual (apt install "
        "python3-textual). Keys: q, Ctrl-C or Ctrl-Q quit, ? or F1 shows the keys of the view.",
        epilog=TUI_EPILOG,
    )
    tui.add_argument(
        "--min-size",
        type=_size,
        metavar="SIZE",
        help="leave out the groups of less than SIZE per copy (e.g. 1MiB)",
    )
    tui.add_argument("paths", nargs="*", metavar="PATH", help="a directory in the catalog")
    tui.set_defaults(run=_tui)

    forget = commands.add_parser(
        "forget",
        parents=[common],
        help="remove roots from the catalog",
        description="Remove scanned roots from the catalog (the trees are not touched).",
    )
    forget.add_argument("roots", nargs="+", metavar="ROOT", help="a root of the catalog")
    forget.set_defaults(run=_forget)
    return parser


def _catalog_path(args: argparse.Namespace, config: Config) -> str:
    return args.catalog or config.catalog or Catalog.default_path()


def _rules(args: argparse.Namespace, config: Config) -> Rules:
    """The rules of the configuration and of the options."""
    ignore = () if args.no_ignore else config.ignore
    cache_tags = args.ignore_cache_tags or (config.ignore_cache_tags and not args.no_ignore)
    return Rules((*ignore, *args.ignore), (*config.atomic, *args.atomic), cache_tags)


def _write(output: str) -> None:
    sys.stdout.write(output)
    sys.stdout.flush()


def _write_json(data: dict[str, Any]) -> None:
    _write(json.dumps(data, indent=2, ensure_ascii=True) + "\n")


def _scan(args: argparse.Namespace, config: Config) -> int:
    for path in args.roots:
        if not os.path.isdir(path):
            raise _UsageError(f"{path} is not a directory")
    progress = _ProgressLine(sys.stderr)
    cross_mounts = config.cross_mounts if args.cross_mounts is None else args.cross_mounts
    rules = _rules(args, config)
    with Catalog(_catalog_path(args, config)) as catalog:
        try:
            result = catalog.scan(
                args.roots,
                cross_mounts=cross_mounts,
                exclude=[*config.exclude, *args.exclude],
                rehash=args.rehash,
                mode=args.mode or config.mode,
                inventory=config.inventory,
                policy=ReadPolicy(device_type=args.device_type, readers=args.readers),
                hooks=Hooks(progress=progress),
                ignore=rules.ignore,
                atomic=rules.atomic,
                ignore_cache_tags=rules.ignore_cache_tags,
            )
        finally:
            progress.clear()
    _write(format_scan(result))
    return EXIT_PARTIAL if result.partial else EXIT_NOTHING


def _analyze(args: argparse.Namespace, config: Config, paths: Sequence[str] | None) -> Analysis:
    """The analysis of ``paths`` (or of the whole catalog) under the rules of the options."""
    rules = _rules(args, config)
    with Catalog(_catalog_path(args, config), readonly=True) as catalog:
        return catalog.analyze(
            paths,
            ignore=rules.ignore,
            atomic=rules.atomic,
            ignore_cache_tags=rules.ignore_cache_tags,
        )


def _report(args: argparse.Namespace, config: Config) -> int:
    analysis = _analyze(args, config, args.paths or None)
    min_size = config.min_size if args.min_size is None else args.min_size
    if min_size:
        analysis = analysis.with_min_size(min_size)
    if args.json:
        _write_json(to_json(analysis))
    else:
        _write(format_text(analysis))
    if analysis.partial:
        return EXIT_PARTIAL
    return EXIT_DUPLICATES if analysis.found else EXIT_NOTHING


def _similar(args: argparse.Namespace, config: Config) -> int:
    analysis = _analyze(args, config, args.paths or None)
    min_size = config.min_size if args.min_size is None else args.min_size
    analysis = analysis.with_min_size(min_size) if min_size else analysis
    pairs = similar(analysis, min_similarity=args.min_similarity, min_size=min_size)
    shown = pairs[: args.limit] if args.limit else pairs
    if args.json:
        _write_json(
            similar_to_json(analysis, shown, min_similarity=args.min_similarity, total=len(pairs))
        )
    else:
        _write(
            format_similar(analysis, shown, min_similarity=args.min_similarity, total=len(pairs))
        )
    if analysis.partial:
        return EXIT_PARTIAL
    return EXIT_DUPLICATES if pairs else EXIT_NOTHING


def _diff(args: argparse.Namespace, config: Config) -> int:
    analysis = _analyze(args, config, [args.dir_a, args.dir_b])
    nodes = []
    for path, root in zip((args.dir_a, args.dir_b), analysis.roots):
        if root.status == "error":
            raise CatalogError(f"{path} is not in the catalog (scan it first)")
        if root.node is None:
            raise _UsageError(f"{args.dir_a} and {args.dir_b} overlap: nothing to compare")
        if analysis.tree.kind[root.node] != Kind.DIRECTORY:
            raise _UsageError(f"{path} is not a directory")
        nodes.append(root.node)
    comparison = compare(analysis, nodes[0], nodes[1])
    if args.json:
        _write_json(comparison_to_json(comparison, rules=analysis.rules))
    else:
        _write(format_comparison(comparison, rules=analysis.rules))
    if comparison.partial:
        return EXIT_PARTIAL
    return EXIT_DUPLICATES if comparison.differences else EXIT_NOTHING


def _where(args: argparse.Namespace, config: Config) -> int:
    rules = _rules(args, config)
    with Catalog(_catalog_path(args, config), readonly=True) as catalog:
        locations = catalog.locate(
            args.paths,
            ignore=rules.ignore,
            atomic=rules.atomic,
            ignore_cache_tags=rules.ignore_cache_tags,
        )
    if args.json:
        _write_json(locations_to_json(locations, rules=rules))
    else:
        _write(format_locations(locations, rules=rules))
    if any(location.found for location in locations):
        return EXIT_DUPLICATES
    if any(
        location.state in ("incomplete", "unverified") or location.unverified
        for location in locations
    ):
        return EXIT_PARTIAL
    return EXIT_NOTHING


def _tui(args: argparse.Namespace, config: Config) -> int:
    try:
        from pydfm import tui  # pylint: disable=import-outside-toplevel
    except ModuleNotFoundError as error:
        if str(error.name).partition(".")[0] not in ("textual", "rich"):
            raise
        raise _UsageError("the TUI needs Textual (apt install python3-textual)") from error
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise _UsageError("the TUI needs a terminal (its standard input and output)")
    path = _catalog_path(args, config)
    # Checked before the screen is taken over (the worker loading the analysis opens it again,
    # in its own thread).
    Catalog(path, readonly=True).close()
    min_size = config.min_size if args.min_size is None else args.min_size
    status = tui.run(path, args.paths or None, rules=_rules(args, config), min_size=min_size)
    # Never 1 (found) after an error.
    return EXIT_NOTHING if status == 0 else EXIT_ERROR


def _forget(args: argparse.Namespace, config: Config) -> int:
    with Catalog(_catalog_path(args, config)) as catalog:
        forgotten = catalog.forget(args.roots)
    _write("".join(f"Forgotten: {path}\n" for path in forgotten))
    return EXIT_NOTHING


class _UsageError(Exception):
    """A usage error found after parsing (printed like argparse's)."""


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ``pydfm`` command and return its exit status (argparse exits on usage errors)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")
    try:
        config = load_config(args.config)
        status: int = args.run(args, config)
    except (_UsageError, ConfigError) as error:
        print(f"{parser.prog} {args.command}: error: {error}", file=sys.stderr)
        return EXIT_ERROR
    except CatalogError as error:
        print(f"pydfm: error: {error}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        message = "pydfm: interrupted"
        if args.command == "scan":
            message += (
                " (the files read so far are kept in the catalog: run the same command again "
                "to resume)"
            )
        print(message, file=sys.stderr)
        return EXIT_INTERRUPTED
    except BrokenPipeError:
        # The reader went away (e.g. "pydfm report | head"): silence the final flush.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return EXIT_ERROR
    except Exception:  # pylint: disable=broad-exception-caught
        # Never let a crash read as "duplicates found" (1 is Python's status for uncaught
        # exceptions).
        print(f"pydfm: internal error\n{traceback.format_exc()}", file=sys.stderr, end="")
        return EXIT_ERROR
    return status


if __name__ == "__main__":
    sys.exit(main())
