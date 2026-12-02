"""Tests of the browsing layer (``pydfm.browse``, PLAN.md 2.10, step 5a.1) and of the progress
hooks of the loading, the analysis, the browser and the comparisons.

The figures of the entries are checked on hand-made trees (every state and flag) and against
the brute-force oracle; the pages of children in every order, the sections and their filters,
``where``, ``group_of`` and the redundant directories against brute-force answers computed
from the analysis itself.
"""

import dataclasses
import functools
import hashlib
import os
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from unittest import mock

import pytest
from conftest import TreeBuilder
from hypothesis import example, given
from hypothesis import strategies as st
from oracle import Forest, inside
from support import (
    SETTLED_NS,
    Entry,
    HardLink,
    Symlink,
    Unreadable,
    run_analysis,
    skip_if_root,
)
from test_oracle import (
    ANY_ROOTS,
    ATOMIC_SETS,
    IGNORE_SETS,
    RulesScenario,
    materialized_rules,
    rules_scenarios,
)

import pydfm.browse
import pydfm.rules
import pydfm.scan
from pydfm.browse import CHANGES, NAMES, ORDERS, PAGE, SECTIONS, Browser, Item, Page, Total
from pydfm.catalog import Catalog
from pydfm.compare import compare, similar
from pydfm.core import Copy, Group, analyze, analyze_tree, locate
from pydfm.scan import Hooks, Kind, Progress, Tree

# HELPERS ######################################################################


def browse(base: Path, roots: Sequence[str] = (".",), ignore: Sequence[str] = ()) -> Browser:
    """A browser of the analysis of ``base/root`` for each root, ``ignore`` rules (see
    ``run_analysis``)."""
    result = run_analysis(base, roots, ignore=ignore)
    assert result.analysis is not None
    return Browser(result.analysis)


def at(browser: Browser, base: Path, path: str) -> Item:
    """The item of ``base/path``."""
    entry = browser.entry_of(os.path.normpath(base.resolve() / path))
    assert entry is not None, path
    return browser.item(entry)


def figures(item: Item) -> tuple[object, ...]:
    """The kind, state and figures of ``item``: kind, state, size, files, unknown, unique,
    lost, freed, copied."""
    return (
        item.kind,
        item.state,
        item.size,
        item.files,
        item.unknown,
        item.unique,
        item.lost,
        item.freed,
        item.copied,
    )


def every_page[T](query: Callable[..., Page[T]], limit: int = 2) -> list[T]:
    """The rows of every page of ``query(offset=offset, limit=limit)``, checking their offsets
    and totals."""
    rows: list[T] = []
    offset = 0
    while True:
        page = query(offset=offset, limit=limit)
        assert page.offset == offset and len(page.rows) == min(limit, max(0, page.total - offset))
        rows.extend(page.rows)
        offset += limit
        if offset >= page.total:
            assert len(rows) == page.total
            return rows


IN_SECTION: dict[str, Callable[[Group], bool]] = {  # As the report (report._SECTIONS).
    "directories": lambda group: group.verified
    and group.kind == "directory"
    and not group.inside_duplicate,
    "files": lambda group: group.verified and group.kind == "file" and not group.inside_duplicate,
    "inside": lambda group: group.verified and group.inside_duplicate,
    "unverified": lambda group: not group.verified,
}

WITH_NAMES: dict[str, Callable[[bool], bool]] = {
    "any": lambda differ: True,
    "identical": lambda differ: not differ,
    "differ": lambda differ: differ,
}


# HAND-MADE TREES ##############################################################

TREE: dict[str, Entry] = {
    "A": {"x": b"xxxx", "y": b"yyyyyy"},
    "B": {"x": b"xxxx", "y": b"yyyyyy"},
    "C": {"empty": b"", "link": Symlink("../A"), "z": b"zz", "z2": HardLink("r/C/z")},
    "u": b"uuu",
    "D": {"w": HardLink("r/u")},  # Created after u, its target.
}
"""Copies, hard links inside a directory (C) and outside it (D), a symbolic link, an empty
file."""


def test_figures_of_a_hand_made_tree(tree: TreeBuilder) -> None:
    base = tree({"r": TREE}) / "r"
    browser = browse(base)
    expected = {  # kind, state, size, files, unknown, unique, lost, freed, copied
        ".": ("directory", "ok", 30, 9, 0, 15, 6, 25, False),
        "A": ("directory", "ok", 10, 2, 0, 0, 0, 10, True),
        "A/x": ("file", "ok", 4, 1, 0, 0, 0, 4, True),
        "B": ("directory", "ok", 10, 2, 0, 0, 0, 10, True),
        "C": ("directory", "ok", 4, 3, 0, 2, 3, 2, False),  # z with z2: 2 bytes, one inode.
        "C/empty": ("file", "empty", 0, 1, 0, 0, 1, 0, False),
        "C/link": ("symlink", "not-compared", 0, 0, 0, 0, 1, 0, False),
        "C/z": ("file", "ok", 2, 1, 0, 0, 0, 0, False),  # A hard link: the same data.
        "C/z2": ("file", "ok", 2, 1, 0, 0, 0, 0, False),
        "D": ("directory", "ok", 3, 1, 0, 0, 0, 0, False),  # Its file has a link outside.
        "D/w": ("file", "ok", 3, 1, 0, 0, 0, 0, False),
        "u": ("file", "ok", 3, 1, 0, 0, 0, 0, False),
    }
    assert {path: figures(at(browser, base, path)) for path in expected} == expected
    assert [at(browser, base, path).dup for path in (".", "A", "C", "C/empty", "u")] == [
        0.5,
        1.0,
        0.5,
        0.0,
        1.0,
    ]
    assert at(browser, base, "C/link").target == "../A"
    assert at(browser, base, ".").name == str(base.resolve())  # A root: its real path.
    assert at(browser, base, "A").name == "A"
    # The groups: A and B; the hard links: u and D/w, then C/z and C/z2.
    assert [section.name for section in browser.sections()] == list(SECTIONS)
    assert [(section.count, section.bytes) for section in browser.sections()] == [
        (1, 10),
        (0, 0),
        (0, 0),
        (0, 0),
        (2, 5),
    ]
    assert at(browser, base, "A").group == at(browser, base, "B").group == 0
    assert at(browser, base, "A/x").group is None  # Implied by the group of A and B.
    entry_x = at(browser, base, "A/x").entry
    assert browser.group_of(entry_x) == (0, at(browser, base, "A").entry)
    assert browser.group_of(at(browser, base, "A").entry) == (0, at(browser, base, "A").entry)
    assert browser.group_of(at(browser, base, "u").entry) is None
    assert browser.groups("hard-links").rows == (0, 1)
    assert browser.groups("hard-links", under=at(browser, base, "C").entry).rows == (1,)
    assert browser.groups("hard-links", min_size=3).rows == (0,)
    assert [
        (os.path.relpath(member.path, base), member.entry) for member in browser.members(0).rows
    ] == [("A", at(browser, base, "A").entry), ("B", at(browser, base, "B").entry)]
    assert not browser.analysis.redundant and browser.redundant().total == 0


def test_where_and_copies_of_a_hand_made_tree(tree: TreeBuilder) -> None:
    base = tree({"r": TREE}) / "r"
    browser = browse(base)

    def copies(path: str) -> list[tuple[str, bool, bool, int]]:
        where = browser.where(at(browser, base, path).entry)
        return [
            (os.path.relpath(copy.path, base), copy.same_data, copy.names_differ, copy.entry)
            for copy in where.copies.rows
        ]

    assert copies("A/x") == [("B/x", False, False, at(browser, base, "B/x").entry)]
    assert copies("C/z") == [("C/z2", True, True, at(browser, base, "C/z2").entry)]
    assert copies("u") == [("D/w", True, True, at(browser, base, "D/w").entry)]
    assert copies("C/empty") == [] and copies("C/link") == []
    where = browser.where(at(browser, base, "B").entry)
    assert (where.item.state, where.unverified, where.copies.total) == ("ok", 0, 1)


@skip_if_root
def test_figures_of_entries_not_known(tree: TreeBuilder) -> None:
    """An unreadable file (read because its size is shared) and an unreadable directory: their
    bytes are not known, their directory is incomplete."""
    base = tree(
        {
            "r": {
                "locked": Unreadable({"f": b"f"}),
                "ok": {"a": b"a"},
                "secret": b"s" * 10,
                "twin": b"t" * 10,
            }
        }
    )
    secret = base / "r" / "secret"
    secret.chmod(0)
    try:
        browser = browse(base / "r")
    finally:
        secret.chmod(0o600)
    base /= "r"
    assert {
        path: figures(at(browser, base, path)) for path in (".", "locked", "secret", "twin")
    } == {
        ".": ("directory", "incomplete", 21, 3, 10, 11, 4, 11, False),
        "locked": ("directory", "incomplete", 0, 0, 0, 0, 1, 0, False),
        "secret": ("file", "incomplete", 10, 1, 10, 0, 1, 0, False),
        "twin": ("file", "ok", 10, 1, 0, 10, 1, 10, False),
    }
    item = at(browser, base, "secret")
    assert (item.status, item.dup) == ("unreadable", 0.0) and item.detail
    assert at(browser, base, ".").status == "ok"
    assert [(issue.kind, os.path.relpath(issue.path, base)) for issue in browser.issues().rows] == [
        ("unreadable", "locked"),
        ("unreadable", "secret"),
    ]
    assert browser.issue_kinds() == (("unreadable", 2),)


def test_figures_of_unverified_candidates(tree: TreeBuilder) -> None:
    """A preview: the files of a shared size are never hashed, their copies are candidates."""
    base = tree({"r": {"d1": {"a": b"1234"}, "d2": {"a": b"5678"}, "c": b"123456"}}) / "r"
    with Catalog(":memory:") as catalog:
        catalog.scan([base], mode="preview")
        browser = Browser(catalog.analyze([base]))
    assert figures(at(browser, base, "d1/a")) == ("file", "unverified", 4, 1, 0, 4, 1, 4, False)
    assert figures(at(browser, base, "d1")) == ("directory", "unverified", 4, 1, 0, 4, 1, 4, False)
    assert figures(at(browser, base, "c")) == ("file", "ok", 6, 1, 0, 6, 1, 6, False)
    assert [(section.name, section.count, section.bytes) for section in browser.sections()][3] == (
        "unverified",
        1,
        4,
    )
    d1, d1_a = at(browser, base, "d1").entry, at(browser, base, "d1/a").entry
    where = browser.where(d1_a)
    assert [os.path.relpath(copy.path, base) for copy in where.copies.rows] == ["d2/a"]
    assert where.unverified == 1 == locate(browser.analysis, d1_a).unverified  # d2/a
    assert browser.where(d1).unverified == 1
    assert browser.where(at(browser, base, "c").entry).unverified == 0
    assert len(browser.analysis.groups) == 1 and browser.group_of(d1_a) == (0, d1)


def test_figures_of_ignored_entries_and_units(tree: TreeBuilder) -> None:
    base = tree(
        {
            "p1": {
                "main.py": b"print(1)",
                "__pycache__": {"main.pyc": b"bytecode"},
                ".git": {"HEAD": b"ref"},
            },
            "p2": {"main.py": b"print(1)", ".git": {"HEAD": b"ref"}},
        }
    )
    browser = browse(base, ignore=["__pycache__/"])
    expected = {  # kind, state, size, files, unknown, unique, lost, freed, copied
        ".": ("directory", "ok", 30, 5, 0, 11, 2, 30, False),  # main.py and the .git units.
        "p1": ("directory", "ok", 19, 3, 0, 0, 0, 19, True),
        "p1/__pycache__": ("directory", "ignored", 8, 1, 0, 0, 0, 8, False),
        "p1/__pycache__/main.pyc": ("file", "ignored", 8, 1, 0, 0, 0, 8, False),
        "p1/.git": ("directory", "ok", 3, 1, 0, 0, 0, 3, True),
        "p1/.git/HEAD": ("file", "ok", 3, 1, 0, 0, 0, 3, True),
    }
    assert {path: figures(at(browser, base, path)) for path in expected} == expected

    def flags(path: str) -> tuple[int, int, bool, bool, float]:
        item = at(browser, base, path)
        return item.ignored, item.ignored_bytes, item.unit, item.inside_unit, item.dup

    assert flags(".") == (1, 8, False, False, 0.5)
    assert flags("p1") == (1, 8, False, False, 1.0)  # The 8 bytes of its cache aside.
    assert flags("p1/__pycache__") == (1, 8, False, False, 0.0)
    assert flags("p1/__pycache__/main.pyc") == (0, 8, False, False, 0.0)  # Below the match.
    assert flags("p1/.git") == (0, 0, True, False, 1.0)
    assert flags("p1/.git/HEAD") == (0, 0, False, True, 1.0)
    p1 = at(browser, base, "p1").entry
    assert at(browser, base, "p1").group == 0
    assert browser.group_of(at(browser, base, "p1/__pycache__/main.pyc").entry) is None
    assert browser.group_of(at(browser, base, "p1/.git/HEAD").entry) == (0, p1)
    listing = browser.children(p1, order="size", limit=1)
    assert [row.name for row in listing.page.rows] == ["__pycache__"]  # 8 bytes, as main.py.
    assert listing.rest == Total(2, 11, 2, 0, 0, 11, 0)


def test_roots_not_mounted(tree: TreeBuilder) -> None:
    base = tree({"backup": {"P": {"x": b"xx"}}, "home": {"P": {"x": b"xx"}}}).resolve()
    hooks = Hooks(clock=lambda: time.time_ns() + SETTLED_NS)
    with Catalog(":memory:") as catalog:
        catalog.scan([base / "backup", base / "home"], hooks=hooks)
        (base / "backup").rename(base / "elsewhere")
        browser = Browser(catalog.analyze())
    assert [(Path(item.name).name, item.mounted) for item in browser.roots()] == [
        ("backup", False),
        ("home", True),
    ]
    assert not at(browser, base, "backup/P/x").mounted
    entries = [at(browser, base, name).entry for name in ("backup/P/x", "home/P", "home")]
    assert [browser.mounted(entry) for entry in entries] == [False, True, True]
    with pytest.raises(ValueError):
        browser.mounted(len(browser.analysis.tree))
    where = browser.where(at(browser, base, "home/P").entry)
    assert [(copy.path, copy.mounted) for copy in where.copies.rows] == [
        (str(base / "backup" / "P"), False)
    ]


def flat_tree(count: int) -> Tree:
    """A root holding ``count`` files of sizes 1 to 13 (many of each size), the last third of
    them copies of the first third."""
    tree = Tree()
    root = tree.append(-1, "/flat", Kind.DIRECTORY)
    for number in range(count):
        content = number % (count * 2 // 3)
        index = tree.append(root, f"f{number:04}", Kind.FILE)
        tree.size[index] = 1 + content % 13
        tree.ino[index] = index
        tree.digest[index] = content.to_bytes(32)
    tree.close(root)
    return tree


KEYS: dict[str, Callable[[Item], float]] = {
    "size": lambda item: item.size,
    "unique": lambda item: item.unique,
    "freed": lambda item: item.freed,
    "dup": lambda item: item.dup,
}


def children_pages(browser: Browser, entry: int, order: str) -> Callable[..., Page[Item]]:
    """The pages of the children of ``entry`` in the order ``order``."""

    def query(offset: int, limit: int) -> Page[Item]:
        return browser.children(entry, order=order, offset=offset, limit=limit).page

    return query


def check_pages(browser: Browser, entry: int, limit: int) -> None:
    """In every order, the pages of the children of ``entry`` list each child once, sorted as
    specified (decreasing figures, ties in the order of the tree), and the rest totals the
    children out of each page."""
    tree = browser.analysis.tree
    kids = [browser.item(kid) for kid in tree.children(entry)]
    directory = browser.item(entry)
    for order in ORDERS:
        expected = kids if order == "name" else sorted(kids, key=KEYS[order], reverse=True)
        rows = every_page(children_pages(browser, entry, order), limit)
        assert rows == expected, order
        positions = [browser.position(kid.entry, order=order) for kid in expected]
        assert positions == list(range(len(expected))), order
        for offset in range(0, len(kids), limit):
            listing = browser.children(entry, order=order, offset=offset, limit=limit)
            assert listing.directory == directory
            shown = {row.entry for row in listing.page.rows}
            others = [kid for kid in kids if kid.entry not in shown]
            assert listing.rest == Total(
                len(others),
                sum(kid.size for kid in others),
                sum(kid.files for kid in others),
                sum(kid.unknown for kid in others),
                sum(kid.unique for kid in others),
                sum(kid.freed for kid in others),
                sum(kid.ignored_bytes for kid in others),
            )


def check_roots(browser: Browser) -> None:
    """In every order, the roots are sorted as specified (decreasing figures, ties in the order
    of the tree), and the position of each is its place in that list."""
    roots = browser.roots()
    assert [item.entry for item in roots] == [
        entry
        for entry in range(len(browser.analysis.tree))
        if browser.analysis.tree.parent[entry] < 0
    ]
    for order in ORDERS:
        expected = roots if order == "name" else sorted(roots, key=KEYS[order], reverse=True)
        assert browser.roots(order=order) == tuple(expected), order
        positions = [browser.position(root.entry, order=order) for root in expected]
        assert positions == list(range(len(expected))), order


@pytest.mark.parametrize("window", [0, 7, 100, 2_000])
def test_pages_of_a_large_directory(window: int) -> None:
    """450 children, by pages of 200 (rows 1-200, 201-400, 401-450) or of 30: the same orders,
    whether the first and the last pages are selected (in the ``window``) or sorted."""
    analysis = analyze_tree(flat_tree(450))
    with mock.patch("pydfm.browse.WINDOW", window):
        check_pages(Browser(analysis), 0, PAGE)
        check_pages(Browser(analysis), 0, 30)
    browser = Browser(analysis)
    pages = [browser.children(0, order="dup", offset=offset).page for offset in (0, 200, 400)]
    assert [(len(page.rows), page.offset, page.total) for page in pages] == [
        (200, 0, 450),
        (200, 200, 450),
        (50, 400, 450),
    ]
    assert browser.children(0, offset=450).page == Page((), 450, 450)
    assert browser.children(0, offset=500).rest.count == 450
    first = browser.children(0, order="size").page.rows[0]
    assert (first.size, first.name) == (13, "f0012")  # The first of the largest ones.


def test_children_of_a_file_and_errors() -> None:
    browser = Browser(analyze_tree(flat_tree(3)))
    listing = browser.children(1)
    assert (listing.directory.entry, listing.page, listing.rest) == (
        1,
        Page((), 0, 0),
        Total(0, 0, 0, 0, 0, 0, 0),
    )
    for call in (
        lambda: browser.children(0, order="mtime"),
        lambda: browser.children(0, offset=-1),
        lambda: browser.children(4),
        lambda: browser.item(-1),
        lambda: browser.groups("links"),
        lambda: browser.groups("files", names="same"),
        lambda: browser.groups("files", under=10),
        lambda: browser.redundant(limit=-1),
        lambda: browser.roots(order="mtime"),
        lambda: browser.position(1, order="mtime"),
        lambda: browser.position(4),
        lambda: browser.copies(4),
        lambda: browser.copies(1, offset=-1),
    ):
        with pytest.raises(ValueError):
            call()


def test_paths_and_parents(tree: TreeBuilder) -> None:
    base = tree({"r": TREE, "s": {"t": b"t"}}).resolve()
    browser = browse(base, ["r", "s"])
    parent = browser.analysis.tree.parent
    for entry in range(len(browser.analysis.tree)):
        assert browser.entry_of(browser.path(entry)) == entry
        expected, holder = [], parent[entry]
        while holder >= 0:
            expected.append(holder)
            holder = parent[holder]
        assert browser.parents(entry) == tuple(reversed(expected))
    for path in (str(base / "r" / "nothing"), str(base / "rr"), str(base), "", "/"):
        assert browser.entry_of(path) is None, path
    assert [item.entry for item in browser.roots()] == [0, browser.entry_of(str(base / "s"))]


def test_similar_and_differences_kept(tree: TreeBuilder) -> None:
    files = {f"{number}.bin": bytes([65 + number]) * 1000 for number in range(8)}
    base = tree({"a": files, "b": {**files, "0.bin": b"changed", "new": b"new" * 100}}).resolve()
    analysis = analyze([base])
    browser = Browser(analysis)
    pairs = browser.similar(min_similarity=0.5, min_size=0)
    assert pairs == tuple(similar(analysis, min_similarity=0.5))
    assert browser.similar(min_similarity=0.5, min_size=0) is pairs  # Kept.
    assert browser.similar(min_similarity=0.9, min_size=0) == ()
    a, b = (browser.entry_of(str(base / name)) for name in ("a", "b"))
    assert a is not None and b is not None
    comparison = browser.compare(a, b)
    assert comparison == compare(analysis, a, b)
    assert browser.compare(a, b) is comparison
    assert [item.entry for item in (comparison.a, comparison.b)] == [a, b]
    for change in (None, *CHANGES):
        assert every_page(
            functools.partial(browser.differences, comparison, change=change), limit=1
        ) == [item for item in comparison.differences if change in (None, item.change)]
    modified = [item for item in comparison.differences if item.change == "modified"]
    assert [(item.a and item.a.entry, item.b and item.b.entry) for item in modified] == [
        (browser.entry_of(str(base / "a" / "0.bin")), browser.entry_of(str(base / "b" / "0.bin")))
    ]
    with pytest.raises(ValueError):
        browser.differences(comparison, change="moved")


def test_entries_of_the_analysis_objects(tree: TreeBuilder) -> None:
    """The entry fields lead to the paths of the objects, which compare by their paths."""
    base = (
        tree(
            {
                "r": {
                    "A": {"x": b"x" * 100, "y": b"y" * 100},
                    "B": {"x": b"x" * 100},  # Redundant: its file is in A.
                    "C": {"z": b"zz", "z2": HardLink("r/C/z")},
                    "D": {"z": b"zz"},  # C/z (and its hard link C/z2) elsewhere.
                }
            }
        )
        / "r"
    )
    browser = browse(base)
    analysis = browser.analysis
    path = browser.path
    for group in analysis.groups:
        assert all(path(member.entry) == member.path for member in group.members)
        for member in group.members:
            assert [path(entry) for entry in member.same_data_entries] == list(member.same_data)
    assert any(member.same_data for group in analysis.groups for member in group.members)
    for links in analysis.hard_links:
        assert [path(entry) for entry in links.entries] == list(links.paths)
    assert analysis.redundant
    for item in analysis.redundant:
        assert path(item.entry) == item.path
        assert all(path(unique.entry) == unique.path for unique in item.unique)
        assert all(path(witness.entry) == witness.path for witness in item.witnesses)
    member = analysis.groups[0].members[0]
    assert dataclasses.replace(member, entry=-5) == member
    ruled = browse(base, ignore=["z2"]).analysis  # C holds an ignored entry.
    assert [(item.path, ruled.tree.path(item.entry)) for item in ruled.ignored_directories] == [
        (str(base.resolve() / "C"), str(base.resolve() / "C"))
    ]


# PROPERTIES ###################################################################


def check_figures(browser: Browser, forest: Forest, base: Path) -> None:
    """The figures of every entry equal the brute-force ones of the oracle."""
    expected = forest.entry_containment()
    assert len(browser.analysis.tree) == len(forest.nodes)
    for path, node in forest.nodes.items():
        item = at(browser, base, path)
        files = sum(
            other.kind == "file" and inside(other.path, path) for other in forest.nodes.values()
        )
        assert (item.size, item.files, item.unknown) == (node.size, files, 0), path
        assert (item.lost, item.unique, item.freed) == expected[path], path


def check_sums(browser: Browser) -> None:
    """The size, files, unknown and ignored bytes of a directory are the sums of those of its
    children, its lost contents, unique and freed bytes at least their sums."""
    tree = browser.analysis.tree
    for entry in range(len(tree)):
        listing = browser.children(entry, order="name", limit=len(tree))
        rows, item = listing.page.rows, listing.directory
        assert [row.entry for row in rows] == list(tree.children(entry))
        if not rows:
            continue
        for name in ("size", "files", "unknown", "ignored_bytes"):
            assert getattr(item, name) == sum(getattr(row, name) for row in rows), (entry, name)
        for name in ("lost", "unique", "freed"):
            assert getattr(item, name) >= sum(getattr(row, name) for row in rows), (entry, name)
        assert item.ignored_bytes <= item.size and item.unknown + item.unique <= item.size


def check_items(browser: Browser) -> None:
    """The state, copied, group, redundant and unit flags of every entry, against the analysis
    (``locate``, the groups, the redundant directories, the masks)."""
    analysis = browser.analysis
    content, masks = analysis.classes.content, analysis.masks
    groups = {
        content[group.members[0].entry]: number for number, group in enumerate(analysis.groups)
    }
    redundant = {item.path: number for number, item in enumerate(analysis.redundant)}
    for entry in range(len(analysis.tree)):
        item, location = browser.item(entry), locate(analysis, entry)
        path = analysis.tree.path(entry)
        assert (item.state, item.copied) == (location.state, location.found), path
        assert item.group == groups.get(content[entry]), path
        assert item.redundant == redundant.get(path), path
        assert (item.unit, item.inside_unit) == (entry in masks.unit_set, bool(masks.inside[entry]))
        if item.state == "ignored":
            assert (item.ignored_bytes, item.unique, item.lost, item.dup) == (item.size, 0, 0, 0.0)


def copies_pages(browser: Browser, entry: int) -> Callable[..., Page[Copy]]:
    """The pages of the copies of ``entry``."""

    def query(offset: int, limit: int) -> Page[Copy]:
        return browser.where(entry, offset=offset, limit=limit).copies

    return query


def check_where(browser: Browser) -> None:
    """``where`` pages the copies of ``locate`` (every other entry of the same class, in scan
    order, as ``locate`` found them before it used the class index)."""
    analysis = browser.analysis
    content = analysis.classes.content
    for entry in range(len(analysis.tree)):
        location = locate(analysis, entry)
        expected = []
        if location.state in ("ok", "unverified"):
            expected = [
                other
                for other in range(len(analysis.tree))
                if content[other] == content[entry] and other != entry
            ]
        assert [copy.entry for copy in location.copies] == expected
        copies = every_page(copies_pages(browser, entry))
        assert [dataclasses.astuple(copy) for copy in copies] == [
            dataclasses.astuple(copy) for copy in location.copies
        ]
        query = functools.partial(browser.copies, entry)
        assert every_page(query) == copies and every_page(query, limit=PAGE) == copies
        where = browser.where(entry)
        assert (where.item.state, where.unverified) == (location.state, location.unverified)


def check_group_of(browser: Browser) -> None:
    """The group of ``group_of`` holds the contents of the entry, else of its nearest ancestor
    whose contents are in a group."""
    analysis = browser.analysis
    content, parent = analysis.classes.content, analysis.tree.parent
    groups = {
        content[group.members[0].entry]: number for number, group in enumerate(analysis.groups)
    }
    for entry in range(len(analysis.tree)):
        found = browser.group_of(entry)
        if analysis.masks.ignored[entry]:
            assert found is None
            continue
        ancestor = entry
        while ancestor >= 0 and content[ancestor] not in groups:
            ancestor = parent[ancestor]
        assert found == (None if ancestor < 0 else (groups[content[ancestor]], ancestor))
        if found is not None:
            members = analysis.groups[found[0]].members
            assert all(content[member.entry] == content[found[1]] for member in members)


def check_sections(browser: Browser) -> None:
    """The pages of each section are its groups in the order of the report, and each filter
    equals a brute-force filter over the groups (``under``: by path)."""
    analysis = browser.analysis
    tree = analysis.tree
    directories = [entry for entry in range(len(tree)) if tree.kind[entry] == Kind.DIRECTORY]
    for section in SECTIONS:
        for min_size in (0, 1, 2):
            for names in NAMES:
                for under in (None, *directories[:6]):
                    where = None if under is None else tree.path(under)
                    if section == "hard-links":
                        expected = [
                            number
                            for number, links in enumerate(analysis.hard_links)
                            if links.size >= min_size
                            and (where is None or any(inside(path, where) for path in links.paths))
                        ]
                    else:
                        expected = [
                            number
                            for number, group in enumerate(analysis.groups)
                            if IN_SECTION[section](group)
                            and group.size >= min_size
                            and WITH_NAMES[names](group.names_differ)
                            and (where is None or any(inside(m.path, where) for m in group.members))
                        ]
                    query = functools.partial(
                        browser.groups, section, min_size=min_size, names=names, under=under
                    )
                    assert every_page(query) == expected, (section, min_size, names, under)
    counts = [len(browser.groups(section).rows) for section in SECTIONS]
    assert [section.count for section in browser.sections()] == counts
    assert [section.bytes for section in browser.sections()] == [
        *(
            sum(group.recoverable for group in analysis.groups if IN_SECTION[name](group))
            for name in SECTIONS[:4]
        ),
        sum(links.size for links in analysis.hard_links),
    ]
    for under in (None, *directories):
        where = None if under is None else tree.path(under)
        assert every_page(functools.partial(browser.redundant, under=under)) == [
            number
            for number, item in enumerate(analysis.redundant)
            if where is None or inside(item.path, where)
        ]


LINKED_COPIES = RulesScenario(({"a": {"b": b"x", "c": b"y"}},), links=(("r0", "r0/a/b"),))
LINKED_ELSEWHERE = RulesScenario(
    ({"a": {"b": b"xy"}, "b": b"y"}, {"a": {"b": b"xy"}, "c": {}}), links=(("r1/c", "r0/b"),)
)


@given(rules_scenarios(st.just(()), st.just(()), roots_drawn=ANY_ROOTS), st.booleans())
@example(LINKED_COPIES, True)
@example(LINKED_ELSEWHERE, False)
def test_browser_agrees_with_the_oracle(scenario: RulesScenario, overlap: bool) -> None:
    """On any trees with hard links (and maybe the first subdirectory of ``r0`` as a root too,
    which is then not scanned again): the figures of the oracle, their sums, the pages of
    children in every order, the sections and their filters, the redundant directories,
    ``where`` and ``group_of``."""
    with materialized_rules(scenario) as (base, roots):
        if overlap:
            first = scenario.roots[0]
            roots += [f"r0/{name}" for name, entry in first.items() if isinstance(entry, Mapping)][
                :1
            ]
        result = run_analysis(base, roots)
        forest = Forest(base, roots)
    assert result.analysis is not None
    browser = Browser(result.analysis)
    check_figures(browser, forest, base)
    check_sums(browser)
    check_items(browser)
    check_roots(browser)
    for entry in range(len(browser.analysis.tree)):
        check_pages(browser, entry, 2)
    with mock.patch("pydfm.browse.WINDOW", 3):  # The tail selected, the middle sorted.
        selecting = Browser(browser.analysis)
        for entry in range(len(browser.analysis.tree)):
            check_pages(selecting, entry, 2)
    check_sections(browser)
    check_where(browser)
    check_group_of(browser)


PREVIEW_WITH_LINKS = RulesScenario(  # r1/e0 is the other link of an ignored file.
    ({"a": {"b": b"x"}, "b": b"y"}, {"b": b"y"}), ignore=("a",), links=(("r1", "r0/a/b"),)
)


@given(rules_scenarios(IGNORE_SETS, ATOMIC_SETS))
@example(PREVIEW_WITH_LINKS)
def test_browser_agrees_with_locate_on_previews(scenario: RulesScenario) -> None:
    """In previews under rules (files never hashed, their copies candidates; ignored entries,
    units, files first met in an ignored entry): ``where`` counts the files never hashed as
    ``locate`` does, and the figures add up."""
    with materialized_rules(scenario) as (base, roots):
        paths = [str(base / root) for root in roots]
        with Catalog(":memory:") as catalog:
            catalog.scan(paths, mode="preview", ignore=scenario.ignore, atomic=scenario.atomic)
            analysis = catalog.analyze(paths, ignore=scenario.ignore, atomic=scenario.atomic)
    browser = Browser(analysis)
    check_sums(browser)
    check_items(browser)
    check_where(browser)
    check_group_of(browser)


# PROGRESS #####################################################################


def check_progress(reports: Sequence[Progress], phases: Sequence[str], step: int) -> None:
    """The reports come by phases in that order, each made of passes numbered from 1, each pass
    starting at 0 and reporting at least every ``2 * step`` items, within its total if known."""
    assert [phase for phase, _ in phases_of(reports)] == list(phases)
    previous: Progress | None = None
    for report in reports:
        if previous is None or report.phase != previous.phase:
            assert (report.step, report.entries) == (1, 0), report
        elif report.step != previous.step:
            assert (report.step, report.entries) == (previous.step + 1, 0), report
        else:
            assert 0 < report.entries - previous.entries <= 2 * step, (previous, report)
        assert report.total == 0 or report.entries <= report.total, report
        previous = report


def phases_of(reports: Sequence[Progress]) -> list[tuple[str, int]]:
    """The successive phases of ``reports``, with their numbers of reports."""
    phases: list[tuple[str, int]] = []
    for report in reports:
        if phases and phases[-1][0] == report.phase:
            phases[-1] = (report.phase, phases[-1][1] + 1)
        else:
            phases.append((report.phase, 1))
    return phases


SPREAD: dict[str, Entry] = {
    f"d{number}": {"x": b"x" * number, "y": b"same", "z": {}} for number in range(12)
}
"""A tree of 49 entries, with groups, hard links aside, and empty items."""


def test_progress_of_an_analysis(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """The phases ``load`` and ``analyze`` of an analysis from a catalog, then ``browse``,
    ``similar`` and ``compare``, by passes reporting every few entries (here 3); the results
    are those computed without hooks."""
    base = tree({"r": SPREAD, "s": SPREAD}).resolve()
    monkeypatch.setattr(pydfm.scan, "PROGRESS_STEP", 3)
    monkeypatch.setattr(pydfm.browse, "PROGRESS_STEP", 3)
    monkeypatch.setattr(pydfm.rules, "_CHUNK", 3)  # The names matched together, by 3.
    reports: list[Progress] = []
    hooks = Hooks(progress=reports.append)
    with Catalog(":memory:") as catalog:
        catalog.scan([base])
        analysis = catalog.analyze([base], hooks=hooks)
        expected = catalog.analyze([base])
    check_progress(reports, ["load", "analyze"], 3)
    assert max(report.step for report in reports if report.phase == "analyze") > 10
    assert analysis.groups == expected.groups and analysis.redundant == expected.redundant
    assert reports[0].total == 0  # The entries to load are not known.
    reports.clear()
    browser = Browser(analysis, hooks=hooks)
    first, second = (browser.entry_of(str(base / name)) for name in ("r", "s"))
    assert first is not None and second is not None
    pairs = browser.similar(min_similarity=0.1, min_size=0, hooks=hooks)
    comparison = browser.compare(first, second, hooks=hooks)
    check_progress(reports, ["browse", "similar", "compare"], 3)
    assert pairs == tuple(similar(analysis, min_similarity=0.1))
    assert comparison == compare(analysis, first, second)


class Cancelled(Exception):
    """Raised by a progress callback."""


@pytest.mark.parametrize("phase", ["load", "analyze", "browse", "similar", "compare"])
def test_progress_callback_cancels(tree: TreeBuilder, phase: str) -> None:
    """A callback raising cancels the computation of its phase: the exception goes through,
    and the catalog, open read-only as the commands open it, is left as it was."""
    base = tree({"r": SPREAD, "s": SPREAD}).resolve()
    path = base.parent / f"{base.name}.sqlite"
    with Catalog(path) as catalog:
        catalog.scan([base])
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def cancel(progress: Progress) -> None:
        if progress.phase == phase:
            raise Cancelled(phase)

    hooks = Hooks(progress=cancel)
    with Catalog(path, readonly=True) as catalog, pytest.raises(Cancelled):
        analysis = catalog.analyze([base], hooks=hooks)
        browser = Browser(analysis, hooks=hooks)
        browser.similar(min_similarity=0.1, min_size=0, hooks=hooks)
        first, second = (browser.entry_of(str(base / name)) for name in ("r", "s"))
        assert first is not None and second is not None
        browser.compare(first, second, hooks=hooks)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    with Catalog(path, readonly=True) as catalog:
        assert catalog.analyze([base]).groups


def test_progress_of_where(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """In a preview, ``where`` counts the files never hashed of the sizes of an entry by one
    pass over its subtree (phase ``where``, reporting every few entries), which a callback
    raising cancels; the pages of ``copies`` count nothing."""
    base = tree({"r": SPREAD, "s": SPREAD}).resolve()
    monkeypatch.setattr(pydfm.scan, "PROGRESS_STEP", 3)
    with Catalog(":memory:") as catalog:
        catalog.scan([base / "r", base / "s"], mode="preview")
        browser = Browser(catalog.analyze())
    first = browser.entry_of(str(base / "r"))
    assert first is not None and browser.analysis.classes.unresolved
    reports: list[Progress] = []
    hooks = Hooks(progress=reports.append)
    where = browser.where(first, hooks=hooks)
    check_progress(reports, ["where"], 3)
    assert reports[0].total == browser.analysis.tree.end[first] - first
    assert where == browser.where(first)
    assert where.unverified == locate(browser.analysis, first).unverified == 23  # Those of s.
    reports.clear()
    file = browser.entry_of(str(base / "r" / "d0" / "y"))  # Candidates: the other y files.
    assert file is not None
    assert browser.copies(file) == browser.where(file).copies and browser.copies(file).total == 23
    assert not reports

    def cancel(_: Progress) -> None:
        raise Cancelled("where")

    with pytest.raises(Cancelled):
        browser.where(first, hooks=Hooks(progress=cancel))
