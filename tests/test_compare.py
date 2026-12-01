"""Tests of the similar directories and of the differences between two directories
(``pydfm.compare``) and of their reports."""

import os
from collections.abc import Mapping
from pathlib import Path

import pytest
from conftest import TreeBuilder
from support import Entry, Symlink, Unreadable, skip_if_root

from pydfm.compare import Comparison, Similar, compare, similar
from pydfm.core import Analysis, analyze
from pydfm.report import comparison_to_json, format_comparison, format_similar, similar_to_json

BIG = {f"{number}.bin": bytes([65 + number]) * 1000 for number in range(8)}
"""Eight files of 1,000 bytes."""


def pairs(analysis: Analysis, base: Path, **options: float) -> dict[frozenset[str], int]:
    """The similar pairs (relative paths) and their similarity, in percent rounded down."""
    found = similar(analysis, **options)  # type: ignore[arg-type]
    return {
        frozenset({os.path.relpath(pair.a.path, base), os.path.relpath(pair.b.path, base)}): int(
            pair.similarity * 100
        )
        for pair in found
    }


def entry(analysis: Analysis, base: Path, path: str) -> int:
    """The entry of ``base/path`` in ``analysis.tree``."""
    for index, entry_path in enumerate(analysis.tree.paths()):
        if entry_path == str(base / path):
            return index
    raise KeyError(path)


def differences(
    tree: TreeBuilder, spec_a: Mapping[str, Entry], spec_b: Mapping[str, Entry], under: str = "."
) -> Comparison:
    """The comparison of the directories ``under/a`` and ``under/b`` built from the
    specifications."""
    base = tree({under: {"a": spec_a, "b": spec_b}}) / under
    analysis = analyze([base])
    return compare(analysis, entry(analysis, base, "a"), entry(analysis, base, "b"))


def changes(comparison: Comparison) -> list[tuple[str, str | None, str | None]]:
    """The differences as (change, path in A, path in B)."""
    return [
        (item.change, item.a.path if item.a else None, item.b.path if item.b else None)
        for item in comparison.differences
    ]


# SIMILAR DIRECTORIES ##########################################################


def test_similar_pair_and_its_measures(tree: TreeBuilder) -> None:
    files = dict(list(BIG.items())[:6])
    base = tree({"a": {**files, "x": b"x" * 1000}, "b": {**files, "y": b"y" * 2000}})
    [pair] = similar(analyze([base]))
    assert (pair.a.path, pair.b.path) == (str(base / "a"), str(base / "b"))
    assert (pair.shared, pair.shared_files) == (6000, 6)
    assert (pair.a.size, pair.a.files, pair.b.size, pair.b.files) == (7000, 7, 8000, 7)
    assert pair.similarity == pytest.approx(6000 / 9000)
    assert pair.containment == pytest.approx((6000 / 7000, 6000 / 8000))
    assert pair.a.complete and pair.b.complete and pair.a.mounted


def test_threshold_size_and_limit(tree: TreeBuilder) -> None:
    files = list(BIG.items())
    base = tree(
        {
            "a": dict(files[:4]),
            "b": {**dict(files[:3]), "z": b"z" * 1000},  # 3 of 5: 60%.
            "c": {"small1": b"s1", "small2": b"s2"},
            "d": {"small1": b"s1", "small2": b"s2", "t": b"t"},
        }
    )
    analysis = analyze([base])
    assert pairs(analysis, base) == {frozenset({"a", "b"}): 60, frozenset({"c", "d"}): 80}
    assert pairs(analysis, base, min_similarity=0.7) == {frozenset({"c", "d"}): 80}
    assert pairs(analysis, base, min_size=100) == {frozenset({"a", "b"}): 60}
    assert [pair.shared for pair in similar(analysis, limit=1)] == [3000]


def test_exact_copies_and_nested_directories_are_not_pairs(tree: TreeBuilder) -> None:
    base = tree({"a": {"sub": BIG}, "b": {"sub": BIG}, "c": {**BIG, "inner": BIG}})
    analysis = analyze([base])
    found = pairs(analysis, base)
    assert frozenset({"a", "b"}) not in found  # A group.
    assert all(not any(path.startswith("c/") for path in pair) or "c" not in pair for pair in found)


def test_pairs_inside_copies_are_shown_once(tree: TreeBuilder) -> None:
    files = list(BIG.items())
    project = {"x": dict(files[:4]), "y": {**dict(files[:3]), "z": b"z" * 1000}}
    base = tree({"P": project, "Q": project})
    assert pairs(analyze([base]), base) == {frozenset({"P/x", "P/y"}): 60}


def test_pairs_inside_a_similar_pair_are_not_shown(tree: TreeBuilder) -> None:
    files = list(BIG.items())
    base = tree(
        {
            "v1": {"src": dict(files[:4]), "doc": dict(files[4:]), "old": b"o" * 1000},
            "v2": {"src": {**dict(files[:4]), "new": b"n" * 1000}, "doc": dict(files[4:])},
        }
    )
    assert pairs(analyze([base]), base) == {frozenset({"v1", "v2"}): 80}


def test_reorganized_tree_is_found_by_climbing(tree: TreeBuilder) -> None:
    files = list(BIG.items())
    base = tree(
        {
            "flat": dict(files),
            "deep": {
                "one": {"two": dict(files[:2])},
                "three": dict(files[2:5]),
                "four": dict(files[5:]),
            },
        }
    )
    assert pairs(analyze([base]), base) == {frozenset({"flat", "deep"}): 100}


def test_entries_shared_by_many_directories_give_no_candidate(tree: TreeBuilder) -> None:
    base = tree({f"d{number}": {"icon.png": b"i" * 1000} for number in range(70)})
    assert not similar(analyze([base]))  # 70 directories share it: no pair from it.
    small = tree({f"e{number}": {"icon.png": b"j" * 1000} for number in range(3)})
    assert len(similar(analyze([small / f"e{number}" for number in range(3)]))) == 0  # Roots.


@skip_if_root
def test_incomplete_directory_is_compared_on_its_known_part(tree: TreeBuilder) -> None:
    base = tree({"a": {**BIG, "secret": Unreadable({"s": b"s"})}, "b": BIG})
    [pair] = similar(analyze([base]))
    assert (pair.a.complete, pair.b.complete) == (False, True)
    assert pair.similarity == 1.0
    text = format_similar(analyze([base]), [pair], min_similarity=0.5, total=1)
    assert "incomplete: only its known part is compared" in text


def test_similar_reports(tree: TreeBuilder) -> None:
    files = dict(list(BIG.items())[:3])
    base = tree({"a": {**files, "x": b"x" * 1000}, "b": files})
    analysis = analyze([base])
    found = similar(analysis)
    assert format_similar(analysis, found, min_similarity=0.5, total=1).split("\n")[2:] == [
        "Rules: ignoring nothing; atomic units: '*.git', '.hg', '.svn', '.bzr'.",
        "",
        "*** 1 PAIR OF SIMILAR DIRECTORIES (AT LEAST 50% ALIKE), BY BYTES IN COMMON ***",
        "",
        "Alike: the bytes of the files in common over the bytes of either directory (names and "
        "organization ignored). See what differs with: pydfm diff DIR_A DIR_B.",
        "",
        "75% alike, 2.9 KiB in common (3 files):",
        f"  {base}/a: 3.9 KiB (4 files), 75% in the other",
        f"  {base}/b: 2.9 KiB (3 files), 100% in the other",
        "",
    ]
    data = similar_to_json(analysis, found, min_similarity=0.5, total=1)
    [pair] = data["pairs"]
    assert (pair["a"]["path"], pair["shared"], pair["similarity"]) == (str(base / "a"), 3000, 0.75)
    assert pair["containment"] == [0.75, 1.0]
    assert format_similar(analysis, [], min_similarity=0.9, total=0).endswith(
        "*** NO SIMILAR DIRECTORIES (AT LEAST 90% ALIKE) ***\n"
    )


def test_unverified_files_are_never_shared(tree: TreeBuilder) -> None:
    base = tree({"a": BIG, "b": {**BIG, "x": b"x"}})
    analysis = analyze([base], mode="preview")  # Nothing read: same sizes and names only.
    assert not similar(analysis)


# DIFFERENCES ##################################################################


def test_identical_directories(tree: TreeBuilder) -> None:
    spec: dict[str, Entry] = {"x": b"x", "sub": {"y": b"y", "e": b""}, "link": Symlink("x")}
    comparison = differences(tree, spec, spec)
    assert not comparison.differences and not comparison.partial
    assert (comparison.identical, comparison.identical_files) == (2, 3)
    assert (comparison.shared, comparison.similarity) == (2, 1.0)
    assert format_comparison(comparison).endswith("\nNo difference: the same contents and names.\n")


def test_renamed_modified_and_only_in_one(tree: TreeBuilder) -> None:
    comparison = differences(
        tree,
        {"same": b"same", "old": b"moved", "notes": b"v1", "gone": {"g1": b"g1", "g2": b"g2"}},
        {"same": b"same", "sub": {"new": b"moved"}, "notes": b"v2!", "added": b"added"},
    )
    assert changes(comparison) == [
        ("only-b", None, "added"),
        ("only-a", "gone", None),
        ("modified", "notes", "notes"),
        ("renamed", "old", "sub/new"),
    ]
    assert (comparison.identical, comparison.identical_files) == (4, 1)
    assert format_comparison(comparison).split("\n")[2:] == [
        "In common: 9 B (2 files), 60% of A and 52% of B (39% alike); identical at the same "
        "paths: 4 B (1 file).",
        "",
        "+  added (5 B)",
        "-  gone/ (directory: 4 B, 2 files)",
        "M  notes (2 B in A, 3 B in B)",
        "R  old -> sub/new (5 B)",
        "",
        "R: the same contents at another path (renamed, moved or another copy), M: the same path "
        "with other contents, -: only in A, +: only in B, ?: contents not known.",
        "",
    ]
    data = comparison_to_json(comparison)
    assert data["differences"][3] == {
        "change": "renamed",
        "a": {"path": "old", "kind": "file", "size": 5, "files": 1},
        "b": {"path": "sub/new", "kind": "file", "size": 5, "files": 1},
        "names_differ": False,
        "detail": "",
    }
    assert (data["shared"], data["identical_files"], data["partial"]) == (9, 1, False)


def test_renamed_directory_and_names_inside(tree: TreeBuilder) -> None:
    comparison = differences(
        tree,
        {"photos": {"1.jpg": b"one", "2.jpg": b"two"}, "keep": b"k"},
        {"pictures": {"one.jpg": b"one", "2.jpg": b"two"}, "keep": b"k"},
    )
    [difference] = comparison.differences
    assert (difference.change, difference.a, difference.b) == (
        "renamed",
        difference.a,
        difference.b,
    )
    assert difference.a is not None and difference.b is not None
    assert (difference.a.path, difference.b.path, difference.names_differ) == (
        "photos",
        "pictures",
        True,
    )
    assert "R  photos -> pictures/ (directory: 6 B, 2 files), names inside differ" in (
        format_comparison(comparison)
    )


def test_same_directory_with_other_names_inside(tree: TreeBuilder) -> None:
    comparison = differences(
        tree,
        {"d": {"1.jpg": b"one", "2.jpg": b"two"}},
        {"d": {"one.jpg": b"one", "2.jpg": b"two"}},
    )
    assert changes(comparison) == [("renamed", "d/1.jpg", "d/one.jpg")]
    assert comparison.identical_files == 1


def test_extra_copies_are_renamed(tree: TreeBuilder) -> None:
    comparison = differences(tree, {"x": b"data", "copy": b"data"}, {"x": b"data"}, "1")
    assert changes(comparison) == [("renamed", "copy", "x")]
    comparison = differences(tree, {"x": b"data"}, {"x": b"data", "y": b"data"}, "2")
    assert changes(comparison) == [("renamed", "x", "y")]


def test_kinds_and_empty_items(tree: TreeBuilder) -> None:
    comparison = differences(
        tree,
        {"link": Symlink("x"), "thing": b"t", "empty": b"", "e": {}},
        {"link": Symlink("y"), "thing": {"t": b"t"}, "other empty": b"", "e": {}},
    )
    assert changes(comparison) == [
        ("only-a", "empty", None),
        ("modified", "link", "link"),
        ("only-b", None, "other empty"),
        ("renamed", "thing", "thing/t"),
    ]
    assert "M  link (symbolic link" not in format_comparison(comparison)


@skip_if_root
def test_unknown_contents(tree: TreeBuilder) -> None:
    comparison = differences(tree, {**BIG, "secret": Unreadable({"s": b"s"})}, BIG)
    assert changes(comparison) == [("unknown", "secret", None)]
    assert comparison.partial and not comparison.a.complete
    [difference] = comparison.differences
    assert difference.detail  # Permission denied.
    assert f"?  secret (in A: {difference.detail})" in format_comparison(comparison)


def test_unverified_files_are_unknown(tree: TreeBuilder, tmp_path: Path) -> None:
    tree({"a": {"x": b"1" * 10, "y": b"y"}, "b": {"x": b"2" * 10}})
    analysis = analyze([tmp_path], mode="preview")
    comparison = compare(analysis, entry(analysis, tmp_path, "a"), entry(analysis, tmp_path, "b"))
    assert changes(comparison) == [
        ("unknown", "x", None),
        ("unknown", None, "x"),
        ("only-a", "y", None),
    ]
    assert comparison.differences[0].detail == "never hashed"


def test_overlapping_directories(tree: TreeBuilder, tmp_path: Path) -> None:
    tree({"a": {"b": {"x": b"x"}}})
    analysis = analyze([tmp_path])
    with pytest.raises(ValueError, match="overlap"):
        compare(analysis, entry(analysis, tmp_path, "a"), entry(analysis, tmp_path, "a/b"))
    with pytest.raises(ValueError, match="overlap"):
        compare(analysis, entry(analysis, tmp_path, "a/b"), entry(analysis, tmp_path, "a"))


def test_similar_and_compare_agree(tree: TreeBuilder) -> None:
    files = dict(list(BIG.items())[:5])
    base = tree({"a": {**files, "u": b"u" * 500}, "b": {"sub": files}})
    analysis = analyze([base])
    found: list[Similar] = similar(analysis)
    [pair] = found
    comparison = compare(analysis, entry(analysis, base, "a"), entry(analysis, base, "b"))
    assert (comparison.shared, comparison.similarity) == (pair.shared, pair.similarity)
