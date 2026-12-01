"""Tests of the catalog (PLAN.md 2.5, 2.6, I6): incremental rescans, validation of the digests,
interruptions, snapshots of the roots, volumes."""

import dataclasses
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from conftest import TreeBuilder
from support import (
    SETTLED_NS,
    Fifo,
    HardLink,
    Symlink,
    Unreadable,
    child_env,
    skip_if_root,
)

import pydfm.catalog
import pydfm.volumes
from pydfm.catalog import Catalog, CatalogError
from pydfm.core import Analysis
from pydfm.devices import ReadPolicy
from pydfm.report import format_scan
from pydfm.rules import Rules
from pydfm.scan import Hooks, Mount, read_mounts
from pydfm.volumes import identify_volume

COMMON = {"common.txt": "common content\n", "other.txt": "other content\n"}

ONE_READER = ReadPolicy(readers=1)
"""The files read one at a time, in scan order."""


def settled() -> int:
    """A clock for which the files just written are not racy (see support.SETTLED_NS)."""
    return time.time_ns() + SETTLED_NS


class Reads:  # pylint: disable=too-few-public-methods
    """Records the files read by the scans that use :attr:`hooks`."""

    def __init__(self, clock: Callable[[], int] = settled) -> None:
        self.paths: list[str] = []
        self.hooks = Hooks(before_open=self.paths.append, clock=clock)

    def names(self) -> list[str]:
        """The base names of the files read since the last call."""
        names = sorted(os.path.basename(path) for path in self.paths)
        self.paths.clear()
        return names


@pytest.fixture(name="catalog")
def catalog_fixture(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Catalog]:
    """A catalog in a directory of its own (never inside the trees)."""
    with Catalog(tmp_path_factory.mktemp("catalog") / "catalog.sqlite") as catalog:
        yield catalog


def claimed(analysis: Analysis, base: Path, *paths: str) -> bool:
    """Whether ``paths`` (relative to ``base``) are in the same group of ``analysis``."""
    wanted = {str(base / path) for path in paths}
    return any(wanted <= {member.path for member in group.members} for group in analysis.groups)


# INCREMENTAL RESCANS (I6) ####################################################


def test_unchanged_files_are_not_read_again(tree: TreeBuilder, catalog: Catalog) -> None:
    base = tree({"P1": COMMON, "P2": {**COMMON, "x": "x"}, "empty": b""})
    reads = Reads()
    first = catalog.scan([base], hooks=reads.hooks)
    assert reads.names() == ["common.txt", "common.txt", "other.txt", "other.txt"], "x: unique"
    assert first.reused_files == 0
    second = catalog.scan([base], hooks=reads.hooks)
    assert reads.names() == []
    assert (second.reused_files, second.reused_bytes) == (4, 58)
    assert claimed(catalog.analyze([base]), base, "P1/common.txt", "P2/common.txt")


def test_rehash_reads_everything(tree: TreeBuilder, catalog: Catalog) -> None:
    base = tree({"P1": COMMON})
    reads = Reads()
    catalog.scan([base], hooks=reads.hooks, mode="inventory")
    reads.names()
    catalog.scan([base], hooks=reads.hooks, mode="inventory", rehash=True)
    assert reads.names() == ["common.txt", "other.txt"]


def test_racy_files_are_read_again(tree: TreeBuilder, catalog: Catalog) -> None:
    """A file read within RACY_MARGIN_NS of its last change may change again without any
    change of its times (coarse timestamps): its digest is not reused."""
    base = tree({"a": "a"})
    now = Reads(clock=time.time_ns)
    catalog.scan([base], hooks=now.hooks, mode="inventory")
    catalog.scan([base], hooks=now.hooks, mode="inventory")
    assert now.names() == ["a", "a"], "just written: read at each scan"
    later = Reads(clock=lambda: time.time_ns() + 10 * 10**9)
    catalog.scan([base], hooks=later.hooks, mode="inventory")
    assert later.names() == ["a"], "the digest of a racy read is never reused"
    catalog.scan([base], hooks=now.hooks, mode="inventory")
    assert now.names() == [], "read long enough after its last change"


def _wait_for_the_next_tick(path: Path) -> None:
    """Wait until a change of ``path`` would get a later ctime than its current one."""
    ctime = path.stat().st_ctime_ns
    probe = path.parent / ".probe"
    for _ in range(100):
        probe.write_bytes(b"")
        if probe.stat().st_ctime_ns > ctime:
            break
        time.sleep(0.005)
    probe.unlink()


def test_file_rewritten_with_its_times_restored_is_read_again(
    tree: TreeBuilder, catalog: Catalog
) -> None:
    """A9: same size, same mtime (a tag editor "preserving" times, touch -r, cp -p): the ctime
    changes, so the digest is not reused."""
    base = tree({"P1": {"song.mp3": "tags v1 + audio"}, "P2": {"song.mp3": "tags v1 + audio"}})
    reads = Reads()
    catalog.scan([base], hooks=reads.hooks)
    assert claimed(catalog.analyze([base]), base, "P1", "P2")
    song = base / "P2" / "song.mp3"
    before = song.stat()
    _wait_for_the_next_tick(song)
    song.write_text("tags v2 + audio")
    os.utime(song, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = song.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert after.st_ctime_ns != before.st_ctime_ns
    reads.names()
    catalog.scan([base], hooks=reads.hooks)
    assert reads.names() == ["song.mp3"]
    assert not claimed(catalog.analyze([base]), base, "P1", "P2")


def test_interrupted_scan_resumes(tree: TreeBuilder, catalog: Catalog) -> None:
    base = tree({name: name * 10 for name in "abcde"})
    reads = Reads()

    def interrupt_at_c(path: str) -> None:
        reads.paths.append(path)
        if path.endswith("/c"):
            raise KeyboardInterrupt

    hooks = Hooks(before_open=interrupt_at_c, clock=settled)
    with pytest.raises(KeyboardInterrupt):
        catalog.scan([base], hooks=hooks, policy=ONE_READER)
    assert reads.names() == ["a", "b", "c"]
    analysis = catalog.analyze([base])
    assert [issue.kind for issue in analysis.issues] == ["not-in-catalog"], "no snapshot"
    catalog.scan([base], hooks=reads.hooks, policy=ONE_READER)
    assert reads.names() == ["c", "d", "e"]
    db = sqlite3.connect(catalog.path)
    assert [row[0] for row in db.execute("SELECT status FROM scan ORDER BY id")] == [
        "interrupted",
        "complete",
    ]


CRASHING_SCAN = """
import os, sys, time
import pydfm.catalog
from pydfm.catalog import Catalog
from pydfm.devices import ReadPolicy
from pydfm.scan import Hooks

pydfm.catalog.CHECKPOINT_SECONDS = 0
def crash_at_c(path):
    if path.endswith("/c"):
        os._exit(9)
clock = lambda: time.time_ns() + int(sys.argv[3])
hooks = Hooks(before_open=crash_at_c, clock=clock)
Catalog(sys.argv[1]).scan([sys.argv[2]], hooks=hooks, policy=ReadPolicy(readers=1))
"""


def test_crashed_scan_resumes_from_its_last_checkpoint(tree: TreeBuilder, catalog: Catalog) -> None:
    """I9: a crash loses at most the digests of the last CHECKPOINT_SECONDS."""
    base = tree({name: name * 10 for name in "abcde"})
    command = [sys.executable, "-c", CRASHING_SCAN, catalog.path, str(base), str(SETTLED_NS)]
    completed = subprocess.run(command, env=child_env(), capture_output=True, check=False)
    assert completed.returncode == 9, completed.stderr
    reads = Reads()
    catalog.scan([base], hooks=reads.hooks, policy=ONE_READER)
    assert reads.names() == ["c", "d", "e"]


def _stable_inodes(path: Path) -> bool:
    info = identify_volume(str(path), read_mounts())
    return info.uuid is not None


@pytest.mark.parametrize("keyed_by_inode", [True, False], ids=["inode", "path"])
def test_moved_files(
    tree: TreeBuilder, catalog: Catalog, monkeypatch: pytest.MonkeyPatch, keyed_by_inode: bool
) -> None:
    """The files of a moved directory keep their inode and times: they are not read again
    where inode numbers are stable. A moved or renamed file is read again anyway: Linux
    updates its ctime, which validates the digests (decision 5)."""
    base = tree({"inbox": {"a": "a" * 10, "b": "b" * 10}, "photos": {}})
    if keyed_by_inode and not _stable_inodes(base):
        pytest.skip("no file-system UUID here")
    fstype = identify_volume(str(base), read_mounts()).fstype
    monkeypatch.setattr(pydfm.volumes, "STABLE_INODES", {fstype} if keyed_by_inode else set())
    reads = Reads()
    catalog.scan([base], hooks=reads.hooks)
    reads.names()
    _wait_for_the_next_tick(base / "inbox" / "b")
    (base / "inbox").rename(base / "old")
    (base / "old" / "b").rename(base / "photos" / "2026.jpg")
    catalog.scan([base], hooks=reads.hooks)
    assert reads.names() == (["2026.jpg"] if keyed_by_inode else ["2026.jpg", "a"])


# SNAPSHOTS ####################################################################


def _roots(catalog: Catalog) -> list[str]:
    return [
        os.fsdecode(row[0])
        for row in sqlite3.connect(catalog.path).execute("SELECT path FROM root ORDER BY path")
    ]


def test_rescan_of_a_subtree_replaces_it(tree: TreeBuilder, catalog: Catalog) -> None:
    base = tree({"P1": COMMON, "P2": COMMON})
    reads = Reads()
    catalog.scan([base], hooks=reads.hooks)
    assert claimed(catalog.analyze([base]), base, "P1", "P2")
    (base / "P2" / "new.txt").write_text("fresh content!\n")  # The size of common.txt.
    reads.names()
    catalog.scan([base / "P2"], hooks=reads.hooks)
    assert reads.names() == ["new.txt"]
    assert _roots(catalog) == [str(base)]
    analysis = catalog.analyze([base])
    assert not claimed(analysis, base, "P1", "P2")
    assert claimed(analysis, base, "P1/common.txt", "P2/common.txt")
    [root] = analysis.roots
    assert root.scanned_ns is not None and root.updated_ns is not None


def test_scan_of_an_outer_root_replaces_the_inner_ones(tree: TreeBuilder, catalog: Catalog) -> None:
    base = tree({"P1": COMMON, "P2": COMMON})
    catalog.scan([base / "P1"], hooks=Reads().hooks)
    catalog.scan([base / "P2"], hooks=Reads().hooks)
    assert _roots(catalog) == [str(base / "P1"), str(base / "P2")]
    catalog.scan([base], hooks=Reads().hooks)
    assert _roots(catalog) == [str(base)]
    analysis = catalog.analyze()
    assert [group.members[0].path for group in analysis.groups] == [str(base / "P1")]


def test_directory_moved_between_two_scans_is_not_its_own_duplicate(
    tree: TreeBuilder, catalog: Catalog
) -> None:
    """Scanning ``b`` again after moving ``a/x`` into it leaves the old ``a/x`` in the
    snapshot: the same directory twice, never a duplicate of itself."""
    base = tree({"a": {"x": COMMON, "y": "y"}, "b": {"z": "z"}})
    catalog.scan([base], hooks=Reads().hooks)
    (base / "a" / "x").rename(base / "b" / "x")
    catalog.scan([base / "b"], hooks=Reads().hooks)
    analysis = catalog.analyze([base])
    assert not claimed(analysis, base, "a/x", "b/x")
    assert not claimed(analysis, base, "a/x/common.txt", "b/x/common.txt")
    assert analysis.partial
    assert [issue.kind for issue in analysis.issues] == ["alias"]


def test_file_moved_between_two_scans_is_not_its_own_duplicate(
    tree: TreeBuilder, catalog: Catalog
) -> None:
    base = tree({"a": {"song.mp3": "song", "y": "y"}, "b": {"z": "z"}})
    catalog.scan([base], hooks=Reads().hooks)
    _wait_for_the_next_tick(base / "a" / "song.mp3")
    (base / "a" / "song.mp3").rename(base / "b" / "song.mp3")
    catalog.scan([base / "b"], hooks=Reads().hooks)
    analysis = catalog.analyze([base])
    assert not claimed(analysis, base, "a/song.mp3", "b/song.mp3")
    assert analysis.partial, "the same inode with other times: one of them is out of date"


def test_directory_changed_during_its_scan_keeps_its_entries(
    tree: TreeBuilder, catalog: Catalog
) -> None:
    """A directory found changed once its subtree is scanned is stored with its entries and
    their issues, as the scan saw them."""
    base = tree({"P1": COMMON, "P2": {**COMMON, "x": "x"}})

    def change_p2(path: str) -> None:
        if path == str(base / "P2" / "x"):
            _wait_for_the_next_tick(base / "P2" / "x")  # Its probe is in P2.
            (base / "P2" / "x").unlink()
            (base / "P2" / "new").write_text("new")

    hooks = Hooks(before_stat=change_p2, clock=settled)
    catalog.scan([base], hooks=hooks)
    loaded = catalog.analyze([base])
    assert str(base / "P2" / "common.txt") in loaded.tree.paths()
    assert sorted((issue.path, issue.kind) for issue in loaded.issues) == [
        (str(base / "P2"), "changed"),
        (str(base / "P2" / "x"), "vanished"),
    ]
    assert claimed(loaded, base, "P1/common.txt", "P2/common.txt")


def test_another_volume_at_the_path_of_a_root(
    tree: TreeBuilder, catalog: Catalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The paths of a root whose disk is unplugged may now lead to another file system: the
    report says that its root is not mounted there."""
    base = tree({"backup": {"P1": COMMON}, "home": {"P2": COMMON}})
    catalog.scan([base], hooks=Reads().hooks)
    other = dataclasses.replace(identify_volume(str(base), read_mounts()), key="uuid:other")
    monkeypatch.setattr(pydfm.catalog, "identify_volume", lambda path, mounts: other)
    analysis = catalog.analyze()
    assert [root.mounted for root in analysis.roots] == [False]
    assert claimed(analysis, base, "backup", "home")


def test_volume_mounted_elsewhere_keeps_its_catalog(
    tree: TreeBuilder, catalog: Catalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Volumes are identified by UUID, paths stored relative to the file system: a disk
    mounted at another place is the same volume (decision 6)."""
    base = tree({"m1": {"P1": COMMON, "P2": COMMON}})
    if not _stable_inodes(base):
        pytest.skip("no file-system UUID here")

    def mounted_at(point: Path) -> None:
        mount = Mount(device="8:17", root="/data", point=str(point), fstype="ext4", source="")
        monkeypatch.setattr(pydfm.catalog, "read_mounts", lambda: [mount])

    mounted_at(base / "m1")
    reads = Reads()
    catalog.scan([base / "m1"], hooks=reads.hooks)
    reads.names()
    (base / "m1").rename(base / "m2")
    mounted_at(base / "m2")
    catalog.scan([base / "m2"], hooks=reads.hooks)
    assert reads.names() == []
    assert _roots(catalog) == [str(base / "m2")]
    assert claimed(catalog.analyze(), base, "m2/P1", "m2/P2")


def test_unplugged_volume_is_still_known(tree: TreeBuilder, catalog: Catalog) -> None:
    """A root that does not exist any more stays in the catalog (forget removes it)."""
    base = tree({"backup": {"P1": COMMON}, "home": {"P2": COMMON, "x": "x"}})
    catalog.scan([base / "backup", base / "home"], hooks=Reads().hooks)
    (base / "backup").rename(base / "elsewhere")
    analysis = catalog.analyze()
    assert claimed(analysis, base, "backup/P1", "home/P2")
    assert [root.mounted for root in analysis.roots] == [False, True]
    [location] = catalog.locate([base / "home" / "P2"])
    assert [(copy.path, copy.mounted) for copy in location.copies] == [
        (str(base / "backup" / "P1"), False)
    ]
    assert catalog.forget([base / "backup"]) == [str(base / "backup")]
    assert not catalog.analyze().groups


# EXCLUDES #####################################################################


def test_excluded_entries_make_their_directories_incomplete(
    tree: TreeBuilder, catalog: Catalog
) -> None:
    base = tree({"P1": {**COMMON, ".git": {"x": "1"}}, "P2": {**COMMON, ".git": {"x": "2"}}})
    reads = Reads()
    catalog.scan([base], exclude=[".git"], hooks=reads.hooks)
    assert "x" not in reads.names(), "neither stat'ed nor read"
    analysis = catalog.analyze([base])
    assert not claimed(analysis, base, "P1", "P2")
    assert claimed(analysis, base, "P1/common.txt", "P2/common.txt")
    assert not analysis.partial
    assert sorted((issue.path, issue.kind) for issue in analysis.issues) == [
        (str(base / "P1" / ".git"), "excluded"),
        (str(base / "P2" / ".git"), "excluded"),
    ]


def test_the_catalog_is_never_scanned(tree: TreeBuilder) -> None:
    base = tree({"P1": COMMON})
    with Catalog(base / "catalog.sqlite") as catalog:
        result = catalog.scan([base], hooks=Reads().hooks)
    excluded = {(issue.path, issue.detail) for issue in result.tree.issues}
    assert (str(base / "catalog.sqlite"), "the pydfm catalog") in excluded


# WHERE ######################################################################


@skip_if_root
def test_locate(tree: TreeBuilder, catalog: Catalog) -> None:
    base = tree(
        {
            "a": {"f": "content", "link": HardLink("a/f")},
            "b": {"g": "content"},
            "locked": Unreadable({"f": "content"}),
            "empty": {"e": b""},
            "sym": Symlink("a"),
            "fifo": Fifo(),
        }
    )
    try:
        catalog.scan([base], hooks=Reads().hooks)
    finally:
        (base / "locked").chmod(0o700)
    paths = ["a/f", "locked", "empty", "fifo", "sym"]
    locations = catalog.locate([base / path for path in paths])
    assert [location.state for location in locations] == [
        "ok",
        "incomplete",
        "empty",
        "not-compared",
        "ok",
    ]
    assert locations[4].path == str(base / "a"), "symbolic links given are followed"
    copies = {copy.path: (copy.same_data, copy.names_differ) for copy in locations[0].copies}
    assert copies == {str(base / "a" / "link"): (True, True), str(base / "b" / "g"): (False, True)}
    assert locations[0].found
    with pytest.raises(CatalogError, match="not in the catalog"):
        catalog.locate([base / "missing"])


# RULES OF THE SCANS (PLAN.md 2.3.10) #########################################


def test_rules_of_the_scans_are_recorded(tree: TreeBuilder, catalog: Catalog) -> None:
    """Each snapshot records the rules of its scans: those of a scan replacing a part of it
    are merged (every ignore rule, the atomic rules common to both)."""
    base = tree({"A": {"sub": {"x": "x"}, "y": "y"}})
    hooks = Reads().hooks
    catalog.scan([base / "A"], ignore=["*.tmp", "__pycache__/"], atomic=["*.lib/"], hooks=hooks)
    rules = Rules(("*.tmp", "__pycache__/"), ("*.lib/",))
    assert [root.rules for root in catalog.analyze().roots] == [rules]
    assert catalog.scan([base / "A" / "sub"], ignore=["*.bak"], hooks=hooks).rules == Rules(
        ("*.bak",)
    )
    [root] = catalog.analyze().roots
    assert (root.path, root.rules) == (str(base / "A"), Rules(("*.tmp", "__pycache__/", "*.bak")))
    catalog.scan([base / "A"], hooks=hooks)
    assert [root.rules for root in catalog.analyze().roots] == [Rules()]


def test_ignored_files_of_other_snapshots_are_not_read(tree: TreeBuilder, catalog: Catalog) -> None:
    """A scan reads neither the files that its rules ignore, nor those of the other snapshots
    (here, one of the size of a file scanned)."""
    base = tree({"A": {"__pycache__": {"x.pyc": "1234567890"}}, "B": {"b.bin": "abcdefghij"}})
    reads = Reads()
    catalog.scan([base / "A"], ignore=["__pycache__/"], hooks=reads.hooks)
    catalog.scan([base / "B"], ignore=["__pycache__/"], hooks=reads.hooks)
    assert reads.names() == []
    catalog.scan([base / "B"], hooks=reads.hooks)
    assert reads.names() == ["b.bin", "x.pyc"], "compared without the rule"


def test_inventory_reads_the_ignored_files(tree: TreeBuilder, catalog: Catalog) -> None:
    base = tree({"P": {"__pycache__": {"x.pyc": "pyc"}, "a": "a"}})
    reads = Reads()
    catalog.scan([base / "P"], mode="inventory", ignore=["__pycache__/"], hooks=reads.hooks)
    assert reads.names() == ["a", "x.pyc"]


@skip_if_root
def test_issues_of_ignored_entries_do_not_make_a_scan_partial(
    tree: TreeBuilder, catalog: Catalog
) -> None:
    base = tree({"P": {".mypy_cache": Unreadable({"x": "x"}), "a": "a"}})
    result = catalog.scan([base / "P"], ignore=[".mypy_cache/"], hooks=Reads().hooks)
    assert [issue.kind for issue in result.tree.issues] == ["unreadable"]
    assert (result.issues, result.partial) == ([], False)
    assert "ERROR" not in format_scan(result)
    assert catalog.scan([base / "P"], hooks=Reads().hooks).partial


TAG = "Signature: 8a477f597d28d172789f06886806bc55\n# A cache.\n"


def test_cache_tags_are_recorded(tree: TreeBuilder, catalog: Catalog) -> None:
    """A scan with the rule of the cache directories reads the tags and records the directories
    holding a valid one in its snapshot; a scan without it does not read them."""
    base = tree({"A": {"cache": {"CACHEDIR.TAG": TAG, "x": "x"}, "y": "y"}})
    reads = Reads()
    catalog.scan([base / "A"], ignore_cache_tags=True, hooks=reads.hooks)
    assert reads.names() == ["CACHEDIR.TAG"]
    loaded = catalog.load()
    assert [loaded.path(index) for index in loaded.tagged] == [str(base / "A" / "cache")]
    assert [root.rules for root in catalog.analyze().roots] == [Rules(ignore_cache_tags=True)]
    catalog.scan([base / "A"], hooks=reads.hooks)
    assert reads.names() == ["x", "y"]  # x was ignored: never read, of the size of y.
    assert catalog.load().tagged == set()


def test_cache_rule_of_the_scans_merged(tree: TreeBuilder, catalog: Catalog) -> None:
    """A snapshot partly scanned again keeps the rule of the cache directories only if both
    scans had it: the rule also says that the tags were read."""
    base = tree({"A": {"sub": {"x": "x"}, "y": "y"}})
    hooks = Reads().hooks
    catalog.scan([base / "A"], ignore_cache_tags=True, hooks=hooks)
    catalog.scan([base / "A" / "sub"], ignore_cache_tags=True, hooks=hooks)
    assert [root.rules for root in catalog.analyze().roots] == [Rules(ignore_cache_tags=True)]
    catalog.scan([base / "A" / "sub"], hooks=hooks)
    assert [root.rules for root in catalog.analyze().roots] == [Rules()]
    catalog.scan([base / "A" / "sub"], ignore_cache_tags=True, hooks=hooks)
    assert [root.rules for root in catalog.analyze().roots] == [Rules()]


def test_cache_directories_of_other_snapshots_are_not_read(
    tree: TreeBuilder, catalog: Catalog
) -> None:
    """With the rule, a scan reads neither the files of its cache directories, nor those of the
    cache directories of the other snapshots (here, one of the size of a file scanned)."""
    base = tree(
        {"A": {"target": {"CACHEDIR.TAG": TAG, "x.o": "1234567890"}}, "B": {"b": "abcdefghij"}}
    )
    reads = Reads()
    catalog.scan([base / "A"], ignore_cache_tags=True, hooks=reads.hooks)
    catalog.scan([base / "B"], ignore_cache_tags=True, hooks=reads.hooks)
    assert reads.names() == ["CACHEDIR.TAG"]
    catalog.scan([base / "B"], hooks=reads.hooks)
    assert reads.names() == ["b", "x.o"], "compared without the rule"


def test_catalog_of_version_2_is_upgraded(tree: TreeBuilder, tmp_path: Path) -> None:
    """Its scans ignored nothing."""
    base = tree({"P1": {"a": "aa"}, "P2": {"a": "aa"}})
    path = tmp_path / "v2.sqlite"
    with Catalog(path) as catalog:
        catalog.scan([base], hooks=Reads().hooks)
    db = sqlite3.connect(path)
    db.executescript("ALTER TABLE root DROP COLUMN rules; PRAGMA user_version = 2;")
    db.close()
    with pytest.raises(CatalogError, match="has version 2, this pydfm reads version 3"):
        Catalog(path, readonly=True)
    with Catalog(path) as catalog:
        assert [root.rules for root in catalog.analyze().roots] == [Rules()]
        assert claimed(catalog.analyze(), base, "P1", "P2")
    with Catalog(path, readonly=True) as catalog:
        assert catalog.analyze().roots[0].scanned_ns is not None


# THE DATABASE #################################################################


def test_readonly_catalog(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite"
    with pytest.raises(CatalogError, match="no catalog at"):
        Catalog(path, readonly=True)
    Catalog(path).close()
    with Catalog(path, readonly=True) as catalog:
        with pytest.raises(CatalogError, match="read-only"):
            catalog.scan([tmp_path])
    assert sorted(os.listdir(tmp_path)) == ["catalog.sqlite"]


def test_not_a_catalog(tmp_path: Path) -> None:
    other = tmp_path / "other.sqlite"
    sqlite3.connect(other).execute("CREATE TABLE t (x)").connection.commit()
    with pytest.raises(CatalogError, match="not a pydfm catalog"):
        Catalog(other)
    newer = tmp_path / "newer.sqlite"
    Catalog(newer).close()
    db = sqlite3.connect(newer)
    db.execute("PRAGMA user_version = 99")
    db.close()
    with pytest.raises(CatalogError, match="has version 99"):
        Catalog(newer)


def test_default_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert Catalog.default_path() == str(tmp_path / "pydfm" / "catalog.sqlite")
    monkeypatch.setenv("XDG_DATA_HOME", "relative")  # Ignored (XDG Base Directory).
    monkeypatch.setenv("HOME", str(tmp_path))
    assert Catalog.default_path() == str(tmp_path / ".local/share/pydfm/catalog.sqlite")


def test_identify_volume(tmp_path: Path) -> None:
    info = identify_volume(str(tmp_path), read_mounts())
    assert info.key.startswith(("uuid:", "mount:"))
    assert info.fs_path(info.mount_point) == info.mount_root
    assert identify_volume(str(tmp_path), None).key.startswith(("uuid:", "dev:"))
