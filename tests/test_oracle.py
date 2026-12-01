"""Oracle and property-based tests: the analysis against the brute-force oracle.

Hypothesis generates random forests that are written to disk, analyzed, and checked against
:mod:`oracle`. The properties that the current version violates are marked ``xfail``, with an
explicit ``@example`` reproducing the defect so that they fail on every run (strict xfail); the
examples of the defects fixed are kept as explicit examples.
"""

import contextlib
import dataclasses
import os
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

import pytest
import support
from conftest import TreeBuilder
from hypothesis import example, given
from hypothesis import strategies as st
from oracle import Forest, Node, inside
from support import (
    Entry,
    Fifo,
    Result,
    Socket,
    Symlink,
    Unreadable,
    make_socket,
    make_tree,
    restore_permissions,
    run_analysis,
    skip_if_root,
)

import pydfm.devices
from pydfm.catalog import Catalog
from pydfm.compare import compare
from pydfm.core import Analysis, analyze

# STRATEGIES ###################################################################

NAMES = st.sampled_from(["a", "b", "c", "d"])
# Few distinct contents, so that duplicated files and directories are frequent.
CONTENTS = st.sampled_from([b"", b"x", b"y", b"xy"])


def directories(entries: st.SearchStrategy[Entry], min_size: int) -> st.SearchStrategy[Entry]:
    """Directories holding ``entries``."""
    return st.dictionaries(NAMES, entries, min_size=min_size, max_size=4)


# Regular files and non-empty directories only (the trees where version 3.0 was right about
# what it claimed).
PLAIN_ENTRIES = st.recursive(CONTENTS, lambda inner: directories(inner, 1), max_leaves=10)
PLAIN_ROOTS = st.dictionaries(NAMES, PLAIN_ENTRIES, min_size=1, max_size=4)

# Anything a tree can hold: empty and unreadable directories, symlinks, FIFOs, sockets.
ANY_LEAVES = st.one_of(CONTENTS, st.builds(Symlink, NAMES), st.just(Fifo()), st.just(Socket()))
ANY_ENTRIES = st.recursive(
    ANY_LEAVES,
    lambda inner: st.one_of(directories(inner, 0), st.builds(Unreadable, directories(inner, 0))),
    max_leaves=10,
)
ANY_ROOTS = st.dictionaries(NAMES, ANY_ENTRIES, min_size=1, max_size=4)

# Contents of the same size that differ by their head, their middle or their tail: with heads
# and tails of 2 bytes (small_blocks()), the funnel must read the right ones in full.
FUNNEL_CONTENTS = st.sampled_from(
    [b"", b"x", b"y", b"abcdefgh", b"abcdXfgh", b"abcdefgZ", b"Zbcdefgh", b"abcdef"]
)
FUNNEL_ENTRIES = st.recursive(FUNNEL_CONTENTS, lambda inner: directories(inner, 1), max_leaves=10)
FUNNEL_ROOTS = st.dictionaries(NAMES, FUNNEL_ENTRIES, min_size=1, max_size=4)


@contextlib.contextmanager
def small_blocks() -> Iterator[None]:
    """Heads and tails of 2 bytes, and no file larger than that read whole at once."""
    profiles = {
        kind: pydfm.devices.Profile(profile.readers, 0)
        for kind, profile in pydfm.devices.PROFILES.items()
    }
    with (
        mock.patch("pydfm.scan.PARTIAL_BLOCK", 2),
        mock.patch("pydfm.contents.PARTIAL_BLOCK", 2),
        mock.patch.dict(pydfm.devices.PROFILES, profiles),
    ):
        yield


@dataclass(frozen=True)
class Scenario:
    """Roots ``r0``, ``r1``... and optional extra roots aliasing or overlapping ``r0``."""

    roots: tuple[Mapping[str, Entry], ...]
    copy_first: bool = False
    """Add a copy of ``r0`` (more duplicated directories)."""
    alias: bool = False
    """Add ``alias``, a symlink to ``r0``, as a root."""
    overlap: bool = False
    """Add the first subdirectory of ``r0`` (if any) as a root."""


def scenarios(
    roots: st.SearchStrategy[Mapping[str, Entry]], *, alias: bool = False, overlap: bool = False
) -> st.SearchStrategy[Scenario]:
    """Scenarios made of 1 to 3 roots drawn from ``roots``."""
    return st.builds(
        Scenario,
        roots=st.lists(roots, min_size=1, max_size=3).map(tuple),
        copy_first=st.booleans(),
        alias=st.just(alias),
        overlap=st.booleans() if overlap else st.just(False),
    )


@contextlib.contextmanager
def materialized(scenario: Scenario) -> Iterator[tuple[Path, list[str]]]:
    """Write ``scenario`` in a temporary directory, yield it and the roots to analyze."""
    specs = scenario.roots + ((scenario.roots[0],) if scenario.copy_first else ())
    with tempfile.TemporaryDirectory(prefix="pydfm-oracle-") as tmp:
        base = Path(tmp)
        unreadable: list[Path] = []
        try:
            roots = []
            for i, spec in enumerate(specs):
                unreadable.extend(make_tree(base / f"r{i}", spec))
                roots.append(f"r{i}")
            if scenario.alias:
                (base / "alias").symlink_to("r0")
                roots.append("alias")
            if scenario.overlap:
                subdirs = [name for name, entry in specs[0].items() if isinstance(entry, Mapping)]
                roots.extend(f"r0/{name}" for name in subdirs[:1])
            yield base, roots
        finally:
            restore_permissions(unreadable)


def analyze_both(scenario: Scenario) -> tuple[Result, Forest]:
    """Run the analysis and the oracle on ``scenario``."""
    with materialized(scenario) as (base, roots):
        return run_analysis(base, roots), Forest(base, roots)


# EXAMPLES OF DEFECTS ##########################################################

COMMON: dict[str, Entry] = {"a": b"x", "b": b"y"}
SYMLINK_IGNORED = Scenario(({"a": {**COMMON, "c": Symlink("a")}, "b": COMMON},))  # A3
EMPTY_DIR_IS_EMPTY_FILE = Scenario(({"a": {**COMMON, "c": {}}, "b": {**COMMON, "c": b""}},))  # A5
INTERNAL_DUPLICATES = Scenario(({"a": {"b": b"x", "c": b"x", "d": b"y"}},), copy_first=True)  # B1
EXAMPLE2 = Scenario(  # B3: the EXAMPLE2 of remove_redundant_entries.
    (
        {"d": {"a": b"x", "b": b"y"}},
        {"d": {"a": b"x", "b": b"y", "c": b"xy"}},
        {"d": {"a": b"x", "b": b"y", "c": b"xy"}},
        {"d": {"a": b"x", "b": b"y"}},
    )
)
SYMLINKED_ROOT = Scenario(({"a": COMMON},), alias=True)  # A1


# PROPERTIES ###################################################################


def check_claims_are_sound(result: Result, forest: Forest) -> None:
    """Every claimed group holds distinct entries (not aliases) with the same contents."""
    for kind, groups in (("dir", result.dir_groups), ("file", result.file_groups)):
        for group in groups:
            nodes = [forest.nodes[path] for path in group]
            assert all(node.kind == kind for node in nodes), group
            assert len({node.key for node in nodes}) == 1, f"different contents: {sorted(group)}"
            assert len({node.identity for node in nodes}) == len(nodes), f"aliases: {sorted(group)}"


@given(scenarios(PLAIN_ROOTS, overlap=True))
def test_claims_are_sound(scenario: Scenario) -> None:
    result, forest = analyze_both(scenario)
    check_claims_are_sound(result, forest)


@given(scenarios(ANY_ROOTS, overlap=True))
@example(SYMLINK_IGNORED)
@example(EMPTY_DIR_IS_EMPTY_FILE)
def test_claims_are_sound_on_any_tree(scenario: Scenario) -> None:
    result, forest = analyze_both(scenario)
    check_claims_are_sound(result, forest)


@given(scenarios(PLAIN_ROOTS, alias=True))
@example(SYMLINKED_ROOT)
def test_aliases_are_never_duplicates(scenario: Scenario) -> None:
    result, forest = analyze_both(scenario)
    check_claims_are_sound(result, forest)


def check_identities(result: Result, forest: Forest) -> None:
    """Two directories have the same identity if and only if they have the same contents."""
    paths = sorted(result.dir_identities)
    for i, path1 in enumerate(paths):
        for path2 in paths[i + 1 :]:
            same_identity = result.dir_identities[path1] == result.dir_identities[path2]
            same_contents = forest.nodes[path1].key == forest.nodes[path2].key
            assert same_identity == same_contents, (path1, path2)


@given(scenarios(PLAIN_ROOTS))
def test_identity_iff_same_contents(scenario: Scenario) -> None:
    result, forest = analyze_both(scenario)
    check_identities(result, forest)


@given(scenarios(ANY_ROOTS))
@example(EMPTY_DIR_IS_EMPTY_FILE)
def test_identity_iff_same_contents_on_any_tree(scenario: Scenario) -> None:
    result, forest = analyze_both(scenario)
    check_identities(result, forest)


def reportable_classes(forest: Forest) -> Iterator[tuple[str, list[Node]]]:
    """The classes that must be reported: two positions or more, and not empty (F2)."""
    for kind in ("dir", "file"):
        for members in forest.classes(kind).values():
            if members[0].size > 0 and forest.collapsed(members) >= 2:
                yield kind, members


@given(scenarios(PLAIN_ROOTS))
@example(INTERNAL_DUPLICATES)
def test_every_duplicate_is_reported(scenario: Scenario) -> None:
    """Completeness: every class with two positions or more is reported (PLAN.md 2.3.4)."""
    result, forest = analyze_both(scenario)
    for kind, members in reportable_classes(forest):
        paths = {member.path for member in members}
        groups = result.dir_groups if kind == "dir" else result.file_groups
        assert any(group <= paths for group in groups), f"hidden: {sorted(paths)}"


@given(scenarios(PLAIN_ROOTS))
@example(EXAMPLE2)
def test_claims_are_collapsed(scenario: Scenario) -> None:
    """Minimality: one member per distinct position, and at least two (PLAN.md 2.3.4)."""
    result, forest = analyze_both(scenario)
    for kind, groups in (("dir", result.dir_groups), ("file", result.file_groups)):
        classes = forest.classes(kind)
        for group in groups:
            members = classes[forest.nodes[next(iter(group))].key]
            collapsed = forest.collapsed(members)
            assert collapsed >= 2, f"implied by its ancestors: {sorted(group)}"
            assert len(group) == collapsed, f"not collapsed: {sorted(group)}"


@given(scenarios(PLAIN_ROOTS))
@example(INTERNAL_DUPLICATES)
def test_containment_is_exact(scenario: Scenario) -> None:
    result, forest = analyze_both(scenario)
    assert result.lost_contents == forest.lost_contents()


@given(scenarios(ANY_ROOTS, alias=True, overlap=True) | scenarios(ANY_ROOTS, overlap=True))
@example(SYMLINK_IGNORED)
@example(EMPTY_DIR_IS_EMPTY_FILE)
def test_containment_is_exact_on_any_tree(scenario: Scenario) -> None:
    result, forest = analyze_both(scenario)
    assert result.lost_contents == forest.lost_contents()


def has_exact_copy(forest: Forest, node: Node) -> bool:
    """Whether another directory has the same contents as ``node`` (a group)."""
    return any(
        other.kind == "dir" and other.key == node.key and other.path != node.path
        for other in forest.unique_nodes()
    )


def check_redundant(result: Result, forest: Forest) -> None:
    """The redundant directories reported are exact (2.3.5), top-most, and none is missed."""
    lost = forest.lost_contents()
    reported = result.redundant
    for path, unique in reported.items():
        node = forest.nodes[path]
        assert not node.incomplete and node.size > 0, path
        assert not any(inside(path, other) for other in reported if other != path), path
        assert len(unique) == lost[path], f"{path}: {sorted(unique)}"
        unique_nodes = [forest.nodes[unique_path] for unique_path in unique]
        assert len({unique_node.key for unique_node in unique_nodes}) == len(unique_nodes)
        for unique_node in unique_nodes:
            assert inside(unique_node.path, path) and unique_node in forest.leaves(path)
            assert not forest.has_copy_outside(unique_node, path), unique_node.path
        assert sum(unique_node.size for unique_node in unique_nodes) * 20 <= node.size
        if not unique:
            assert not has_exact_copy(forest, node), f"an exact copy: {path}"
    for node in forest.unique_nodes():
        if node.kind != "dir" or node.incomplete or not node.size or lost[node.path]:
            continue
        ancestors = [other for other in forest.unique_nodes() if inside(node.path, other.path)]
        assert any(ancestor.path in reported for ancestor in ancestors) or any(
            has_exact_copy(forest, ancestor) for ancestor in ancestors
        ), f"redundant, not reported: {node.path}"


@given(scenarios(PLAIN_ROOTS))
@example(INTERNAL_DUPLICATES)
@example(EXAMPLE2)
def test_redundant_directories_are_exact(scenario: Scenario) -> None:
    result, forest = analyze_both(scenario)
    check_redundant(result, forest)


@given(scenarios(ANY_ROOTS, overlap=True))
def test_redundant_directories_are_exact_on_any_tree(scenario: Scenario) -> None:
    result, forest = analyze_both(scenario)
    check_redundant(result, forest)


@given(scenarios(PLAIN_ROOTS, overlap=True))
@example(EXAMPLE2)
def test_similarity_is_exact(scenario: Scenario) -> None:
    """The similar pairs are two distinct directories, neither inside the other, with other
    contents, and their similarity is the brute-force one (2.3.6)."""
    result, forest = analyze_both(scenario)
    for pair, likeness in result.likeness.items():
        path1, path2 = sorted(pair)
        node1, node2 = forest.nodes[path1], forest.nodes[path2]
        assert not inside(path1, path2) and not inside(path2, path1), pair
        assert node1.key != node2.key, f"an exact copy: {pair}"
        shared = forest.shared(path1, path2)
        assert likeness == pytest.approx(shared * 100 / (node1.size + node2.size - shared))
        assert likeness >= 50


@given(scenarios(PLAIN_ROOTS) | scenarios(ANY_ROOTS))
@example(EXAMPLE2)
@example(Scenario(({"a": b"x"}, {"a": {"a": {"a": b"", "b": b"x"}}})))  # Found with 2,000.
def test_differences_are_exact(  # pylint: disable=too-many-locals
    scenario: Scenario,
) -> None:
    """What ``compare`` says of two roots is true, and every content of one that the other
    lacks is shown."""
    if len(scenario.roots) < 2:
        scenario = Scenario((*scenario.roots, {}))
    with materialized(scenario) as (base, roots):
        analysis = analyze([base / root for root in roots[:2]])
        forest = Forest(base, roots[:2])
        nodes = [root.node for root in analysis.roots]
        if None in nodes:
            return  # An unreadable root.
        assert nodes[0] is not None and nodes[1] is not None
        comparison = compare(analysis, nodes[0], nodes[1])
    sides = ("r0", "r1")
    contents = [forest.file_contents(side) for side in sides]
    assert comparison.shared == forest.shared(*sides)
    shown: list[set[str]] = [set(), set()]
    for difference in comparison.differences:
        entries = (difference.a, difference.b)
        paths = [
            None if entry is None else os.path.join(side, entry.path)
            for side, entry in zip(sides, entries)
        ]
        if difference.change == "renamed":
            assert paths[0] is not None and paths[1] is not None
            assert (
                forest.nodes[os.path.normpath(paths[0])].key
                == forest.nodes[os.path.normpath(paths[1])].key
            )
            continue
        for number, path in enumerate(paths):
            if path is None:
                continue
            path = os.path.normpath(path)
            node = forest.nodes[path]
            if difference.change == "unknown":
                assert node.incomplete or node.kind != "dir"
                continue
            shown[number].add(path)
            for content in forest.file_contents(path):
                assert not contents[1 - number][content], f"in the other: {path}"
            if node.kind == "file" and node.size:
                assert not contents[1 - number][node.key[1]], f"in the other: {path}"  # type: ignore[index]
    for number, side in enumerate(sides):
        for node in forest.unique_nodes():
            if (
                node.kind == "file"
                and node.size
                and not node.incomplete
                and inside(node.path, side)
                and not contents[1 - number][node.key[1]]  # type: ignore[index]
            ):
                assert any(inside(node.path, path) for path in shown[number]), node.path


@given(scenarios(FUNNEL_ROOTS, overlap=True))
def test_funnel_claims_are_sound_and_complete(scenario: Scenario) -> None:
    """With partial reads: files of the same size, head and tail are told apart (soundness),
    and no duplicate is missed (completeness)."""
    with small_blocks():
        result, forest = analyze_both(scenario)
    check_claims_are_sound(result, forest)
    for kind, members in reportable_classes(forest):
        paths = {member.path for member in members}
        groups = result.dir_groups if kind == "dir" else result.file_groups
        assert any(group <= paths for group in groups), f"hidden: {sorted(paths)}"
    assert not result.partial


def assert_same_analysis(actual: Analysis, expected: Analysis) -> None:
    """The same groups, hard links, counts, issues and roots."""
    assert actual.groups == expected.groups
    assert actual.hard_links == expected.hard_links
    assert actual.stats == expected.stats
    assert sorted(actual.issues, key=repr) == sorted(expected.issues, key=repr)
    fields = ("path", "real_path", "status", "other")
    assert [tuple(getattr(root, name) for name in fields) for root in actual.roots] == [
        tuple(getattr(root, name) for name in fields) for root in expected.roots
    ]


@given(scenarios(FUNNEL_ROOTS) | scenarios(ANY_ROOTS))
def test_roots_scanned_one_by_one_are_compared_as_if_together(scenario: Scenario) -> None:
    """Each scan reads what the files of the other snapshots need (2.3.2): scanning the roots
    one at a time gives the analysis of a scan of all of them."""
    with small_blocks(), materialized(scenario) as (base, roots):
        paths = [str(base / root) for root in roots]
        expected = analyze(paths)
        with Catalog(":memory:") as catalog:
            for path in paths:
                catalog.scan([path])
            actual = catalog.analyze(paths)
    assert_same_analysis(actual, expected)


@given(scenarios(ANY_ROOTS, alias=True, overlap=True) | scenarios(ANY_ROOTS, overlap=True))
@example(SYMLINKED_ROOT)
def test_catalog_analysis_is_the_analysis_of_the_scan(scenario: Scenario) -> None:
    """What a catalog stores and loads gives the same analysis as the scan in memory."""
    with materialized(scenario) as (base, roots):
        paths = [str(base / root) for root in roots]
        expected = analyze(paths)
        with Catalog(":memory:") as catalog:
            catalog.scan(paths)
            actual = catalog.analyze(paths)
    assert actual.groups == expected.groups
    assert actual.hard_links == expected.hard_links
    assert actual.stats == expected.stats
    assert sorted(actual.issues, key=repr) == sorted(expected.issues, key=repr)
    fields = ("path", "real_path", "status", "other")
    assert [tuple(getattr(root, name) for name in fields) for root in actual.roots] == [
        tuple(getattr(root, name) for name in fields) for root in expected.roots
    ]


# IGNORED ENTRIES AND ATOMIC UNITS (PLAN.md 2.3.10) ##########################

RULE_NAMES = st.sampled_from(["a", "b", "c", "d", ".git"])
"""Names that the rules below match (``.git``: a built-in atomic unit)."""
IGNORE_RULES = ("a", "b/", "/*/c/c")
"""A name, a name of directories, and a path (``*`` matches ``/``: an entry ``c`` in a
directory ``c``, anywhere)."""
TAG = b"Signature: 8a477f597d28d172789f06886806bc55"
TAGS = st.sampled_from([None] * 6 + [TAG, TAG + b"\n# cache\n", TAG[:-1] + b"?", TAG[:-1]])
"""The ``CACHEDIR.TAG`` of a directory: none mostly, else valid (only the signature, or more)
or not (another last byte, too short)."""


def _tagged(entries: Mapping[str, Entry], tag: bytes | None) -> Mapping[str, Entry]:
    return entries if tag is None else {**entries, "CACHEDIR.TAG": tag}


def rule_directories(entries: st.SearchStrategy[Entry], min_size: int) -> st.SearchStrategy[Entry]:
    """Directories holding ``entries``, named by :data:`RULE_NAMES`, and maybe a
    ``CACHEDIR.TAG`` (:data:`TAGS`)."""
    return st.builds(
        _tagged, st.dictionaries(RULE_NAMES, entries, min_size=min_size, max_size=4), TAGS
    )


RULE_ENTRIES = st.recursive(
    st.one_of(CONTENTS, st.builds(Symlink, RULE_NAMES), st.just(Fifo()), st.just(Socket())),
    lambda inner: st.one_of(
        rule_directories(inner, 0),
        rule_directories(inner, 1),
        st.builds(Unreadable, rule_directories(inner, 0)),
    ),
    max_leaves=12,
)
RULE_ROOTS = st.dictionaries(RULE_NAMES, RULE_ENTRIES, min_size=1, max_size=4)
IGNORE_SETS = st.lists(st.sampled_from(IGNORE_RULES), min_size=1, unique=True).map(tuple)
ATOMIC_SETS = st.sampled_from([(), ("d/",)])


@dataclass(frozen=True)
class RulesScenario:
    """Roots ``r0``, ``r1``..., hard links between their files, and the rules of 2.3.10."""

    roots: tuple[Mapping[str, Entry], ...]
    ignore: tuple[str, ...] = ()
    atomic: tuple[str, ...] = ()
    """Atomic rules, added to the built-in ones."""
    links: tuple[tuple[str, str], ...] = ()
    """Hard links made once the roots are written, as ``(directory, file)`` paths relative to
    the base directory: the ``i``-th one is ``directory/e{i}``."""
    disturb: bool = False
    """Whether the ignored entries inside ignored directories change while the scan lists them:
    a file (not hard-linked, not a ``CACHEDIR.TAG``) vanishes, a directory changes the times of
    its parent."""
    cache_tags: bool = False
    """Whether the directories holding a valid ``CACHEDIR.TAG`` are ignored too."""


def _readable(path: str, entry: Entry, found_dirs: list[str], found_files: list[str]) -> None:
    """Collect the directories and the regular files at or below ``path``, outside the
    unreadable directories."""
    if isinstance(entry, bytes | str):
        found_files.append(path)
    elif isinstance(entry, Mapping):
        found_dirs.append(path)
        for name, child in entry.items():
            _readable(f"{path}/{name}", child, found_dirs, found_files)


@st.composite
def rules_scenarios(
    draw: st.DrawFn,
    ignore: st.SearchStrategy[tuple[str, ...]],
    atomic: st.SearchStrategy[tuple[str, ...]],
    cache_tags: st.SearchStrategy[bool] = st.just(False),
    roots_drawn: st.SearchStrategy[Mapping[str, Entry]] = RULE_ROOTS,
) -> RulesScenario:
    """Scenarios of 1 to 4 roots drawn from ``roots_drawn`` (the last one possibly a copy of the
    first one), with up to two hard links anywhere, under the rules drawn from ``ignore``,
    ``atomic`` and ``cache_tags``."""
    roots = tuple(draw(st.lists(roots_drawn, min_size=1, max_size=3)))
    if draw(st.booleans()):
        roots += (roots[0],)  # More duplicated directories, and identical units.
    folders: list[str] = []
    files: list[str] = []
    for number, spec in enumerate(roots):
        _readable(f"r{number}", spec, folders, files)
    links: tuple[tuple[str, str], ...] = ()
    if files:
        pairs = st.tuples(st.sampled_from(folders), st.sampled_from(files))
        links = tuple(draw(st.lists(pairs, max_size=2)))
    return RulesScenario(
        roots, draw(ignore), draw(atomic), links, draw(st.booleans()), draw(cache_tags)
    )


@contextlib.contextmanager
def materialized_rules(scenario: RulesScenario) -> Iterator[tuple[Path, list[str]]]:
    """Write ``scenario`` in a temporary directory, yield it and the roots to analyze."""
    with tempfile.TemporaryDirectory(prefix="pydfm-oracle-") as tmp:
        base = Path(tmp).resolve()  # The rules match the real paths.
        unreadable: list[Path] = []
        try:
            roots = []
            for number, spec in enumerate(scenario.roots):
                unreadable.extend(make_tree(base / f"r{number}", spec))
                roots.append(f"r{number}")
            for number, (directory, target) in enumerate(scenario.links):
                os.link(base / target, base / directory / f"e{number}")
            yield base, roots
        finally:
            restore_permissions(unreadable)


def write_without(forest: Forest, dropped: set[str], base: Path) -> list[Path]:
    """Write the entries of ``forest`` but ``dropped`` (and what is below them) in ``base``.

    Hard links stay hard links (the first path written of each inode is the file, the others
    are links to it); an unreadable directory becomes an empty unreadable directory. Return
    the directories made unreadable, deepest first (see :func:`support.restore_permissions`).
    """
    first_paths: dict[tuple[int, int], Path] = {}
    unreadable: list[Path] = []
    for node in forest.nodes.values():  # Preorder: parents first.
        if any(inside(node.path, top) for top in dropped):
            continue
        path = base / node.path
        match node.kind:
            case "dir":
                path.mkdir()
                if node.unreadable:
                    unreadable.append(path)
            case "file" if node.identity in first_paths:
                os.link(first_paths[node.identity], path)
            case "file":
                content = node.key[1]
                assert isinstance(content, bytes), node
                path.write_bytes(content)
                first_paths[node.identity] = path
            case "symlink":
                target = node.key[1]
                assert isinstance(target, bytes), node
                os.symlink(os.fsdecode(target), path)
            case "fifo":
                os.mkfifo(path)
            case "socket":
                make_socket(path)
            case _:
                raise ValueError(f"cannot write {node}")
    unreadable.reverse()  # Deepest first.
    for path in unreadable:
        path.chmod(0)
    return unreadable


@contextlib.contextmanager
def disturbing(base: Path, forest: Forest, ignored: set[str]) -> Iterator[None]:
    """Change the ignored entries inside ignored directories while the scan lists them (see
    :attr:`RulesScenario.disturb`): never anything else, nor a hard link of anything else."""

    def disturb(path: str) -> None:
        node = forest.nodes.get(os.path.relpath(path, base))
        if node is None or node.path not in ignored or node.parent not in ignored:
            return
        if node.name == "CACHEDIR.TAG":
            return  # It tells which directories are ignored.
        if node.kind == "dir":
            parent = base / node.parent
            times = os.lstat(parent)
            os.utime(parent, ns=(times.st_atime_ns, times.st_mtime_ns + 10**9))
        elif os.lstat(path).st_nlink == 1:
            os.unlink(path)

    hooks = dataclasses.replace(support.HOOKS, before_stat=disturb)
    with mock.patch.object(support, "HOOKS", hooks):
        yield


@dataclass(frozen=True)
class RulesOutcome:
    """The analysis of a :class:`RulesScenario`, and of the same trees without the entries
    that its rules ignore."""

    actual: Result
    """The analysis of the trees with the rules."""
    expected: Result
    """The analysis of the trees whose ignored entries were deleted beforehand (with the same
    atomic rules, without ignore rules)."""
    forest: Forest
    """The trees, as written (before any disturbance)."""
    pruned: Forest
    """The trees without their ignored entries."""
    ignored: set[str]
    units: set[str]


def analyze_with_rules(scenario: RulesScenario) -> RulesOutcome:
    """Analyze ``scenario`` with its rules, and without its ignored entries."""
    with materialized_rules(scenario) as (base, roots):
        forest = Forest(base, roots)
        ignored, units = forest.rules(scenario.ignore, scenario.atomic, scenario.cache_tags)
        with tempfile.TemporaryDirectory(prefix="pydfm-oracle-") as tmp:
            pruned_base = Path(tmp).resolve()
            unreadable = write_without(forest, ignored, pruned_base)
            try:  # The tags left (of roots, inside units) count for nothing.
                expected = run_analysis(pruned_base, roots, atomic=scenario.atomic)
                pruned = Forest(pruned_base, roots)
            finally:
                restore_permissions(unreadable)
        with disturbing(base, forest, ignored) if scenario.disturb else contextlib.nullcontext():
            actual = run_analysis(
                base,
                roots,
                ignore=scenario.ignore,
                atomic=scenario.atomic,
                ignore_cache_tags=scenario.cache_tags,
            )
    return RulesOutcome(actual, expected, forest, pruned, ignored, units)


def partition(identities: Mapping[str, int], paths: Sequence[str]) -> dict[str, str]:
    """The classes of ``identities`` over ``paths``: each path mapped to the first path of its
    class."""
    first: dict[int, str] = {}
    return {path: first.setdefault(identities[path], path) for path in sorted(paths)}


def check_as_if_deleted(outcome: RulesOutcome) -> None:  # pylint: disable=too-many-locals
    """Every result about the entries not ignored is that of the analysis of the same trees
    with the ignored entries deleted beforehand, the physical figures aside (sizes including
    ignored bytes, bytes freed: a directory whose deletion frees nothing on one side is left
    out of the comparison of the redundant directories)."""
    actual, expected, ignored = outcome.actual, outcome.expected, outcome.ignored
    assert actual.dir_groups == expected.dir_groups
    assert actual.file_groups == expected.file_groups
    assert actual.labels == expected.labels
    assert actual.sizes == expected.sizes
    assert actual.inside_units == expected.inside_units
    assert actual.unit_members == expected.unit_members
    assert actual.hard_links == expected.hard_links
    assert actual.likeness == expected.likeness
    folders = sorted(expected.dir_identities)
    assert {path: actual.lost_contents[path] for path in folders} == expected.lost_contents
    assert partition(actual.dir_identities, folders) == partition(expected.dir_identities, folders)

    def freeing(result: Result) -> dict[str, frozenset[str]]:
        return {
            path: unique
            for path, unique in result.redundant.items()
            if actual.freed.get(path) and expected.freed.get(path)
        }

    assert freeing(actual) == freeing(expected)
    assert [error for error in actual.errors if error.split(": ", 1)[0] not in ignored] == (
        expected.errors
    )
    assert actual.partial == expected.partial
    for path in outcome.pruned.nodes:
        assert actual.where(path) == expected.where(path), path
    for path in ignored:
        assert actual.where(path)[0] == "ignored", path
    if "r1" in outcome.pruned.nodes:
        assert actual.diff("r0", "r1") == expected.diff("r0", "r1")
    # The members of the groups holding ignored entries are labelled.
    members = actual.claimed_paths()
    holding = {member for member in members if any(inside(p, member) for p in ignored)}
    assert set(actual.ignored) == holding


IGNORED_GENERATED = RulesScenario(  # The first motivating case of 2.3.10, in miniature.
    ({"b": b"x", "c": {"a": b"xy", "b": b"y"}, "d": {"a": b"x"}}, {"b": b"x", "c": {"b": b"y"}}),
    ignore=("a",),
)
IGNORED_DIRECTORIES = RulesScenario(  # "b/" ignores the directory r0/b, not the file r2/b.
    ({"b": {"c": b"x"}, "c": b"y"}, {"c": b"y"}, {"b": b"x", "c": b"y"}), ignore=("b/",)
)
IGNORED_PATHS = RulesScenario(  # "/*/c/c": r0/c/c is ignored, r1/c is not.
    ({"c": {"c": b"x", "b": b"y"}}, {"c": {"b": b"y"}, "a": {"c": b"x"}}), ignore=("/*/c/c",)
)
IGNORED_HARD_LINK = RulesScenario(  # r1/e0 is the other link of an ignored file.
    ({"a": {"b": b"x"}, "b": b"y"}, {"b": b"y"}), ignore=("a",), links=(("r1", "r0/a/b"),)
)
IGNORED_UNREADABLE = RulesScenario(({"a": Unreadable({"b": b"x"}), "b": b"y"}, {"b": b"y"}), ("a",))
IGNORED_DISTURBED = RulesScenario(
    ({"a": {"b": b"x", "c": {"d": b"y"}}, "b": b"y"}, {"b": b"y"}), ("a",), disturb=True
)
IGNORED_INSIDE_UNIT = RulesScenario(  # The rules do not apply inside a unit.
    ({".git": {"a": b"x", "b": b"y"}}, {".git": {"b": b"y"}}), ignore=("a",)
)
IGNORED_CACHE = RulesScenario(  # r0/d is a cache (r0 a root: its tag does not count).
    ({"CACHEDIR.TAG": TAG, "d": {"CACHEDIR.TAG": TAG, "b": b"x"}}, {"CACHEDIR.TAG": TAG}),
    ignore=("a",),
    cache_tags=True,
)
IGNORED_CACHE_LINKED = RulesScenario(  # r1/e0 is the other link of the tag of a cache.
    ({"d": {"CACHEDIR.TAG": TAG + b"\n", "c": {"d": b"x"}}, "b": b"y"},),
    ignore=("b/",),
    links=(("r0", "r0/d/CACHEDIR.TAG"),),
    disturb=True,
    cache_tags=True,
)


@given(rules_scenarios(IGNORE_SETS, ATOMIC_SETS, st.booleans()))
@example(IGNORED_GENERATED)
@example(IGNORED_DIRECTORIES)
@example(IGNORED_PATHS)
@example(IGNORED_HARD_LINK)
@example(IGNORED_UNREADABLE)
@example(IGNORED_DISTURBED)
@example(IGNORED_INSIDE_UNIT)
@example(IGNORED_CACHE)
@example(IGNORED_CACHE_LINKED)
def test_ignored_entries_are_analyzed_as_if_deleted(scenario: RulesScenario) -> None:
    """The oracle property of the ignored entries (2.3.10), on trees with ignored entries
    anywhere, unreadable, changed or vanished during the scan, hard-linked to entries not
    ignored, directories holding nothing else, or cache directories (with valid tags or
    not)."""
    check_as_if_deleted(analyze_with_rules(scenario))


def check_units(result: Result, forest: Forest, units: set[str]) -> None:
    """Nothing strictly inside a unit is reported by itself, the members inside a unit and the
    members that are units are flagged, and a directory holding a unit is redundant only if
    an identical unit (relation N) exists outside it, or if the unit is listed among its
    contents found nowhere else (2.3.10), or an identical unit (one entry per content)."""

    def within(path: str) -> bool:
        return any(inside(path, unit) and path != unit for unit in units)

    members = result.claimed_paths()
    for group in result.groups:
        assert not all(map(within, group)), f"only inside units: {sorted(group)}"
    assert result.inside_units == {member for member in members if within(member)}
    assert result.unit_members == members & units
    for links in result.hard_links:
        assert not all(map(within, links)), f"only inside units: {sorted(links)}"
    for pair in result.likeness:
        assert not any(map(within, pair)), f"inside a unit: {sorted(pair)}"
    for directory, unique in result.redundant.items():
        assert directory not in units and not within(directory), directory
        assert not any(map(within, unique)), f"{directory}: {sorted(unique)}"
        for unit in units:
            if inside(unit, directory):
                layout = forest.nodes[unit].layout
                assert any(
                    forest.nodes[other].layout == layout
                    and (other in unique or not inside(other, directory))
                    for other in units
                ), f"{directory}: {unit} has no identical unit outside, nor listed"


UNITS_INSIDE = RulesScenario(  # r0/.git/a == r1/.git/a: only inside units.
    ({".git": {"a": {"a": b"x"}, "b": b"y"}}, {".git": {"a": {"a": b"x"}, "b": b"x"}})
)
UNITS_SCATTERED = RulesScenario(  # The contents of r0/a/.git exist, but no identical unit.
    ({"a": {".git": {"a": b"x", "b": b"y"}}}, {"a": b"x", "b": b"y"})
)
UNITS_TWICE = RulesScenario(  # r1 almost redundant: its two identical units are one content.
    ({"a": {"a": b"x"}}, {"a": {".git": Fifo()}, "b": {".git": Fifo(), "a": b"x"}})
)  # Found with 3,000 examples.


@given(rules_scenarios(st.just(()), ATOMIC_SETS))
@example(UNITS_INSIDE)
@example(UNITS_SCATTERED)
@example(UNITS_TWICE)
def test_atomic_units_are_reported_whole(scenario: RulesScenario) -> None:
    with materialized_rules(scenario) as (base, roots):
        result = run_analysis(base, roots, atomic=scenario.atomic)
        forest = Forest(base, roots)
    _, units = forest.rules((), scenario.atomic)
    check_units(result, forest, units)


# THE ORACLE ITSELF ##########################################################


def test_oracle_on_known_defects() -> None:
    """The oracle tells the examples of defects apart, and counts positions as 2.3.4 says."""
    _, forest = analyze_both(SYMLINK_IGNORED)
    assert forest.nodes["r0/a"].key != forest.nodes["r0/b"].key
    _, forest = analyze_both(EMPTY_DIR_IS_EMPTY_FILE)
    assert forest.nodes["r0/a"].key != forest.nodes["r0/b"].key

    _, forest = analyze_both(EXAMPLE2)
    files = forest.classes("file")
    assert forest.collapsed(files[("file", b"x")]) == 2  # One copy in D, one in E.
    assert forest.collapsed(files[("file", b"xy")]) == 1  # Implied by E == E.
    dirs = forest.classes("dir")
    assert forest.collapsed(dirs[forest.nodes["r0"].key]) == 2  # Two roots: A == H.
    assert forest.collapsed(dirs[forest.nodes["r0/d"].key]) == 1  # Implied by A == H.

    _, forest = analyze_both(INTERNAL_DUPLICATES)
    assert forest.collapsed(forest.classes("file")[("file", b"x")]) == 2
    lost = forest.lost_contents()
    assert lost["r0"] == lost["r1"] == 0  # Copies of each other.

    _, forest = analyze_both(Scenario(({"a": {"b": b"x"}, "c": b"y"}, {"d": b"x"})))
    assert forest.lost_contents() == {"r0": 1, "r0/a": 0, "r1": 0}


def test_oracle_marks_unreadable_entries_incomplete() -> None:
    if os.geteuid() == 0:
        pytest.skip("root ignores file permissions")
    scenario = Scenario(({"a": Unreadable({"b": b"x"}), "c": b"y"},))
    _, forest = analyze_both(scenario)
    assert forest.nodes["r0/a"].incomplete and forest.nodes["r0"].incomplete
    assert forest.nodes["r0"].key == ("incomplete", "r0")


def test_oracle_rules(tree: TreeBuilder) -> None:
    """The ignored entries and the atomic units according to the oracle (2.3.10)."""
    base = tree(
        {
            "r0": {
                "a": b"x",  # Matches "a".
                "b": b"y",  # A file: "b/" only matches directories.
                "c": {"c": b"x", "b": {"d": b"y"}},  # Matches "/*/c/c" and "b/": nothing else.
                "d": {},  # Empty in the first place: not ignored.
                ".git": {"a": b"x", "b": {"c": b"x"}},  # A unit: the rules do not apply inside.
                "x.git": b"gitdir: ../.git/modules/x\n",  # A unit too (a file).
            },
            "r1": {"a": b"x"},  # A root is never ignored, even holding only ignored entries.
            "r2.git": {"a": {".git": {}}},  # A root can be a unit (no unit inside a unit).
        }
    ).resolve()
    forest = Forest(base, ["r0", "r1", "r2.git"])
    ignored, units = forest.rules(IGNORE_RULES)
    assert ignored == {"r0/a", "r0/c", "r0/c/c", "r0/c/b", "r0/c/b/d", "r1/a"}
    assert units == {"r0/.git", "r0/x.git", "r2.git"}
    assert forest.rules((), ("d/",)) == (set(), {"r0/.git", "r0/x.git", "r2.git", "r0/d"})
    # Layouts: the names of the entries, recursively, not the entry's own name.
    assert forest.nodes["r0/.git/b"].layout == ("dir", (("c", ("file", b"x")),))
    assert forest.nodes["r0/.git/b"].key == ("dir", (("file", b"x"),))
    assert forest.nodes["r2.git"].layout == ("dir", (("a", ("dir", ((".git", ("dir", ())),))),))


def test_oracle_cache_tags(tree: TreeBuilder) -> None:
    """The cache directories according to the oracle (2.3.10)."""
    base = tree(
        {
            "r0": {
                "CACHEDIR.TAG": TAG,  # A root: never ignored.
                "a": {"CACHEDIR.TAG": TAG + b"\n# cache\n"},
                "b": {"CACHEDIR.TAG": TAG[:-1]},  # Too short.
                ".git": {"c": {"CACHEDIR.TAG": TAG}},  # In a unit: the rules do not apply.
                "d": {"e": {"CACHEDIR.TAG": TAG}},  # d holds only ignored entries.
            }
        }
    ).resolve()
    forest = Forest(base, ["r0"])
    assert forest.tagged() == {"r0", "r0/a", "r0/.git/c", "r0/d/e"}
    ignored, units = forest.rules(cache_tags=True)
    assert ignored == {"r0/a", "r0/a/CACHEDIR.TAG", "r0/d", "r0/d/e", "r0/d/e/CACHEDIR.TAG"}
    assert units == {"r0/.git"}
    assert forest.rules() == (set(), {"r0/.git"})


@skip_if_root
def test_oracle_writes_trees_without_ignored_entries() -> None:
    scenario = RulesScenario(
        ({"a": {"b": b"x"}, "b": b"y", "c": Unreadable({"d": b"x"})}, {"a": b"y"}),
        ignore=("a",),
        links=(("r1", "r0/a/b"), ("r0", "r0/a/b")),
    )
    with materialized_rules(scenario) as (base, roots):
        forest = Forest(base, roots)
        ignored, _ = forest.rules(scenario.ignore)
        with tempfile.TemporaryDirectory(prefix="pydfm-oracle-") as tmp:
            unreadable = write_without(forest, ignored, Path(tmp))
            try:
                pruned = Forest(Path(tmp), roots)
            finally:
                restore_permissions(unreadable)
    assert ignored == {"r0/a", "r0/a/b", "r1/a"}
    assert sorted(pruned.nodes) == ["r0", "r0/b", "r0/c", "r0/e1", "r1", "r1/e0"]
    assert pruned.nodes["r1/e0"].key == ("file", b"x")
    assert pruned.nodes["r1/e0"].identity == pruned.nodes["r0/e1"].identity  # Still links.
    assert pruned.nodes["r0/c"].unreadable
