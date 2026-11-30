"""Test support: build trees on disk, run the analysis and read its result.

The tests state their expectations through :class:`Result` (the groups that the analysis
claims to be duplicates, as paths relative to a base directory, its errors, labels and
sizes, containment, similar directories, ignored entries and atomic units, what ``where`` and
``diff`` say), never through the report text, so that they survive the changes of the
analysis: only this module has to follow the library API.

The analysis runs like the ``pydfm`` command does: a scan into a catalog (in memory, one per
base directory, kept from one call to the next), then the analysis of what the catalog loads.

Run as a script, it prints the claimed groups as JSON (used by the tests that must run the
analysis in another process, e.g. inside a user namespace)::

    python3 tests/support.py BASE ROOT...
"""

import contextlib
import dataclasses
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

import pydfm.core
from pydfm.catalog import Catalog
from pydfm.compare import compare, similar
from pydfm.core import Analysis, Group, Member, locate
from pydfm.report import format_text
from pydfm.scan import Hooks, Kind

TESTS_DIR = Path(__file__).resolve().parent
DATA_DIR = TESTS_DIR / "data"
# Directory holding the "pydfm" package under test (src/, or the build directory of pybuild).
PACKAGE_PARENT_DIR = Path(pydfm.core.__file__).resolve().parent.parent

# The MD5 digest of the empty content, as a hex string.
MD5_EMPTY = "d41d8cd98f00b204e9800998ecf8427e"

# A well-known MD5 collision (Wang, Feng, Lai and Yu, 2004): two different 128-byte messages
# with the same MD5 digest (79054025255fb1a26e4bc422aef54eb4).
MD5_COLLISION = (
    bytes.fromhex(
        "d131dd02c5e6eec4693d9a0698aff95c2fcab58712467eab4004583eb8fb7f89"
        "55ad340609f4b30283e488832571415a085125e8f7cdc99fd91dbdf280373c5b"
        "d8823e3156348f5bae6dacd436c919c6dd53e2b487da03fd02396306d248cda0"
        "e99f33420f577ee8ce54b67080a80d1ec69821bcb6a8839396f9652b6ff72a70"
    ),
    bytes.fromhex(
        "d131dd02c5e6eec4693d9a0698aff95c2fcab50712467eab4004583eb8fb7f89"
        "55ad340609f4b30283e4888325f1415a085125e8f7cdc99fd91dbd7280373c5b"
        "d8823e3156348f5bae6dacd436c919c6dd53e23487da03fd02396306d248cda0"
        "e99f33420f577ee8ce54b67080280d1ec69821bcb6a8839396f965ab6ff72a70"
    ),
)

IS_ROOT = os.geteuid() == 0
skip_if_root = pytest.mark.skipif(IS_ROOT, reason="root ignores file permissions")


# TREES ########################################################################


@dataclass(frozen=True)
class Symlink:
    """A symbolic link to ``target`` (never followed by the analysis)."""

    target: str


@dataclass(frozen=True)
class HardLink:
    """A hard link to the file at ``target``, relative to the base of :func:`make_tree`."""

    target: str


@dataclass(frozen=True)
class Fifo:
    """A named pipe."""


@dataclass(frozen=True)
class Socket:
    """A UNIX domain socket."""


@dataclass(frozen=True)
class Unreadable:
    """A directory holding ``entries``, made unreadable (mode 000) once filled."""

    entries: "Mapping[str, Entry]" = field(default_factory=dict)


type Entry = bytes | str | Mapping[str, Entry] | Symlink | HardLink | Fifo | Socket | Unreadable
"""A file (bytes or text content), a directory (mapping of names to entries), or else."""


def make_tree(base: Path, spec: Mapping[str, Entry]) -> list[Path]:
    """Create the entries of ``spec`` in ``base`` (created if needed).

    Return the directories made unreadable (deepest first): callers must give them their
    permissions back (:func:`restore_permissions`) before removing the tree.
    """
    unreadable: list[Path] = []
    _make_entries(base, base, spec, unreadable)
    return unreadable


def _make_entries(
    base: Path, directory: Path, spec: Mapping[str, Entry], unreadable: list[Path]
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, entry in spec.items():
        path = directory / name
        match entry:
            case bytes():
                path.write_bytes(entry)
            case str():
                path.write_text(entry, encoding="utf-8")
            case Symlink(target):
                path.symlink_to(target)
            case HardLink(target):
                os.link(base / target, path)
            case Fifo():
                os.mkfifo(path)
            case Socket():
                make_socket(path)
            case Unreadable(entries):
                _make_entries(base, path, entries, unreadable)
                path.chmod(0)
                unreadable.append(path)
            case _:
                _make_entries(base, path, entry, unreadable)


def make_socket(path: Path) -> None:
    """Create a UNIX domain socket file at ``path`` (whatever its length)."""
    # AF_UNIX addresses are limited to about 107 bytes: bind a relative name.
    with contextlib.chdir(path.parent), socket.socket(socket.AF_UNIX) as sock:
        sock.bind(path.name)


def restore_permissions(paths: Sequence[Path]) -> None:
    """Give back their permissions to directories made unreadable (deepest first)."""
    for path in reversed(paths):  # Parents first, or their children cannot be reached.
        path.chmod(0o700)


# ANALYSIS #####################################################################


@dataclass
class Result:  # pylint: disable=too-many-instance-attributes
    """What an analysis claims, with paths relative to ``base``."""

    base: Path
    dir_groups: list[frozenset[str]]
    """Groups of directories claimed to be duplicates, in report order."""
    file_groups: list[frozenset[str]]
    """Groups of files claimed to be duplicates, in report order."""
    likeness: dict[frozenset[str], float]
    """Similarity (percent) of the pairs of directories reported as similar (PLAN.md,
    2.3.6)."""
    dir_identities: dict[str, int]
    """Identity (content class) of every directory found, before any grouping."""
    errors: list[str]
    """The issues of the run (``path: kind: detail``, paths relative to ``base``)."""
    report: str
    """The text report."""
    labels: dict[frozenset[str], frozenset[str]] = field(default_factory=dict)
    """Labels of the claimed groups: ``names-differ`` or ``names-identical``, and
    ``inside-duplicate`` for the duplicates inside duplicated directories."""
    sizes: dict[frozenset[str], int] = field(default_factory=dict)
    """Size in bytes of the members of each claimed group."""
    lost_contents: dict[str, int] = field(default_factory=dict)
    """For every directory, the number of contents all of whose copies it holds (PLAN.md,
    2.3.5)."""
    redundant: dict[str, frozenset[str]] = field(default_factory=dict)
    """The directories reported as redundant, with their contents found nowhere else (none:
    fully redundant)."""
    partial: bool = False
    """Whether the analysis says it is partial."""
    hard_links: list[frozenset[str]] = field(default_factory=list)
    """The paths of each group of hard links (the same data under several paths)."""
    freed: dict[str, int] = field(default_factory=dict)
    """For every directory, the bytes that deleting it would free (PLAN.md 2.3.5)."""
    ignored: dict[str, tuple[int, int]] = field(default_factory=dict)
    """The members of the claimed groups holding ignored entries (PLAN.md 2.3.10), with the
    number of those entries and their bytes: the entries counted are the top-most ones that
    match an ignore rule (none is inside another one counted), the bytes are those of every
    regular file at or below them."""
    ignored_totals: dict[str, tuple[int, int]] = field(default_factory=dict)
    """For every ignore rule in effect, the entries that it ignores and their bytes, counted
    as in :attr:`ignored` (an entry matching several rules counts for the first one)."""
    inside_units: frozenset[str] = frozenset()
    """The members of the claimed groups that are strictly inside an atomic unit (shown as
    copies, flagged; PLAN.md 2.3.10)."""
    unit_members: frozenset[str] = frozenset()
    """The members of the claimed groups that are atomic units themselves (flagged)."""
    analysis: Analysis | None = field(default=None, repr=False, compare=False)
    """The analysis itself, for :meth:`where` and :meth:`diff`."""

    @property
    def groups(self) -> list[frozenset[str]]:
        """All the claimed groups, directories first."""
        return self.dir_groups + self.file_groups

    def claimed(self, *paths: str) -> bool:
        """Whether ``paths`` are claimed to be duplicates of each other (same group)."""
        wanted = set(paths)
        return any(wanted <= group for group in self.groups)

    def claimed_paths(self) -> set[str]:
        """Every path that is a member of a claimed group."""
        return set().union(*self.groups)

    def where(self, path: str) -> tuple[str, frozenset[tuple[str, bool, bool]], int]:
        """What ``pydfm where`` says of ``path``: its state (``ok``, ``incomplete``,
        ``ignored``...), its copies (path, same data, names differ) and the files elsewhere
        never hashed although they have the size of one of its files."""
        location = locate(self._analysis(), self._entry(path))
        copies = frozenset(
            (self._relative(copy.path), copy.same_data, copy.names_differ)
            for copy in location.copies
        )
        return location.state, copies, location.unverified

    def diff(
        self, path_a: str, path_b: str
    ) -> tuple[int, list[tuple[str, str | None, str | None]]]:
        """What ``pydfm diff`` says of two directories: the bytes that they have in common, and
        the differences (change, path in the first one, path in the second one)."""
        comparison = compare(self._analysis(), self._entry(path_a), self._entry(path_b))
        differences = [
            (item.change, item.a.path if item.a else None, item.b.path if item.b else None)
            for item in comparison.differences
        ]
        return comparison.shared, differences

    def _analysis(self) -> Analysis:
        assert self.analysis is not None
        return self.analysis

    def _relative(self, path: str) -> str:
        return os.path.relpath(path, self.base)

    def _entry(self, path: str) -> int:
        """The entry of ``path`` (relative to :attr:`base`) in the tree of the analysis."""
        full_path = os.path.join(self.base, path)
        for index, entry_path in enumerate(self._analysis().tree.paths()):
            if entry_path == full_path:
                return index
        raise KeyError(path)


HOOKS = Hooks()
"""The hooks passed to the analysis (set by the injection points below)."""

SETTLED_NS = 3600 * 10**9
"""How much later than the real time the scans of :func:`run_analysis` think they run: the
files built by a test are never racy (just written), so that a second run reads nothing.
The tests of the racy rule use a catalog of their own with the real clock."""

_CATALOG: tuple[Path, Catalog] | None = None


def catalog_for(base: Path) -> Catalog:
    """The catalog of the analyses of ``base`` (a new one when ``base`` changes)."""
    global _CATALOG  # pylint: disable=global-statement
    if _CATALOG is None or _CATALOG[0] != base:
        if _CATALOG is not None:
            _CATALOG[1].close()
        _CATALOG = (base, Catalog(":memory:"))
    return _CATALOG[1]


def run_analysis(  # pylint: disable=too-many-arguments,too-many-locals
    base: Path,
    roots: Sequence[str],
    *,
    cross_mounts: bool = False,
    exclude: Sequence[str] = (),
    ignore: Sequence[str] = (),
    atomic: Sequence[str] = (),
) -> Result:
    """Scan the trees ``base/root`` for each root (relative paths, or ``.``) into the catalog
    of ``base``, then analyze them.

    The entries matching the ``exclude`` patterns are not scanned. ``ignore`` and ``atomic``
    are the rules of PLAN.md 2.3.10 (ignored entries, atomic units added to the built-in
    ones), given to the scan and to the analysis.
    """
    base = base.resolve()
    paths = [os.path.join(base, root) for root in roots]
    catalog = catalog_for(base)
    hooks = dataclasses.replace(HOOKS, clock=lambda: time.time_ns() + SETTLED_NS)
    # Phase 4b.2 of PLAN.md: the rules are not in the API yet, hence untyped arguments.
    rules: dict[str, Any] = (
        {"ignore": list(ignore), "atomic": list(atomic)} if ignore or atomic else {}
    )
    catalog.scan(paths, cross_mounts=cross_mounts, exclude=exclude, hooks=hooks, **rules)
    analysis = catalog.analyze(paths, **rules)

    def rel(path: str) -> str:
        return os.path.relpath(path, base)

    def members(group: Group) -> frozenset[str]:
        return frozenset(rel(member.path) for member in group.members)

    def labels(group: Group) -> frozenset[str]:
        names = "names-differ" if group.names_differ else "names-identical"
        return frozenset([names, *(["inside-duplicate"] if group.inside_duplicate else [])])

    # Phase 4b.2: what the analysis says of the ignored entries and of the atomic units is not
    # in the API yet: replace these getattr() by the attributes once they exist.
    def ignored(member: Member) -> tuple[int, int]:
        return getattr(member, "ignored", 0), getattr(member, "ignored_bytes", 0)

    def flagged(flag: str) -> frozenset[str]:
        return frozenset(
            rel(member.path)
            for group in analysis.groups
            for member in group.members
            if getattr(member, flag, False)
        )

    tree = analysis.tree
    return Result(
        base=base,
        dir_groups=[members(group) for group in analysis.groups if group.kind == "directory"],
        file_groups=[members(group) for group in analysis.groups if group.kind == "file"],
        likeness={
            frozenset({rel(pair.a.path), rel(pair.b.path)}): pair.similarity * 100
            for pair in similar(analysis)
        },
        dir_identities={
            rel(path): analysis.content_class[index]
            for index, path in enumerate(tree.paths())
            if tree.kind[index] == Kind.DIRECTORY
        },
        lost_contents={
            rel(path): analysis.containment.lost[index]
            for index, path in enumerate(tree.paths())
            if tree.kind[index] == Kind.DIRECTORY
        },
        redundant={
            rel(item.path): frozenset(rel(unique.path) for unique in item.unique)
            for item in analysis.redundant
        },
        errors=[f"{rel(issue.path)}: {issue.kind}: {issue.detail}" for issue in analysis.issues],
        report=format_text(analysis),
        labels={members(group): labels(group) for group in analysis.groups},
        sizes={members(group): group.size for group in analysis.groups},
        partial=analysis.partial,
        hard_links=[frozenset(map(rel, links.paths)) for links in analysis.hard_links],
        freed={
            rel(path): analysis.containment.freed[index]
            for index, path in enumerate(tree.paths())
            if tree.kind[index] == Kind.DIRECTORY
        },
        ignored={
            rel(member.path): ignored(member)
            for group in analysis.groups
            for member in group.members
            if ignored(member)[0]
        },
        ignored_totals={
            total.pattern: (total.entries, total.bytes)
            for total in getattr(analysis, "ignored_totals", ())
        },
        inside_units=flagged("inside_unit"),
        unit_members=flagged("unit"),
        analysis=analysis,
    )


# INJECTION POINTS ###########################################################


def _set_hook(monkeypatch: pytest.MonkeyPatch, **hooks: Any) -> None:
    monkeypatch.setattr(sys.modules[__name__], "HOOKS", dataclasses.replace(HOOKS, **hooks))


def record_content_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the path of every file whose content the analysis reads."""
    reads: list[str] = []
    _set_hook(monkeypatch, before_open=reads.append)
    return reads


def before_stat(monkeypatch: pytest.MonkeyPatch, hook: Callable[[str], None]) -> None:
    """Call ``hook(path)`` after an entry has been listed and before it is stat'ed."""
    _set_hook(monkeypatch, before_stat=hook)


def before_read(monkeypatch: pytest.MonkeyPatch, hook: Callable[[str], None]) -> None:
    """Call ``hook(path)`` after a file has been stat'ed and before its content is read."""
    _set_hook(monkeypatch, before_open=hook)


# COMMAND LINE ###############################################################


def run_cli(
    args: Sequence[str | os.PathLike[str]],
    *,
    cwd: Path,
    home: Path,
    env: Mapping[str, str] | None = None,
    prefix: Sequence[str] = (),
) -> subprocess.CompletedProcess[bytes]:
    """Run ``python3 -m pydfm ARGS`` with ``HOME`` redirected to ``home``.

    The locale defaults to ``C.UTF-8``; ``env`` adds or overrides variables, and ``prefix`` is
    prepended to the command line (e.g. ``unshare``).
    """
    full_env = child_env() | {"HOME": str(home), "LC_ALL": "C.UTF-8"} | dict(env or {})
    command = [*prefix, sys.executable, "-m", "pydfm", *map(str, args)]
    return subprocess.run(command, cwd=cwd, env=full_env, capture_output=True, check=False)


def scan_and_report(
    roots: Sequence[str], *, cwd: Path, home: Path, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[bytes]:
    """Run ``pydfm scan ROOTS``, then ``pydfm report ROOTS`` (see :func:`run_cli`).

    Return the run of the report, or the run of the scan if it failed (status 2 or more,
    except 3: a partial scan).
    """
    scanned = run_cli(["scan", *roots], cwd=cwd, home=home, env=env)
    if scanned.returncode not in (0, 3):
        return scanned
    return run_cli(["report", *roots], cwd=cwd, home=home, env=env)


def child_env() -> dict[str, str]:
    """The environment of a Python child process importing the package under test.

    Without the locale, XDG, Python and coverage (pytest-cov) variables of this process.
    """
    excluded = ("LC_", "XDG_", "PYTHON", "COV_CORE_")
    env = {k: v for k, v in os.environ.items() if not k.startswith(excluded) and k != "LANG"}
    env["PYTHONPATH"] = os.pathsep.join([str(PACKAGE_PARENT_DIR), str(TESTS_DIR)])
    return env


def _main(argv: Sequence[str]) -> None:
    base, *roots = argv
    result = run_analysis(Path(base), roots)
    print(json.dumps({"groups": [sorted(group) for group in result.groups]}))


if __name__ == "__main__":
    _main(sys.argv[1:])
