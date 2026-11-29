"""Tests of the analysis (``pydfm.core``) and of its reports (``pydfm.report``)."""

import dataclasses
import json
import os
from pathlib import Path

import pytest
from conftest import TreeBuilder
from support import Entry, HardLink, Symlink, Unreadable, run_analysis, skip_if_root

from pydfm.contents import read_contents
from pydfm.core import Analysis, analyze, analyze_tree
from pydfm.report import format_size, format_text, quote, to_json
from pydfm.scan import scan


def relative(analysis: Analysis, base: Path) -> list[tuple[str, list[str]]]:
    """The groups of ``analysis`` as (kind, member paths relative to ``base``)."""
    return [
        (group.kind, [os.path.relpath(member.path, base) for member in group.members])
        for group in analysis.groups
    ]


# HARD LINKS ###################################################################


def test_hard_linked_copy_of_a_tree(tree: TreeBuilder) -> None:
    base = tree({"snap": {"x": b"x", "sub": {"y": b"y"}, "empty": b"", "link": Symlink("x")}})
    tree(
        {
            "copy": {
                "x": HardLink("snap/x"),
                "sub": {"y": HardLink("snap/sub/y")},
                "empty": b"",
                "link": Symlink("x"),
            }
        }
    )
    analysis = analyze([base])
    assert not analysis.groups
    assert [(links.kind, links.paths) for links in analysis.hard_links] == [
        ("directory", (str(base / "copy"), str(base / "snap")))
    ]


def test_hard_link_of_a_duplicated_file(tree: TreeBuilder) -> None:
    base = tree({"a": {"f": b"data", "o": b"a"}, "b": {"f": b"data"}})
    tree({"c": {"g": HardLink("a/f"), "z": b"z"}})
    analysis = analyze([base])
    [group] = analysis.groups
    assert [member.path for member in group.members] == [str(base / "a/f"), str(base / "b/f")]
    assert group.members[0].same_data == (str(base / "c/g"),)
    assert group.names_differ  # f and g.
    assert [links.paths for links in analysis.hard_links] == [
        (str(base / "a/f"), str(base / "c/g"))
    ]


def test_partly_hard_linked_copy_is_a_duplicate(tree: TreeBuilder) -> None:
    base = tree({"P": {"x": b"x", "y": b"y"}})
    tree({"Q": {"x": HardLink("P/x"), "y": b"y"}})
    analysis = analyze([base])
    assert relative(analysis, base) == [("directory", ["P", "Q"])]


# GROUPS #######################################################################


def test_sections_and_labels(tree: TreeBuilder) -> None:
    project: dict[str, Entry] = {"f": b"ff", "g": b"ff", "sub1": {"h": b"h"}, "sub2": {"h": b"h"}}
    base = tree({"P": project, "Q": project, "R": {"f": b"ff", "o": b"o"}})
    analysis = analyze([base])
    assert relative(analysis, base) == [
        ("directory", ["P", "Q"]),
        ("file", ["P/f", "P/g", "R/f"]),  # Not all inside P == Q: a top-level group.
        ("directory", ["P/sub1", "P/sub2"]),
    ]
    assert [group.inside_duplicate for group in analysis.groups] == [False, False, True]
    assert [group.implied_copies for group in analysis.groups] == [0, 2, 2]
    assert [group.names_differ for group in analysis.groups] == [False, True, False]
    assert [group.recoverable for group in analysis.groups] == [6, 4, 1]


def test_names_differ_inside_directories(tree: TreeBuilder) -> None:
    base = tree({"A": {"sub": {"x": b"x"}}, "B": {"other": {"x": b"x"}}})
    [group] = analyze([base]).groups
    assert group.names_differ
    assert not group.inside_duplicate


def test_root_members(tree: TreeBuilder) -> None:
    """Roots have positions of their own (B1): R3 == R1/sub == R2/sub."""
    sub = {"s1": b"s1", "s2": b"s2"}
    base = tree({"R1": {"sub": sub, "r": b"r"}, "R2": {"sub": sub, "r": b"r"}, "R3": sub})
    analysis = analyze([base / "R1", base / "R2", base / "R3"])
    assert relative(analysis, base) == [
        ("directory", ["R1", "R2"]),
        ("directory", ["R1/sub", "R3"]),
    ]


def test_empty_items(tree: TreeBuilder) -> None:
    base = tree(
        {
            "a": {".keep": b"", "build": {"cache": {}}, "x": b"x"},
            "b": {".keep": b"", "build": {"cache": {}, "e": b""}, "y": b"y"},
        }
    )
    analysis = analyze([base])
    assert not analysis.groups
    assert (analysis.stats.empty_files, analysis.stats.empty_directories) == (2, 2)
    assert "2 empty files and 2 empty directories" in format_text(analysis)


def test_symlinks_only_directories_are_duplicates(tree: TreeBuilder) -> None:
    base = tree({"A": {"l": Symlink("target")}, "B": {"m": Symlink("target")}})
    assert relative(analyze([base]), base) == [("directory", ["A", "B"])]


def test_report_is_deterministic(tree: TreeBuilder) -> None:
    spec: dict[str, Entry] = {f"d{i}": {"x": b"x", "y": f"{i % 3}"} for i in range(9)}
    base = tree(spec)
    first = run_analysis(base, ["."]).report
    assert all(run_analysis(base, ["."]).report == first for _ in range(3))


# CONTAINMENT ##################################################################


def redundant(analysis: Analysis, base: Path) -> dict[str, list[str]]:
    """The redundant directories, with their contents found nowhere else (relative paths)."""
    return {
        os.path.relpath(item.path, base): [os.path.relpath(u.path, base) for u in item.unique]
        for item in analysis.redundant
    }


def test_contents_scattered_elsewhere(tree: TreeBuilder) -> None:
    base = tree(
        {
            "photos": {"a.jpg": b"a" * 600, "b.jpg": b"b" * 400},
            "backup": {
                "2019": {"a.jpg": b"a" * 600, "x": b"x"},
                "2020": {"b.jpg": b"b" * 400, "y": b"y"},
            },
        }
    )
    analysis = analyze([base])
    assert redundant(analysis, base) == {"photos": [], "backup": ["backup/2019/x", "backup/2020/y"]}
    item = analysis.redundant[0]
    assert (item.size, item.files, item.freed, item.fully) == (1000, 2, 1000, True)
    assert [(os.path.relpath(w.path, base), w.bytes) for w in item.witnesses] == [
        ("backup/2019", 600),
        ("backup/2020", 400),
    ]
    assert "\n".join(
        [
            f"{base}/photos: 1000 B (2 files), all elsewhere:",
            f"  copies in {base}/backup/2019: 60% of its bytes",
            f"  copies in {base}/backup/2020: 40% of its bytes",
        ]
    ) in format_text(analysis)
    assert analysis.found  # The files are duplicates.


def test_exact_copies_are_groups(tree: TreeBuilder) -> None:
    base = tree(
        {"P": {"x": b"x" * 10, "sub": {"y": b"y"}}, "Q": {"x": b"x" * 10, "sub": {"y": b"y"}}}
    )
    analysis = analyze([base])
    assert not analysis.redundant
    assert analysis.containment.lost[0] == 2  # The root holds every copy of x and y.


def test_mutual_witnesses(tree: TreeBuilder) -> None:
    base = tree(
        {"A": {"x": b"x", "y": b"y"}, "B": {"y": b"y", "z": b"z"}, "C": {"x": b"x", "z": b"z"}}
    )
    analysis = analyze([base])
    assert redundant(analysis, base) == {"A": [], "B": [], "C": []}
    witnesses = {
        os.path.relpath(item.path, base): {os.path.relpath(w.path, base) for w in item.witnesses}
        for item in analysis.redundant
    }
    assert witnesses == {"A": {"B", "C"}, "B": {"A", "C"}, "C": {"A", "B"}}
    assert "deleting several of them can lose data" in format_text(analysis)


def test_almost_redundant_directory(tree: TreeBuilder) -> None:
    unique: dict[str, Entry] = {f"note{number:02}.txt": b"n" * (number + 1) for number in range(12)}
    base = tree(
        {
            "work": {"video.mkv": b"v" * 100_000, "notes": unique, "link": Symlink("nowhere")},
            "archive": {"video.mkv": b"v" * 100_000},
        }
    )
    analysis = analyze([base])
    found = redundant(analysis, base)
    assert found["work"][:3] == [
        "work/notes/note11.txt",
        "work/notes/note10.txt",
        "work/notes/note09.txt",
    ]
    assert sorted(found["work"]) == sorted(
        ["work/link", *(f"work/notes/{name}" for name in unique)]
    )
    [item] = [item for item in analysis.redundant if not item.fully]
    assert item.unique_bytes == sum(range(1, 13))
    text = format_text(analysis)
    assert f"{base}/work: 97.7 KiB (13 files), 13 contents (78 B) found nowhere else:" in text
    assert f"  only here: {base}/work/notes/note11.txt (12 B)" in text
    assert "  + 3 more found nowhere else" in text
    assert f"  copies in {base}/archive: 99% of its bytes" in text


def test_not_redundant_enough(tree: TreeBuilder) -> None:
    base = tree({"a": {"big": b"b" * 900, "own": b"o" * 100}, "b": {"big": b"b" * 900}})
    assert redundant(analyze([base]), base) == {"b": []}  # a: 90% only.


def test_hard_links_elsewhere_free_nothing(tree: TreeBuilder) -> None:
    base = tree({"orig": {"x": b"x" * 100}, "other": {"y": b"y" * 50, "o": b"o"}})
    tree({"snap": {"x": HardLink("orig/x"), "y": b"y" * 50}})
    analysis = analyze([base])
    items = {os.path.relpath(item.path, base): item for item in analysis.redundant}
    assert (items["snap"].size, items["snap"].freed) == (150, 50)
    assert "deleting it frees 50 B only (some of its files have hard links elsewhere)" in (
        format_text(analysis)
    )
    tree({"links": {"x": HardLink("orig/x")}})
    assert "links" not in redundant(analyze([base]), base)  # Frees nothing.


@skip_if_root
def test_incomplete_directories_are_never_redundant(tree: TreeBuilder) -> None:
    base = tree({"a": {"x": b"x" * 10, "secret": Unreadable({"s": b"s"}), "sub": {"y": b"y"}}})
    tree({"b": {"x": b"x" * 10, "y": b"y"}})
    analysis = analyze([base])
    assert redundant(analysis, base) == {"a/sub": [], "b": []}  # Never a, nor its copies.


def test_unverified_directories_are_never_redundant(tree: TreeBuilder) -> None:
    base = tree({"a": {"x": b"x" * 10}, "b": {"x": b"x" * 10}, "c": {"x": b"x" * 10, "y": b"y"}})
    analysis = analyze([base], mode="preview")
    assert not analysis.redundant


def test_witness_not_mounted(tree: TreeBuilder) -> None:
    base = tree({"r1": {"x": b"x" * 10, "v": b"v"}, "r2": {"d": {"x": b"x" * 10}, "o": b"o"}})
    scanned = scan([base / "r1", base / "r2"])
    read_contents(scanned)
    scanned.roots[0] = dataclasses.replace(scanned.roots[0], mounted=False)
    analysis = analyze_tree(scanned)
    assert len(analysis.redundant) == 1
    item = analysis.redundant[0]
    assert item.path == str(base / "r2/d")
    assert [(w.path, w.mounted) for w in item.witnesses] == [(str(base / "r1"), False)]
    assert f"copies in {base}/r1 (not mounted at this path now): 100% of its bytes" in (
        format_text(analysis)
    )


def test_redundant_in_json_and_min_size(tree: TreeBuilder) -> None:
    base = tree(
        {
            "a": {"x": b"x" * 10, "y": b"y" * 5},
            "b": {"x": b"x" * 10},
            "c": {"y": b"y" * 5, "z": b"z"},
        }
    )
    analysis = analyze([base])
    data = to_json(analysis)
    assert [(os.path.relpath(item["path"], base), item["fully"]) for item in data["redundant"]] == [
        ("a", True),
        ("b", True),
    ]
    assert data["redundant"][0]["witnesses"][0] == {
        "path": str(base / "b"),
        "bytes": 10,
        "mounted": True,
    }
    assert data["redundant"][0]["unique"] == [] and data["redundant"][0]["freed"] == 15
    assert [item.path for item in analysis.with_min_size(11).redundant] == [str(base / "a")]


# REPORTS ######################################################################


@pytest.mark.parametrize(
    "text, quoted",
    [
        ("plain/path é 汉字", "plain/path é 汉字"),
        ("a\nb", "a\\nb"),
        ("back\\slash", "back\\\\slash"),
        ("tab\there", "tab\\there"),
        ("esc\x1b[31m", "esc\\x1b[31m"),
        ("zero\u200bwidth", "zero\\u200bwidth"),
        (os.fsdecode(b"caf\xe9"), "caf\\xe9"),
    ],
)
def test_quote(text: str, quoted: str) -> None:
    assert quote(text) == quoted


@pytest.mark.parametrize(
    "size, text",
    [(0, "0 B"), (1023, "1023 B"), (1024, "1.0 KiB"), (1536, "1.5 KiB"), (5 * 2**40, "5.0 TiB")],
)
def test_format_size(size: int, text: str) -> None:
    assert format_size(size) == text


def test_json_with_undecodable_names(tmp_path: Path) -> None:
    for directory in ("a", "b"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / os.fsdecode(b"caf\xe9")).write_bytes(b"same")
        (tmp_path / directory / "own").write_text(directory)
    data = json.dumps(to_json(analyze([tmp_path])), ensure_ascii=True)
    assert data.isascii()
    [group] = json.loads(data)["groups"]
    assert os.fsencode(group["members"][0]["path"]) == os.fsencode(tmp_path) + b"/a/caf\xe9"
