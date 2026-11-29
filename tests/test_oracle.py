"""Oracle and property-based tests: the analysis against the brute-force oracle.

Hypothesis generates random forests that are written to disk, analyzed, and checked against
:mod:`oracle`. The properties that the current version violates are marked ``xfail``, with an
explicit ``@example`` reproducing the defect so that they fail on every run (strict xfail); the
examples of the defects fixed are kept as explicit examples.
"""

import contextlib
import os
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

import pytest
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
    make_tree,
    restore_permissions,
    run_analysis,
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
