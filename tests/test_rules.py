"""Ignored entries and atomic units (PLAN.md 2.3.10, phase 4b): the two motivating cases as
regression tests, the rules, the scans skipping the reads of the ignored files, and the
analyses with other rules than their scans, through :class:`support.Result`.

The oracle properties are in ``test_oracle.py``; the command line and the reports of the rules
in ``test_cli.py``.
"""

import fnmatch
import os
import time
from collections.abc import Mapping
from unittest import mock

import pytest
from conftest import TreeBuilder
from hypothesis import given
from hypothesis import strategies as st
from support import (
    SETTLED_NS,
    Entry,
    HardLink,
    Unreadable,
    before_read,
    before_stat,
    record_content_reads,
    run_analysis,
)

from pydfm.catalog import Catalog, _IgnoredFiles
from pydfm.core import analyze
from pydfm.report import format_text
from pydfm.rules import IgnoredTotal, Masks, Rules
from pydfm.scan import Hooks, Kind, Tree


def settled() -> int:
    """A clock for which the files just written are not racy (see support.SETTLED_NS)."""
    return time.time_ns() + SETTLED_NS


def merged(*specs: Mapping[str, Entry]) -> dict[str, Entry]:
    """The union of directory specifications, their common directories merged recursively."""
    result: dict[str, Entry] = {}
    for spec in specs:
        for name, entry in spec.items():
            previous = result.get(name)
            if isinstance(previous, Mapping) and isinstance(entry, Mapping):
                result[name] = merged(previous, entry)
            else:
                result[name] = entry
    return result


def size_of(entry: Entry) -> int:
    """The bytes of the regular files of ``entry``."""
    if isinstance(entry, bytes):
        return len(entry)
    if isinstance(entry, str):
        return len(entry.encode())
    if isinstance(entry, Mapping):
        return sum(size_of(child) for child in entry.values())
    return 0


# IGNORED ENTRIES ##############################################################

RECOMMENDED = ["__pycache__/", "*.py[co]", ".mypy_cache/", ".pytest_cache/", ".ruff_cache/"]
"""The Python caches of the recommended list (2.3.10)."""

PROJECT: dict[str, Entry] = {
    "README.md": "# Project\n\nA small Python project.\n",
    "pkg": {"__init__.py": "", "core.py": "def answer() -> int:\n    return 42\n"},
    "tests": {
        "test_core.py": (
            "from pkg.core import answer\n\n\ndef test_answer() -> None:\n"
            "    assert answer() == 42\n"
        ),
    },
}
CACHEDIR_TAG = (
    "Signature: 8a477f597d28d172789f06886806bc55\n# This file is a cache directory tag.\n"
)
PYC = b"\xf3\r\r\n" + bytes(12)
PKG_PYCACHE: dict[str, Entry] = {
    "__init__.cpython-313.pyc": PYC + b"init",
    "core.cpython-313.pyc": PYC + b"core" * 20,
}
TESTS_PYCACHE: dict[str, Entry] = {"test_core.cpython-313-pytest-8.3.5.pyc": PYC + b"test" * 30}
OLD_PYCACHE: dict[str, Entry] = {"gone.cpython-313.pyc": PYC + b"gone"}
LEGACY_PYC = b"\x03\xf3\r\n" + bytes(40)
MYPY_CACHE: dict[str, Entry] = {
    "CACHEDIR.TAG": CACHEDIR_TAG,
    ".gitignore": "*\n",
    "3.13": {"pkg": {"core.meta.json": '{"mtime": 1}', "core.data.json": '{".class": "MypyFile"}'}},
}
PYTEST_CACHE: dict[str, Entry] = {
    "CACHEDIR.TAG": CACHEDIR_TAG,
    ".gitignore": "*\n",
    "README.md": "# pytest cache directory #\n",
    "v": {"cache": {"nodeids": '["tests/test_core.py::test_answer"]'}},
}
GENERATED: dict[str, Entry] = {
    "pkg": {"__pycache__": PKG_PYCACHE, "core.pyc": LEGACY_PYC},  # core.pyc: from Python 2.
    "tests": {"__pycache__": TESTS_PYCACHE},
    "old_pkg": {"__pycache__": OLD_PYCACHE},  # A package left after a branch switch.
    ".mypy_cache": MYPY_CACHE,
    ".pytest_cache": PYTEST_CACHE,
}
"""What Python, mypy and pytest add to :data:`PROJECT`."""


def test_generated_files_are_ignored(tree: TreeBuilder) -> None:
    """The first motivating case of 2.3.10: two copies of a project, one of them also holding
    what Python, mypy and pytest generate, are one group with the rules, its member labelled
    with the ignored entries that it holds; the totals of each rule are given."""
    base = tree({"c1": PROJECT, "c2": merged(PROJECT, GENERATED)})
    assert not run_analysis(base, ["c1", "c2"]).claimed("c1", "c2")  # Without the rules.
    result = run_analysis(base, ["c1", "c2"], ignore=RECOMMENDED)
    group = frozenset({"c1", "c2"})
    assert result.dir_groups == [group]
    assert not result.file_groups
    assert result.labels[group] == {"names-identical"}
    assert result.sizes[group] == size_of(PROJECT)  # The compared contents only.
    # pkg/__pycache__, pkg/core.pyc, tests/__pycache__, old_pkg/__pycache__ and the two caches.
    assert result.ignored == {"c2": (6, size_of(GENERATED))}
    pycache = size_of(PKG_PYCACHE) + size_of(TESTS_PYCACHE) + size_of(OLD_PYCACHE)
    assert result.ignored_totals == {
        "__pycache__/": (3, pycache),
        "*.py[co]": (1, len(LEGACY_PYC)),  # The .pyc files of __pycache__/ are counted there.
        ".mypy_cache/": (1, size_of(MYPY_CACHE)),
        ".pytest_cache/": (1, size_of(PYTEST_CACHE)),
        ".ruff_cache/": (0, 0),
    }
    assert not result.errors
    assert not result.partial
    assert not result.redundant
    assert result.diff("c1", "c2") == (size_of(PROJECT), [])  # Counted, not listed.
    assert result.where("c2/pkg") == ("ok", frozenset({("c1/pkg", False, False)}), 0)
    assert result.where("c2/pkg/__pycache__")[0] == "ignored"
    assert result.where("c2/old_pkg")[0] == "ignored"  # Holding nothing else.


def test_directory_patterns_match_directories_only(tree: TreeBuilder) -> None:
    base = tree(
        {
            "c1": merged(PROJECT, {"build": {"lib": {"core.py": "compiled\n"}}}),
            "c2": merged(PROJECT, {"build": "#!/bin/sh\nexec make\n"}),  # A script.
            "c3": PROJECT,
        }
    )
    result = run_analysis(base, ["c1", "c2", "c3"], ignore=["build/"])
    assert result.claimed("c1", "c3")
    assert "c2" not in result.claimed_paths()


def test_path_patterns_match_absolute_paths(tree: TreeBuilder) -> None:
    """A pattern with a ``/`` matches the absolute path, ``*`` matching ``/`` too."""
    docs: dict[str, Entry] = {"docs": {"index.rst": "Project\n=======\n"}}
    built: dict[str, Entry] = {"_build": {"index.html": "<h1>Project</h1>\n"}}
    base = tree(
        {
            "c1": merged(PROJECT, docs, {"docs": built}),
            "c2": merged(PROJECT, docs),
            "deep": {"c3": merged(PROJECT, docs, {"docs": built})},
            "c4": merged(PROJECT, docs, built),  # Not in docs/.
        }
    ).resolve()
    roots = ["c1", "c2", "deep", "c4"]
    result = run_analysis(base, roots, ignore=[f"{base}/*/docs/_build/"])
    assert result.claimed("c1", "c2", "deep/c3")
    assert "c4" not in result.claimed_paths()


def test_name_patterns_match_whole_names(tree: TreeBuilder) -> None:
    base = tree(
        {
            "c1": merged(PROJECT, {"pkg": {"core.pyc": LEGACY_PYC}}),
            "c2": merged(PROJECT, {"pkg": {"core.pyc.orig": LEGACY_PYC}}),
            "c3": PROJECT,
        }
    )
    result = run_analysis(base, ["c1", "c2", "c3"], ignore=["*.py[co]"])
    assert result.claimed("c1", "c3")
    assert "c2" not in result.claimed_paths()


def test_directory_holding_only_ignored_entries_is_ignored(tree: TreeBuilder) -> None:
    """Decision 2 of 2.3.10; a directory empty in the first place is not ignored."""
    old: dict[str, Entry] = {"Thumbs.db": b"\0" * 64, "sub": {"Thumbs.db": b"\1" * 64}}
    base = tree(
        {
            "c1": merged(PROJECT, {"old": old}),
            "c2": PROJECT,
            "c3": merged(PROJECT, {"old": {}}),
        }
    )
    result = run_analysis(base, ["c1", "c2", "c3"], ignore=["Thumbs.db"])
    assert result.claimed("c1", "c2")
    assert "c3" not in result.claimed_paths()
    assert result.ignored == {"c1": (2, 128)}
    assert result.where("c1/old")[0] == result.where("c1/old/sub")[0] == "ignored"


def test_ignored_entries_are_never_copies(tree: TreeBuilder) -> None:
    """A picture copied into docs/_build/ is no copy of its source: a rebuild or a cleaning can
    remove it any time."""
    photo = bytes(range(256)) * 8
    base = tree(
        {
            "album": {"photo.jpg": photo},
            "site": {"index.rst": "Album\n", "docs": {"_build": {"photo.jpg": photo}}},
        }
    )
    result = run_analysis(base, ["album", "site"], ignore=["_build/"])
    assert result.groups == []
    assert "album" not in result.redundant
    assert result.lost_contents["album"] == 1
    assert result.where("album/photo.jpg")[1] == frozenset()


def test_ignored_entries_never_make_an_analysis_partial(
    tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unreadable, vanished or changed during the scan: the status of an ignored entry never
    makes its directories incomplete, nor the run partial."""
    pycache: dict[str, Entry] = {"core.cpython-313.pyc": PYC, "old.cpython-313.pyc": PYC + b"old"}
    base = tree(
        {
            "c1": merged(
                PROJECT,
                {
                    ".mypy_cache": Unreadable({"CACHEDIR.TAG": CACHEDIR_TAG}),
                    "pkg": {"__pycache__": pycache},  # Changed: one of its files vanishes.
                },
            ),
            "c2": PROJECT,
        }
    ).resolve()
    vanishing = base / "c1/pkg/__pycache__/old.cpython-313.pyc"

    def remove(path: str) -> None:
        if path == str(vanishing):
            vanishing.unlink()

    before_stat(monkeypatch, remove)
    result = run_analysis(base, ["c1", "c2"], ignore=RECOMMENDED)
    assert not vanishing.exists()
    assert result.claimed("c1", "c2")
    assert not result.partial


def test_ignored_files_are_not_read(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """In the analysis mode, the scan does not read the files that its rules ignore (here, one
    of the size of two files compared)."""
    base = tree(
        {
            "c1": {"data.bin": b"same size\n", "__pycache__": {"data.pyc": b"other data"}},
            "c2": {"data.bin": b"same size\n"},
        }
    )
    reads = record_content_reads(monkeypatch)
    result = run_analysis(base, ["c1", "c2"], ignore=["__pycache__/"])
    assert result.claimed("c1", "c2")
    assert reads and not [path for path in reads if "__pycache__" in path]


def test_hard_link_of_an_ignored_file_is_read(
    tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file first met in an ignored entry is read, through that first link, when another
    link of it is compared."""
    base = tree(
        {
            "a": {"__pycache__": {"f": b"data"}, "h": b"other"},
            "b": {"e": HardLink("a/__pycache__/f")},
            "c": {"g": b"data"},
        }
    )
    reads = record_content_reads(monkeypatch)
    result = run_analysis(base, ["a", "b", "c"], ignore=["__pycache__/"])
    assert result.claimed("b", "c")
    assert sorted(os.path.relpath(path, base.resolve()) for path in reads) == [
        "a/__pycache__/f",
        "c/g",
    ]


def test_analysis_with_other_rules_than_its_scan(tree: TreeBuilder) -> None:
    """The files that the rules of a scan ignored were not read: an analysis comparing them
    sees them as never hashed, unverified when their size is shared (the run is partial), and
    names the rules of that scan."""
    base = tree(
        {
            "a": {"x.bin": "same size", "__pycache__": {"x.pyc": "other one"}},
            "b": {"y": "different"},
        }
    ).resolve()
    paths = [base / "a", base / "b"]
    with Catalog(":memory:") as catalog:
        catalog.scan(paths, ignore=["__pycache__/"], hooks=Hooks(clock=settled))
        same = catalog.analyze(paths, ignore=["__pycache__/"])
        other = catalog.analyze(paths)
    assert [root.rules for root in other.roots] == [Rules(("__pycache__/",))] * 2
    assert not same.partial and same.stats.unverified_files == 0
    assert other.partial and other.stats.unverified_files == 1
    [issue] = [issue for issue in other.issues if issue.kind == "not-hashed"]
    assert issue.path == str(base / "a")
    assert "the other rules of its scan, which ignored '__pycache__/'" in issue.detail
    assert "scanned with other rules: ignoring '__pycache__/'" in format_text(other)
    assert "scanned with other rules" not in format_text(same)


def test_analysis_in_memory_reads_no_ignored_file(tree: TreeBuilder) -> None:
    """:func:`pydfm.core.analyze` (no catalog) reads what the rules leave compared, or every
    file in the inventory mode."""
    base = tree(
        {
            "c1": {"data.bin": b"same size\n", "__pycache__": {"x.pyc": b"other data"}},
            "c2": {"data.bin": b"same size\n"},
        }
    ).resolve()
    reads: list[str] = []
    hooks = Hooks(before_open=reads.append)
    analysis = analyze([base / "c1", base / "c2"], ignore=["__pycache__/"], hooks=hooks)
    assert [group.members[0].ignored for group in analysis.groups] == [1]
    assert sorted(os.path.basename(path) for path in reads) == ["data.bin", "data.bin"]
    reads.clear()
    analyze([base / "c1", base / "c2"], ignore=["__pycache__/"], hooks=hooks, mode="inventory")
    assert sorted(os.path.basename(path) for path in reads) == ["data.bin", "data.bin", "x.pyc"]


def test_excluded_entries_that_are_ignored_do_not_make_an_analysis_partial(
    tree: TreeBuilder,
) -> None:
    """The fast way for huge generated trees: excluded (neither walked nor compared) and
    ignored (not making their directories incomplete)."""
    modules: dict[str, Entry] = {"node_modules": {"left-pad": {"index.js": "module.exports;\n"}}}
    base = tree({"c1": merged(PROJECT, modules), "c2": PROJECT})
    excluded = run_analysis(base, ["c1", "c2"], exclude=["node_modules"])
    assert not excluded.claimed("c1", "c2")  # Excluded only: unknown, hence incomplete (I2).
    result = run_analysis(base, ["c1", "c2"], exclude=["node_modules/"], ignore=["node_modules/"])
    assert result.claimed("c1", "c2")
    assert not result.partial


def test_exclude_directory_patterns_match_directories_only(tree: TreeBuilder) -> None:
    """A trailing ``/`` restricts an exclude pattern to directories, as for the rules (today,
    ``build/`` is read as the path ``$PWD/build``)."""
    base = tree({"c1": {"build": {"out.o": b"\x7fELF"}}, "c2": {"build": "#!/bin/sh\n"}})
    result = run_analysis(base, ["c1", "c2"], exclude=["build/"])
    excluded = [error.split(": ", 1)[0] for error in result.errors if ": excluded: " in error]
    assert excluded == ["c1/build"]


def test_hard_links_inside_ignored_entries_keep_the_data(tree: TreeBuilder) -> None:
    """Physical figures: a hard link inside an ignored entry is no copy and no hard link
    reported, but it keeps the data (deleting the other link frees nothing)."""
    data = bytes(range(256)) * 4
    base = tree(
        {
            "d": {"f": data},
            "e": {"__pycache__": {"g": HardLink("d/f")}, "notes.txt": "notes\n"},
            "f": {"copy": data, "other.txt": "other\n"},
        }
    )
    result = run_analysis(base, ["d", "e", "f"], ignore=["__pycache__/"])
    assert not result.hard_links
    assert result.where("d/f")[1] == frozenset({("f/copy", False, True)})
    assert result.freed["d"] == 0
    assert "d" not in result.redundant  # Its contents exist elsewhere, but it frees nothing.


def test_root_is_never_ignored(tree: TreeBuilder) -> None:
    """A root is never ignored: its own name is not matched, so what it holds is not ignored
    because of it."""
    pycache: dict[str, Entry] = {"core.cpython-313.pyc": PYC + b"core"}
    base = tree({"a": {"__pycache__": pycache}, "b": {"__pycache__": pycache}})
    roots = ["a/__pycache__", "b/__pycache__"]
    result = run_analysis(base, roots, ignore=["__pycache__/"])
    assert result.dir_groups == [frozenset(roots)]


def test_hard_links_of_ignored_files_are_compared(tree: TreeBuilder) -> None:
    """A file first met in an ignored entry is compared through its other links: here never
    hashed (a preview), as another file of its size, both unverified (the analysis of the
    trees without the ignored entries)."""
    base = tree(
        {
            "a": {"__pycache__": {"f": b"data"}},
            "b": {"e": HardLink("a/__pycache__/f")},
            "c": {"g": b"atad"},
        }
    ).resolve()
    paths = [base / name for name in ("a", "b", "c")]
    with Catalog(":memory:") as catalog:
        catalog.scan(paths, mode="preview")
        analysis = catalog.analyze(paths, ignore=["__pycache__/"])
    assert analysis.stats.unverified_files == 2
    not_hashed = [issue.path for issue in analysis.issues if issue.kind == "not-hashed"]
    assert not_hashed == [str(base / "b"), str(base / "c")]


@given(
    st.dictionaries(st.text("ab.c_", min_size=1, max_size=4), st.booleans(), max_size=30),
    st.lists(
        st.sampled_from(["a", "*.b", "b/", "a*c", "[ab]?", "*", ".c", "_*_", "c?/"]),
        min_size=1,
        max_size=3,
        unique=True,
    ),
)
def test_names_are_matched_together_as_one_by_one(
    entries: dict[str, bool], patterns: list[str]
) -> None:
    """The names of a tree are matched joined, by chunks (here of 3 names), as fnmatch matches
    them one by one: the first rule matching each entry (a directory for a trailing "/")."""
    tree = Tree()
    root = tree.append(-1, "/r", Kind.DIRECTORY)
    for name, is_dir in entries.items():
        tree.append(root, name, Kind.DIRECTORY if is_dir else Kind.FILE)
    tree.close(root)
    with mock.patch("pydfm.rules._CHUNK", 3):
        masks = Masks(tree, Rules(tuple(patterns)))
    expected = {}
    for index in range(1, len(tree)):
        for number, pattern in enumerate(patterns):
            body = pattern.rstrip("/")
            is_dir = tree.kind[index] == Kind.DIRECTORY
            if (is_dir or body == pattern) and fnmatch.fnmatchcase(tree.name[index], body):
                expected[index] = number
                break
    assert dict(zip(masks.counted, masks.numbers)) == expected


type Spec = dict[str, "Spec | None"]
"""A directory: its entries by name, ``None`` for a file."""

SPECS = st.recursive(
    st.dictionaries(st.sampled_from(["a", "b", "c.c", "d", ".git", "x"]), st.none(), max_size=3),
    lambda children: st.dictionaries(
        st.sampled_from(["a", "b", "c.c", "d", ".git", "x"]), st.none() | children, max_size=3
    ),
    max_leaves=12,
)


def _build(tree: Tree, parent: int, spec: Spec) -> None:
    for name in sorted(spec):
        entries = spec[name]
        if entries is None:
            tree.append(parent, name, Kind.FILE)
        else:
            directory = tree.append(parent, name, Kind.DIRECTORY)
            _build(tree, directory, entries)
            tree.close(directory)


def _key(tree: Tree, root: int, index: int) -> bytes:
    """The key of the entry ``index`` in a snapshot of ``root`` (its names joined by NUL)."""
    names = []
    while index != root:
        names.append(tree.name[index])
        index = tree.parent[index]
    return "\0".join(reversed(names)).encode()


@given(
    SPECS,
    st.sampled_from(["/r", "/q/d"]),
    st.lists(st.sampled_from(["a", "b/", "*.c", "/r/*/b", "*/d/x", "x"]), max_size=3, unique=True),
    st.lists(st.sampled_from(["d/", "x", "c*", "/r/b"]), max_size=2, unique=True),
    st.data(),
)
def test_files_of_other_snapshots_are_ignored_as_masks_ignore_them(
    spec: Spec, root_path: str, ignore: list[str], atomic: list[str], data: st.DataObject
) -> None:
    """The files of the other snapshots, known by their keys, are ignored by the rules of a scan
    as :class:`Masks` ignores them in a tree (``catalog._IgnoredFiles``), the cache directories
    included (any directory, the root too, may be tagged)."""
    tree = Tree()
    root = tree.append(-1, root_path, Kind.DIRECTORY)
    _build(tree, root, spec)
    tree.close(root)
    directories = [index for index in range(len(tree)) if tree.kind[index] == Kind.DIRECTORY]
    tree.tagged = set(data.draw(st.lists(st.sampled_from(directories), unique=True)))
    tagged = {_key(tree, root, index) for index in tree.tagged}
    rules = Rules(tuple(ignore), tuple(atomic), data.draw(st.booleans()))
    masks = Masks(tree, rules)
    ignored = _IgnoredFiles(rules, lambda root_id, key: root_id == 1 and key in tagged)
    for index in range(len(tree)):
        if tree.kind[index] == Kind.FILE:
            key = _key(tree, root, index)
            assert ignored(1, root_path, key) == bool(masks.ignored[index]), tree.path(index)


# ATOMIC UNITS #################################################################

PACK = bytes(range(256)) * 160
"""The pack of a repository (40 KiB): most of the bytes of a clone."""
INDEX_1 = b"DIRC\0\0\0\2\0\0\0\2" + bytes(48) + b"\1"
INDEX_2 = b"DIRC\0\0\0\2\0\0\0\2" + bytes(48) + b"\2"
REFLOG = (
    "0000000000000000000000000000000000000000 4f1c Alice <alice@example.org> {} +0100\t"
    "clone: from /srv/git/repository.git\n"
)
REFLOG_1 = REFLOG.format(1764500000)
REFLOG_2 = REFLOG.format(1764500001)
GITFILE = "gitdir: ../.git/modules/lib\n"
"""The ``.git`` file of a submodule."""


def clone(index: bytes, reflog: str) -> dict[str, Entry]:
    """A clone of a repository as ``git clone`` leaves it: two clones of one repository have
    the same working tree and pack, but other index and reflogs (the reflog of a clone is in
    ``logs/HEAD``, ``logs/refs/heads/main`` and ``logs/refs/remotes/origin/HEAD``)."""
    return {
        "README.md": "# Repository\n",
        "src": {"main.py": "print('hello')\n"},
        ".git": {
            "HEAD": "ref: refs/heads/main\n",
            "config": '[core]\n\tbare = false\n[remote "origin"]\n\turl = /srv/git/repository.git\n',
            "description": "Unnamed repository; edit this file 'description' to name it.\n",
            "hooks": {"pre-commit.sample": "#!/bin/sh\nexit 0\n", "pre-push.sample": "#!/bin/sh\n"},
            "index": index,
            "info": {"exclude": "# git ls-files --others --exclude-from=.git/info/exclude\n"},
            "logs": {
                "HEAD": reflog,
                "refs": {"heads": {"main": reflog}, "remotes": {"origin": {"HEAD": reflog}}},
            },
            "objects": {"info": {}, "pack": {"pack-4f1c.idx": PACK[:2048], "pack-4f1c.pack": PACK}},
            "packed-refs": "# pack-refs with: peeled fully-peeled sorted\n4f1c refs/heads/main\n",
            "refs": {
                "heads": {"main": "4f1c\n"},
                "remotes": {"origin": {"HEAD": "ref: refs/remotes/origin/main\n"}},
                "tags": {},
            },
        },
    }


def test_clones_of_one_repository(tree: TreeBuilder) -> None:
    """The second motivating case of 2.3.10: two clones of one repository, whose .git differ:
    nothing inside a .git is reported by itself (not even ``logs/refs/heads`` and
    ``logs/refs/remotes/origin`` of one clone, identical), and neither clone is redundant, its
    .git being found nowhere else (it was almost redundant, its index and reflogs aside)."""
    base = tree({"c1": clone(INDEX_1, REFLOG_1), "c2": clone(INDEX_2, REFLOG_2)})
    result = run_analysis(base, ["c1", "c2"])
    assert result.dir_groups == [frozenset({"c1/src", "c2/src"})]
    assert result.file_groups == [frozenset({"c1/README.md", "c2/README.md"})]
    assert not result.redundant
    assert not [pair for pair in result.likeness if any("/.git/" in path for path in pair)]


def test_project_with_its_repository_can_be_a_duplicate(tree: TreeBuilder) -> None:
    """Decision 5 of 2.3.10: a directory holding a .git is not a unit itself, and an exact copy
    of a whole project, .git included, is a duplicate."""
    base = tree({"c1": clone(INDEX_1, REFLOG_1), "c2": clone(INDEX_1, REFLOG_1)})
    result = run_analysis(base, ["c1", "c2"])
    assert result.claimed("c1", "c2")
    assert result.unit_members == frozenset()


def test_ignore_rules_do_not_apply_inside_units(tree: TreeBuilder) -> None:
    """``logs/``, meant for the logs of an application, must not hide the reflogs of a
    ``.git/logs/``."""

    def project(log: str, reflog: str) -> dict[str, Entry]:
        return {
            "app.py": "print('app')\n",
            "logs": {"app.log": log},
            ".git": {"HEAD": "ref: refs/heads/main\n", "logs": {"HEAD": reflog}},
        }

    base = tree(
        {
            "c1": project("run 1\n", REFLOG_1),
            "c2": project("run 2\n", REFLOG_2),  # Another repository.
            "c3": project("run 3\n", REFLOG_1),  # Other logs of the application only.
        }
    )
    result = run_analysis(base, ["c1", "c2", "c3"], ignore=["logs/"])
    assert result.claimed("c1", "c3")
    assert not result.claimed("c1", "c2")


def test_directory_holding_a_unit_is_redundant_only_with_an_identical_unit(
    tree: TreeBuilder,
) -> None:
    """A unit is one content: the files of ``x/.git``, scattered in another repository, do not
    make ``x`` redundant, an identical unit does; and the entries inside a unit are copies of
    the contents outside (a video whose other copy is in ``.git/lfs/objects/``)."""
    git: dict[str, Entry] = {"HEAD": "ref: refs/heads/main\n", "objects": {"pack": {"p": PACK}}}
    notes: dict[str, Entry] = {"notes.txt": "notes\n"}
    scattered: dict[str, Entry] = {
        "x": merged(notes, {".git": git}),
        "y": {".git": merged(git, {"index": INDEX_1})},  # The same files, not the same unit.
        "v": merged(notes, {"todo.txt": "todo\n"}),
    }
    video = bytes(range(256)) * 64
    base = tree(
        {
            "first": scattered,
            "second": merged(scattered, {"w": {".git": git, "todo.txt": "other\n"}}),
            "third": {
                "d": merged(notes, {"video.mp4": video}),
                "e": merged(notes, {"todo.txt": "todo\n"}),
                "repo": {".git": {"HEAD": "ref\n", "lfs": {"objects": {"4f1c": video}}}},
            },
        }
    )
    assert "first/x" not in run_analysis(base, ["first"]).redundant
    assert run_analysis(base, ["second"]).redundant.get("second/x") == frozenset()
    assert run_analysis(base, ["third"]).redundant.get("third/d") == frozenset()


def test_units_in_groups_are_flagged(tree: TreeBuilder) -> None:
    """A group whose members are all inside units is not listed; in a group with members
    outside units, a member inside one is shown as a copy, flagged; a unit can be a member,
    flagged (bare repositories ``NAME.git/``, the ``.git`` file of a submodule)."""
    photo = bytes(range(256)) * 16
    bare: dict[str, Entry] = {"HEAD": "ref: refs/heads/main\n", "objects": {"pack": {"p": PACK}}}
    base = tree(
        {
            "photos": {"photo.jpg": photo, "other.jpg": photo[::-1]},
            "repo": {
                "README.md": "repo\n",
                ".git": {"HEAD": "ref: refs/heads/main\n", "lfs": {"objects": {"4f": photo}}},
            },
            "a": {"proj.git": bare, "a.txt": "a\n"},
            "b": {"proj.git": bare, "b.txt": "b\n"},
            "c": {"proj.git": merged(bare, {"FETCH_HEAD": "4f1c\n"}), "c.txt": "c\n"},
            "lib1": {".git": GITFILE, "lib.c": "int one;\n"},
            "lib2": {".git": GITFILE, "lib.c": "int two;\n"},
        }
    )
    roots = ["photos", "repo", "a", "b", "c", "lib1", "lib2"]
    result = run_analysis(base, roots)
    units = ["repo/.git", "a/proj.git", "b/proj.git", "c/proj.git", "lib1/.git", "lib2/.git"]

    def inside_a_unit(path: str) -> bool:
        return any(path.startswith(f"{unit}/") for unit in units)

    assert result.claimed("photos/photo.jpg", "repo/.git/lfs/objects/4f")
    assert result.inside_units == {"repo/.git/lfs/objects/4f"}
    assert result.claimed("a/proj.git", "b/proj.git")
    assert result.claimed("lib1/.git", "lib2/.git")
    assert result.unit_members == {"a/proj.git", "b/proj.git", "lib1/.git", "lib2/.git"}
    for group in result.groups:
        assert not all(map(inside_a_unit, group)), sorted(group)


def test_root_can_be_a_unit(tree: TreeBuilder) -> None:
    """A root whose name matches an atomic rule is a unit: nothing inside it is reported by
    itself."""
    bare: dict[str, Entry] = {"HEAD": "ref: refs/heads/main\n", "objects": {"pack": {"p": PACK}}}
    base = tree(
        {"x": {"repo.git": bare}, "y": {"repo.git": merged(bare, {"FETCH_HEAD": "4f1c\n"})}}
    )
    result = run_analysis(base, ["x/repo.git", "y/repo.git"])
    assert result.groups == []


def test_configured_atomic_rules(tree: TreeBuilder) -> None:
    """The atomic rules of the configuration add units to the built-in ones (here, photo
    libraries; a trailing ``/`` restricts a rule to directories)."""
    photo = bytes(range(256)) * 16
    library: dict[str, Entry] = {
        "database": {"Photos.sqlite": b"SQLite format 3\0" + bytes(100)},
        "originals": {"IMG_0001.JPG": photo},
    }
    listing = "a file, not a library\n"
    base = tree(
        {
            "a": {"Photos.photoslibrary": library, "a.txt": "a\n"},
            "b": {
                "Photos.photoslibrary": merged(library, {"database": {"Photos.sqlite-wal": b"w"}}),
                "b.txt": "b\n",
            },
            "c": {"list.photoslibrary": listing, "c.txt": "c\n"},
            "d": {"list.photoslibrary": listing, "d.txt": "d\n"},
        }
    )
    result = run_analysis(base, ["a", "b", "c", "d"], atomic=["*.photoslibrary/"])
    libraries = ("a/Photos.photoslibrary/", "b/Photos.photoslibrary/")
    assert not [path for path in result.claimed_paths() if path.startswith(libraries)]
    assert result.claimed("c/list.photoslibrary", "d/list.photoslibrary")
    assert result.unit_members == frozenset()


# CACHE DIRECTORIES (CACHEDIR.TAG) ############################################

CARGO_TAG = (
    "Signature: 8a477f597d28d172789f06886806bc55\n"
    "# This file is a cache directory tag created by cargo.\n"
    "# For information about cache directory tags see https://bford.info/cachedir/\n"
)
CRATE: dict[str, Entry] = {
    "Cargo.toml": '[package]\nname = "crate"\nversion = "0.1.0"\n',
    "src": {"main.rs": 'fn main() {\n    println!("hello");\n}\n'},
}
ELF = b"\x7fELF" + bytes(60)
TARGET: dict[str, Entry] = {
    "target": {
        "CACHEDIR.TAG": CARGO_TAG,
        ".rustc_info.json": '{"rustc_fingerprint": 1}',
        "debug": {"crate": ELF, "crate.d": "target/debug/crate: src/main.rs\n"},
    }
}
"""What ``cargo build`` adds to :data:`CRATE`: a cache directory, tagged."""
BUILD: dict[str, Entry] = {"build": {"notes.txt": "the only copy of these notes\n"}}
"""A directory named like a cache, but not one (no tag)."""


def test_cache_directories_are_ignored(tree: TreeBuilder) -> None:
    """With the rule ``ignore_cache_tags``, a directory holding a valid ``CACHEDIR.TAG`` is
    ignored, as an ignore pattern would ignore it: here a ``target/`` of cargo, while a
    ``build/`` without tag is compared (its name cannot tell it from a precious one)."""
    base = tree({"c1": CRATE, "c2": merged(CRATE, TARGET), "c3": merged(CRATE, BUILD)})
    assert not run_analysis(base, ["c1", "c2"]).claimed("c1", "c2")  # Without the rule.
    result = run_analysis(base, ["c1", "c2"], ignore_cache_tags=True)
    group = frozenset({"c1", "c2"})
    assert result.dir_groups == [group]
    assert result.labels[group] == {"names-identical"}
    assert result.sizes[group] == size_of(CRATE)
    assert result.ignored == {"c2": (1, size_of(TARGET))}
    assert result.ignored_totals == {None: (1, size_of(TARGET))}
    assert result.where("c2/target")[0] == result.where("c2/target/CACHEDIR.TAG")[0] == "ignored"
    assert not result.errors and not result.partial
    assert "Rules: ignoring cache directories (CACHEDIR.TAG); atomic units" in result.report
    assert "  cache directories (CACHEDIR.TAG): 1 entry of " in result.report
    other = run_analysis(base, ["c1", "c3"], ignore_cache_tags=True)
    assert not other.claimed("c1", "c3")
    assert other.where("c3/build")[0] == "ok"


def test_cache_directories_count_after_the_patterns(tree: TreeBuilder) -> None:
    """The rule of the cache directories comes after the patterns: a tagged directory that a
    pattern matches counts for the pattern (``.pytest_cache/`` holds a tag)."""
    base = tree({"c1": merged(CRATE, TARGET, {".pytest_cache": PYTEST_CACHE}), "c2": CRATE})
    result = run_analysis(base, ["c1", "c2"], ignore=[".pytest_cache/"], ignore_cache_tags=True)
    assert result.claimed("c1", "c2")
    assert result.ignored_totals == {
        ".pytest_cache/": (1, size_of(PYTEST_CACHE)),
        None: (1, size_of(TARGET)),
    }


def test_cache_tags_of_roots_and_units(tree: TreeBuilder) -> None:
    """As for the patterns, a tagged root is not ignored, nor a tagged directory inside an atomic
    unit (the rules do not apply there); a tagged unit is ignored (an ignore rule wins)."""
    cache: dict[str, Entry] = {"CACHEDIR.TAG": CACHEDIR_TAG, "data.bin": "cached data\n"}
    repository: dict[str, Entry] = {"HEAD": "ref: refs/heads/main\n", "cache": cache}
    base = tree(
        {
            "a": cache,
            "b": cache,
            "r1": {".git": repository, "x.txt": "x\n"},
            "r2": {".git": merged(repository, {"cache": {"more": "more\n"}}), "x.txt": "x\n"},
            "r3": {"x.git": cache, "x.txt": "x\n"},
            "r4": {"x.txt": "x\n"},
        }
    )
    result = run_analysis(base, ["a", "b", "r1", "r2", "r3", "r4"], ignore_cache_tags=True)
    assert result.claimed("a", "b")
    assert result.where("r1/.git/cache")[0] == "ok"
    assert not result.claimed("r1", "r2")  # Their units differ by their caches.
    assert result.where("r3/x.git")[0] == "ignored"
    assert result.claimed("r3", "r4")


def test_cache_tags_are_read_with_the_rule_only(
    tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the rule, a scan does not read the tags (here, of a unique size); with it, it
    reads them, but not the files of the cache directories (here, one of the size of two files
    compared)."""
    spec: dict[str, Entry] = {
        "c1": {
            "data.bin": "same size\n",
            "target": {"CACHEDIR.TAG": CACHEDIR_TAG, "o": "other!!!!\n"},
        },
        "c2": {"data.bin": "same size\n"},
    }
    reads = record_content_reads(monkeypatch)
    base = tree({"without": spec, "with": spec}).resolve()
    run_analysis(base, ["without/c1", "without/c2"])
    run_analysis(base, ["with/c1", "with/c2"], ignore_cache_tags=True)
    assert sorted(os.path.relpath(path, base) for path in reads) == [
        "with/c1/data.bin",
        "with/c1/target/CACHEDIR.TAG",
        "with/c2/data.bin",
        "without/c1/data.bin",
        "without/c1/target/o",
        "without/c2/data.bin",
    ]


def test_cache_tag_changed_during_the_scan(
    tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tag that changes while it is read (I5) does not make its directory a cache: the tag is
    ``changed``, its directories incomplete, the run partial."""
    base = tree({"c1": merged(CRATE, TARGET), "c2": CRATE}).resolve()
    tag = base / "c1" / "target" / "CACHEDIR.TAG"

    def rewrite(path: str) -> None:
        if path == str(tag):
            time.sleep(0.05)  # The next clock tick.
            tag.write_text(CARGO_TAG.upper())

    before_read(monkeypatch, rewrite)
    result = run_analysis(base, ["c1", "c2"], ignore_cache_tags=True)
    assert not result.claimed("c1", "c2")
    assert result.partial
    assert result.errors == [
        "c1/target/CACHEDIR.TAG: changed: changed between its listing and its reading"
    ]


def test_analysis_with_other_cache_rule_than_its_scan(tree: TreeBuilder) -> None:
    """A scan without the rule does not read the tags: an analysis with the rule compares the
    cache directories of its snapshots, and says so. A scan with the rule does not read the
    files of the cache directories: an analysis without it sees them as never hashed
    (unverified when their size is shared), naming the rules of the scan."""
    base = tree({"c1": merged(CRATE, TARGET), "c2": merged(CRATE, {"bin": {"crate": ELF}})})
    base = base.resolve()
    paths = [base / "c1", base / "c2"]
    elf = {str(base / "c1" / "target" / "debug" / "crate"), str(base / "c2" / "bin" / "crate")}
    with Catalog(":memory:") as catalog:
        catalog.scan(paths, hooks=Hooks(clock=settled))
        analysis = catalog.analyze(paths, ignore_cache_tags=True)
    assert [{member.path for member in group.members} for group in analysis.groups].count(elf)
    assert analysis.ignored_totals == (IgnoredTotal(None, 0, 0),)
    note = "scanned with other rules: ignoring nothing; CACHEDIR.TAG not read, its cache "
    assert format_text(analysis).count(f"{note}directories are compared)\n") == 2
    with Catalog(":memory:") as catalog:
        catalog.scan(paths, ignore_cache_tags=True, hooks=Hooks(clock=settled))
        same = catalog.analyze(paths, ignore_cache_tags=True)
        other = catalog.analyze(paths)
    assert not same.partial and same.ignored_totals == (IgnoredTotal(None, 1, size_of(TARGET)),)
    assert other.partial and other.stats.unverified_files == 2
    not_hashed = [issue.detail for issue in other.issues if issue.kind == "not-hashed"]
    assert len(not_hashed) == 2
    assert all("which ignored cache directories (CACHEDIR.TAG)" in text for text in not_hashed)


def test_specifications_are_merged() -> None:
    """The helpers of this module."""
    spec = merged(PROJECT, GENERATED)
    assert spec["pkg"] == {
        "__init__.py": "",
        "core.py": "def answer() -> int:\n    return 42\n",
        "__pycache__": PKG_PYCACHE,
        "core.pyc": LEGACY_PYC,
    }
    assert size_of(spec) == size_of(PROJECT) + size_of(GENERATED)
    assert size_of({"a": "é", "b": b"xy", "c": {"d": HardLink("a")}}) == 4
