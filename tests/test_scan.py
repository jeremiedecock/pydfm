"""Tests of the scan and of the reading of the files (module ``pydfm.scan``)."""

import fnmatch
import hashlib
import os
import re
import time
from pathlib import Path

import pytest
from conftest import TreeBuilder
from hypothesis import given
from hypothesis import strategies as st
from support import DATA_DIR, Fifo, Symlink, skip_if_root

from pydfm.contents import read_contents
from pydfm.core import analyze_tree
from pydfm.scan import (
    ContentError,
    Excludes,
    FileState,
    Hooks,
    Kind,
    Mount,
    Status,
    name_fragment,
    parse_mountinfo,
    possible_aliases,
    read_digest,
    scan,
)

COMMON = {"common.txt": "common content\n", "other.txt": "other content\n"}

# Linux 6.12 timestamps are coarse (one clock tick, a few milliseconds): a change made within
# the tick of the previous one leaves the times unchanged, and only the size can reveal it
# (PLAN.md, I5). The tests wait for the next tick before changing anything.
TICK = 0.05

# SHA-256 digests of tests/data/test_file.{txt,bin,empty}.
DIGESTS = {
    "test_file.txt": "53fabd3b1665f9aa789fd9473d93312d4f80ee16ad7eff73c6f59845ca476d94",
    "test_file.bin": "313e519e72b34ff63fc0bc1a4d0ed056244e2d3af8863be89b3bc37f280a8282",
    "test_file.empty": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
}


# READING ####################################################################


@pytest.mark.parametrize("name", sorted(DIGESTS))
def test_known_digests(name: str) -> None:
    path = str(DATA_DIR / name)
    assert read_digest(path, FileState.of(os.lstat(path))).hex() == DIGESTS[name]


def test_digest_of_a_large_file(tmp_path: Path) -> None:
    """Several reads (1 MiB each), same digest as hashlib."""
    path = tmp_path / "large"
    content = os.urandom(3 * 2**20 + 17)
    path.write_bytes(content)
    expected = hashlib.sha256(content).digest()
    assert read_digest(str(path), FileState.of(path.lstat())) == expected


def test_file_changed_since_its_stat(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"before")
    state = FileState.of(path.lstat())
    time.sleep(TICK)
    path.write_bytes(b"after!")
    os.utime(path, ns=(state.mtime_ns, state.mtime_ns))  # Same size and mtime: ctime differs.
    with pytest.raises(ContentError) as error:
        read_digest(str(path), state)
    assert error.value.status == Status.CHANGED


@pytest.mark.parametrize(
    "spec, status",
    [(Fifo(), Status.CHANGED), (Symlink("x"), Status.CHANGED)],
    ids=["fifo", "symlink"],
)
def test_file_replaced_since_its_stat(
    tree: TreeBuilder, spec: Fifo | Symlink, status: Status
) -> None:
    """A FIFO is never waited for (O_NONBLOCK), a symbolic link never followed (O_NOFOLLOW)."""
    base = tree({"x": b"x", "f": b"file"})
    state = FileState.of((base / "f").lstat())
    (base / "f").unlink()
    tree({"f": spec})
    with pytest.raises(ContentError) as error:
        read_digest(str(base / "f"), state)
    assert error.value.status == status


def test_file_vanished(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"f")
    state = FileState.of(path.lstat())
    path.unlink()
    with pytest.raises(ContentError) as error:
        read_digest(str(path), state)
    assert error.value.status == Status.VANISHED


def test_hard_links_are_read_once(tree: TreeBuilder) -> None:
    base = tree({"a": b"data", "b": b"other"})
    os.link(base / "a", base / "c")
    reads: list[str] = []
    scanned = scan([base])
    read_contents(scanned, mode="inventory", hooks=Hooks(before_open=reads.append))
    assert sorted(os.path.basename(path) for path in reads) == ["a", "b"]
    assert scanned.read_files == 2
    assert scanned.read_bytes == 9


# SCAN #######################################################################


def test_entries_in_preorder_and_name_order(tree: TreeBuilder) -> None:
    base = tree({"b": {"y": b"y", "x": b"x"}, "a": b"a", "c": Symlink("a")})
    scanned = scan([base])
    assert [os.path.relpath(path, base) for path in scanned.paths()] == [
        ".",
        "a",
        "b",
        "b/x",
        "b/y",
        "c",
    ]
    assert list(scanned.kind) == [
        Kind.DIRECTORY,
        Kind.FILE,
        Kind.DIRECTORY,
        Kind.FILE,
        Kind.FILE,
        Kind.SYMLINK,
    ]
    assert scanned.target[5] == b"a"
    assert list(scanned.children(0)) == [1, 2, 5]
    assert scanned.end[2] == 5


def test_directory_changed_during_its_scan(tree: TreeBuilder) -> None:
    base = tree({"P1": COMMON, "P2": COMMON})

    def add_a_file(path: str) -> None:
        if path.endswith("P1/common.txt"):
            time.sleep(TICK)
            (base / "P1" / "new.txt").write_text("new\n")

    scanned = scan([base], hooks=Hooks(before_stat=add_a_file))
    assert [(issue.path, issue.kind) for issue in scanned.issues] == [(str(base / "P1"), "changed")]
    read_contents(scanned)
    assert [group.kind for group in analyze_tree(scanned).groups] == ["file", "file"]


def _fake_mount(point: Path, fstype: str = "ext4", source: str = "/dev/sdb1") -> Mount:
    return Mount(device="8:17", root="/", point=str(point), fstype=fstype, source=source)


def test_mount_points_are_not_entered(tree: TreeBuilder) -> None:
    base = tree({"P1": {**COMMON, "mnt": {"x": b"x"}}, "P2": {**COMMON, "mnt": {"x": b"x"}}})
    mounts = [_fake_mount(base / "P1" / "mnt")]
    scanned = scan([base], mounts=mounts)
    assert [(issue.path, issue.kind) for issue in scanned.issues] == [
        (str(base / "P1" / "mnt"), "mount-point")
    ]
    assert not scanned.issues[0].is_error
    read_contents(scanned)
    analysis = analyze_tree(scanned)
    assert [group.kind for group in analysis.groups] == ["file", "file"]  # P1 is incomplete.
    assert not analysis.partial

    scanned = scan([base], mounts=mounts, cross_mounts=True)
    assert not scanned.issues
    read_contents(scanned)
    [group] = analyze_tree(scanned).groups
    assert [member.path for member in group.members] == [str(base / "P1"), str(base / "P2")]


def test_root_below_an_unentered_mount_point_is_scanned(tree: TreeBuilder) -> None:
    base = tree({"data": {"mnt": {"x": b"x"}, "y": b"y"}})
    mounts = [_fake_mount(base / "data" / "mnt")]
    scanned = scan([base / "data", base / "data" / "mnt"], mounts=mounts)
    assert [root.status for root in scanned.roots] == ["scanned", "scanned"]
    scanned = scan([base / "data", base / "data" / "mnt"], mounts=mounts, cross_mounts=True)
    assert [root.status for root in scanned.roots] == ["scanned", "inside"]


def test_roots_are_resolved_and_scanned_once(tree: TreeBuilder) -> None:
    base = tree({"data": {"album": COMMON}, "link": Symlink("data")})
    roots = [base / "data" / "album", base / "link", base / "data", base / "data/"]
    scanned = scan(roots)
    assert [(root.status, root.other) for root in scanned.roots] == [
        ("inside", str(base / "data")),
        ("scanned", None),
        ("same-directory", str(base / "data")),
        ("same-directory", str(base / "data")),
    ]
    assert scanned.roots[1].real_path == str(base / "data")
    assert len(scanned) == 4


def test_missing_root(tmp_path: Path) -> None:
    scanned = scan([tmp_path / "missing"])
    assert [root.status for root in scanned.roots] == ["error"]
    assert [issue.kind for issue in scanned.issues] == ["vanished"]


# MOUNTS #######################################################################

MOUNTINFO = rb"""22 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw
36 22 0:45 / /mnt/my\040share rw,relatime shared:2 - cifs //server/share rw
37 22 0:46 /sub /mnt/sub rw,relatime shared:3 - cifs //server/share/sub rw
38 22 0:47 / /mnt/other rw,relatime - cifs //server/other rw
39 22 0:48 / /tmp rw - tmpfs tmpfs rw
40 22 0:49 / /run/user rw - tmpfs tmpfs rw
41 22 0:50 / /home/u/remote rw - fuse.sshfs u@host:/data rw
42 22 0:51 / /home/u/remote2 rw - fuse.sshfs u@host:/data rw
malformed line
"""


def test_parse_mountinfo() -> None:
    mounts = parse_mountinfo(MOUNTINFO)
    assert len(mounts) == 8
    assert mounts[1] == Mount("0:45", "/", "/mnt/my share", "cifs", "//server/share")
    assert mounts[2].root == "/sub"


def test_possible_aliases() -> None:
    mounts = parse_mountinfo(MOUNTINFO)
    pairs = [(mount1.point, mount2.point) for mount1, mount2 in possible_aliases(mounts)]
    assert pairs == [("/mnt/my share", "/mnt/sub"), ("/home/u/remote", "/home/u/remote2")]


def test_possible_alias_makes_the_analysis_partial(tree: TreeBuilder) -> None:
    base = tree({"A": COMMON, "B": COMMON})
    mounts = [
        _fake_mount(base / "A", "cifs", "//server/share"),
        Mount("0:99", "/", str(base / "B"), "cifs", "//server/share"),
    ]
    scanned = scan([base / "A", base / "B"], mounts=mounts)
    assert [(issue.path, issue.kind) for issue in scanned.issues] == [
        (str(base / "A"), "possible-alias")
    ]
    read_contents(scanned)
    assert analyze_tree(scanned).partial


# EXCLUDES #####################################################################


def test_excludes_match_names_and_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/home/u")
    excludes = Excludes([".git", "*.tmp", "~/.cache", "/data/*/build"], {"/data/catalog.sqlite"})
    assert excludes.match("/a/b/.git", ".git") == "matches '.git'"
    assert excludes.match("/a/x.tmp", "x.tmp") == "matches '*.tmp'"
    assert excludes.match("/home/u/.cache", ".cache") == "matches '~/.cache'"
    assert excludes.match("/data/p/q/build", "build") == "matches '/data/*/build'"
    assert excludes.match("/data/catalog.sqlite", "catalog.sqlite") == "the pydfm catalog"
    assert excludes.match("/a/b/.github", ".github") is None
    assert excludes.match("/elsewhere/.cache", ".cache") is None
    assert excludes.match("/data/build", "build") is None
    assert not Excludes()


def test_trailing_slash_restricts_patterns_to_directories() -> None:
    """PLAN.md 2.3.10: ``build/`` is a name pattern for directories (not the path
    ``$PWD/build``), and does not match a script named ``build``."""
    excludes = Excludes(["build/", "/data/*/cache/"])
    assert excludes.match("/a/build", "build", is_dir=True) == "matches 'build/'"
    assert excludes.match("/a/build", "build") is None
    assert excludes.match("/data/p/cache", "cache", is_dir=True) == "matches '/data/*/cache/'"
    assert excludes.match("/data/p/cache", "cache") is None


@skip_if_root
def test_entries_not_stated_have_the_kind_of_the_listing(tree: TreeBuilder) -> None:
    """An excluded entry, or one whose ``lstat`` fails, is a directory when the listing says
    so (for the patterns restricted to directories), of an unknown kind otherwise."""
    base = tree({"P": {"cache.tmp": {"f": "f"}, "file.tmp": "t", "locked": {"sub": {}, "f": "f"}}})
    locked = base / "P" / "locked"
    locked.chmod(0o444)  # Listed, but its entries cannot be stat'ed.
    try:
        scanned = scan([base], excludes=Excludes(["*.tmp"]))
    finally:
        locked.chmod(0o755)
    kinds = {name: Kind(kind) for name, kind in zip(scanned.name, scanned.kind)}
    assert kinds["cache.tmp"] == kinds["sub"] == Kind.DIRECTORY
    assert kinds["file.tmp"] == kinds["f"] == Kind.UNKNOWN
    statuses = {name: Status(status) for name, status in zip(scanned.name, scanned.status)}
    assert statuses["sub"] == statuses["f"] == Status.UNREADABLE


@st.composite
def matched_names(draw: st.DrawFn) -> tuple[str, list[str]]:
    """A shell pattern, and names that it matches (or not)."""
    pattern = draw(st.text("ab.*?[]!", max_size=7))
    regex = re.compile(fnmatch.translate(pattern), re.DOTALL)
    names = st.from_regex(regex, fullmatch=True) | st.text("ab.[]!*?", min_size=1, max_size=7)
    valid = names.filter(lambda name: name and "/" not in name and "\0" not in name)
    return pattern, draw(st.lists(valid, max_size=10))


@given(matched_names())
def test_name_fragments_are_in_every_name_matched(case: tuple[str, list[str]]) -> None:
    """The fragment of a pattern filters the names joined by NUL before fnmatch: every name
    matched holds it (PLAN.md 2.3.10)."""
    pattern, names = case
    fragment = name_fragment(pattern)
    for name in names:
        if fnmatch.fnmatchcase(name, pattern):
            assert fragment is None or fragment in f"\0{name}\0", (pattern, name, fragment)


def test_name_fragments() -> None:
    assert name_fragment("*.git") == ".git\0"
    assert name_fragment("__pycache__") == "\0__pycache__\0"
    assert name_fragment("*.py[co]") == ".py"
    assert name_fragment("IMG_*.JPG") == "\0IMG_"  # Both runs anchored: the first one.
    assert name_fragment("a[]x]bcd*") == "bcd"  # The "]" right after "[" is in the set.
    assert name_fragment("a[bc") == "bc\0"  # An unclosed "[" is a literal, left out.
    assert name_fragment("*") is None and name_fragment("?[ab]") is None


def test_excluded_entries_are_recorded_not_scanned(tree: TreeBuilder) -> None:
    base = tree({"P": {"keep.txt": "k", "skip.tmp": "s", "cache": {"deep": {"f": "f"}}}})
    scanned = scan([base], excludes=Excludes(["*.tmp", f"{base}/P/cache"]))
    assert sorted(scanned.name) == sorted([str(base), "P", "cache", "keep.txt", "skip.tmp"])
    assert sorted((issue.path, issue.kind) for issue in scanned.issues) == [
        (str(base / "P" / "cache"), "excluded"),
        (str(base / "P" / "skip.tmp"), "excluded"),
    ]
    assert not any(issue.is_error for issue in scanned.issues)
    classes = analyze_tree(scanned).classes
    assert classes.incomplete[0], "a directory holding excluded entries is incomplete"


# CACHE DIRECTORY TAGS (PLAN.md 2.3.10) ######################################

TAG = b"Signature: 8a477f597d28d172789f06886806bc55"
"""The 43 bytes that a valid CACHEDIR.TAG starts with."""


def test_cache_tags_are_read_when_asked(tree: TreeBuilder) -> None:
    """The directories holding a valid CACHEDIR.TAG: a regular file of that exact name starting
    with the signature; never a symbolic link (not followed), a FIFO (never opened) or a
    directory. Only the files long enough are opened, and only with ``cache_tags``."""
    base = tree(
        {
            "exact": {"CACHEDIR.TAG": TAG},
            "more": {"CACHEDIR.TAG": TAG + b"\n# A comment.\n"},
            "short": {"CACHEDIR.TAG": TAG[:-1]},
            "other": {"CACHEDIR.TAG": TAG.lower() + b"\n"},
            "lower": {"cachedir.tag": TAG},
            "link": {"CACHEDIR.TAG": Symlink("../exact/CACHEDIR.TAG")},
            "fifo": {"CACHEDIR.TAG": Fifo()},
            "dir": {"CACHEDIR.TAG": {"CACHEDIR.TAG": TAG}},
        }
    )
    reads: list[str] = []
    hooks = Hooks(before_open=reads.append)
    assert scan([base], hooks=hooks).tagged == set() and not reads
    scanned = scan([base], hooks=hooks, cache_tags=True)
    paths = scanned.paths()
    tagged = sorted(os.path.relpath(paths[index], base) for index in scanned.tagged)
    assert tagged == ["dir/CACHEDIR.TAG", "exact", "more"]
    assert sorted(os.path.relpath(path, base) for path in reads) == [
        "dir/CACHEDIR.TAG/CACHEDIR.TAG",
        "exact/CACHEDIR.TAG",
        "more/CACHEDIR.TAG",
        "other/CACHEDIR.TAG",
    ]
    assert not scanned.issues


def test_cache_tag_changed_since_its_stat(tree: TreeBuilder) -> None:
    """A tag is read with the checks of I5: changed since its ``lstat``, it gets the status
    ``changed``, and so do its hard links, and its directory is not tagged."""
    base = tree({"cache": {"CACHEDIR.TAG": TAG + b"\n", "data": "cached\n"}})
    os.link(base / "cache" / "CACHEDIR.TAG", base / "link")

    def rewrite(path: str) -> None:
        time.sleep(TICK)
        Path(path).write_bytes(b"x" * (len(TAG) + 1))  # The same size: other times.

    scanned = scan([base], hooks=Hooks(before_open=rewrite), cache_tags=True)
    assert scanned.tagged == set()
    assert sorted((os.path.relpath(issue.path, base), issue.kind) for issue in scanned.issues) == [
        ("cache/CACHEDIR.TAG", "changed"),
        ("link", "changed"),
    ]
