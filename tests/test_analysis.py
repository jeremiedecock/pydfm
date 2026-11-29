"""Tests of the analysis (``pydfm.core``) and of its reports (``pydfm.report``)."""

import json
import os
from pathlib import Path

import pytest
from conftest import TreeBuilder
from support import Entry, HardLink, Symlink, run_analysis

from pydfm.core import Analysis, analyze
from pydfm.report import format_size, format_text, quote, to_json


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
