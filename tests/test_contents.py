"""Tests of the I/O funnel, of the scan modes and of the readers (PLAN.md 2.3.2, 2.4, decision
5; modules ``pydfm.contents`` and ``pydfm.devices``)."""

import os
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import TreeBuilder
from support import SETTLED_NS

import pydfm.devices
import pydfm.scan
from pydfm.catalog import Catalog
from pydfm.contents import physical_offset, read_contents
from pydfm.core import Analysis, Classes, analyze, analyze_tree
from pydfm.devices import PROFILES, Device, ReadPolicy, device_of, physical_disks
from pydfm.scan import Hooks, Kind, Mount, Status, Tree, scan

ONE_READER = ReadPolicy(readers=1)


def settled() -> int:
    """A clock for which the files just written are not racy (see support.SETTLED_NS)."""
    return time.time_ns() + SETTLED_NS


class Reads:
    """Records the files opened (by base name) by the scans that use :attr:`hooks`."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.lock = threading.Lock()
        self.hooks = Hooks(before_open=self.record, clock=settled)

    def record(self, path: str) -> None:
        """Called by the readers (possibly from several threads)."""
        with self.lock:
            self.paths.append(os.path.basename(path))

    def counts(self) -> Counter[str]:
        """How many times each file was opened since the last call."""
        counts = Counter(self.paths)
        self.paths.clear()
        return counts


@pytest.fixture(name="catalog")
def catalog_fixture(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Catalog]:
    """A catalog in a directory of its own (never inside the trees)."""
    with Catalog(tmp_path_factory.mktemp("catalog") / "catalog.sqlite") as catalog:
        yield catalog


@pytest.fixture(name="small_blocks")
def small_blocks_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Heads and tails of 4 bytes, and only files of up to 8 bytes read whole at once: the
    partial reads of large files, with tiny files."""
    monkeypatch.setattr(pydfm.scan, "PARTIAL_BLOCK", 4)
    monkeypatch.setattr("pydfm.contents.PARTIAL_BLOCK", 4)
    for kind, profile in list(PROFILES.items()):
        monkeypatch.setitem(PROFILES, kind, pydfm.devices.Profile(profile.readers, 0))


def claimed(analysis: Analysis, base: Path, *paths: str, verified: bool = True) -> bool:
    """Whether ``paths`` (relative to ``base``) are in the same group of ``analysis``."""
    wanted = {str(base / path) for path in paths}
    return any(
        wanted <= {member.path for member in group.members} and group.verified == verified
        for group in analysis.groups
    )


# THE FUNNEL (2.3.2) ###########################################################


def test_files_of_a_unique_size_are_not_read(tree: TreeBuilder) -> None:
    base = tree({"a": "same", "b": "same", "c": "diff", "unique": "unique size", "empty": b""})
    reads = Reads()
    analysis = analyze([base], hooks=reads.hooks)
    assert reads.counts() == {"a": 1, "b": 1, "c": 1}, "small files: read whole, once"
    assert claimed(analysis, base, "a", "b")
    assert not analysis.partial
    stats = analysis.stats
    assert (stats.read_files, stats.unique_files, stats.unverified_files) == (3, 1, 0)
    assert not analysis.classes.incomplete[analysis.tree.find(0, ["unique"]) or 0]


@pytest.mark.usefixtures("small_blocks")
def test_large_files_are_compared_by_their_head_and_tail_first(tree: TreeBuilder) -> None:
    base = tree(
        {
            "a": "HEADxxxxxxTAIL",
            "b": "HEADxxxxxxTAIL",
            "c": "HEADyyyyyyTAIL",  # Same head and tail: read in full, different.
            "d": "XXXXxxxxxxTAIL",  # Another head: never read in full.
            "small1": "12345678",  # Not larger than head + tail: read whole at once.
            "small2": "12345679",
        }
    )
    reads = Reads()
    analysis = analyze([base], hooks=reads.hooks)
    assert reads.counts() == {"a": 2, "b": 2, "c": 2, "d": 1, "small1": 1, "small2": 1}
    assert claimed(analysis, base, "a", "b")
    assert [len(group.members) for group in analysis.groups] == [2]
    assert analysis.stats.unique_files == 1  # d
    assert not analysis.partial


@pytest.mark.usefixtures("small_blocks")
def test_funnel_in_a_catalog_reads_nothing_again(tree: TreeBuilder, catalog: Catalog) -> None:
    base = tree({"a": "HEADxxxxxxTAIL", "b": "HEADxxxxxxTAIL", "d": "XXXXxxxxxxTAIL"})
    reads = Reads()
    first = catalog.scan([base], hooks=reads.hooks)
    assert reads.counts() == {"a": 2, "b": 2, "d": 1}
    assert (first.tree.read_files, first.tree.partial_files) == (2, 3)
    catalog.scan([base], hooks=reads.hooks)
    assert not reads.counts(), "the partial digests are reused too"
    analysis = catalog.analyze([base])
    assert claimed(analysis, base, "a", "b")
    assert (analysis.stats.read_files, analysis.stats.unique_files) == (2, 1)


def test_unresolved_files_are_unverified_never_unique() -> None:
    """The analysis alone (without reading): what the digests known establish, and nothing
    more."""
    tree = Tree()
    root = tree.append(-1, "/r", Kind.DIRECTORY)
    files = {}

    def add(parent: int, name: str, size: int, partial: bytes | None) -> None:
        index = tree.append(parent, name, Kind.FILE)
        tree.size[index], tree.ino[index] = size, index
        if partial is not None:
            tree.partial[index] = partial.ljust(16, b"\0")
        files[tree.path(index)] = index

    add(root, "unique-size", 10, None)  # Unique by its size.
    add(root, "p1", 20, b"1")  # Unique by its partial digest.
    add(root, "p2", 20, b"2")
    for name in ("d1", "d2"):  # Same sizes and partial digests, no digests: may be copies.
        directory = tree.append(root, name, Kind.DIRECTORY)
        add(directory, "same", 30, b"3")
        tree.close(directory)
    add(root, "missing", 40, b"4")  # The partial digest of the other one is unknown.
    add(root, "unknown", 40, None)
    tree.close(root)
    classes = Classes(tree)
    unverified = {os.path.relpath(path, "/r") for path, i in files.items() if classes.unverified[i]}
    assert unverified == {"d1/same", "d2/same", "missing", "unknown"}
    assert not any(classes.incomplete), "unverified is not incomplete"
    assert classes.unverified[root]
    analysis = analyze_tree(tree)
    assert analysis.partial
    assert [issue.kind for issue in analysis.issues] == ["not-hashed"]
    [group] = analysis.groups  # The files are implied by their directories.
    assert [member.path for member in group.members] == ["/r/d1", "/r/d2"]
    assert not group.verified and not analysis.found


# MODES (decision 5) ###########################################################


def test_preview_reads_nothing_and_verifies_nothing(tree: TreeBuilder, catalog: Catalog) -> None:
    common = {"x.txt": "content x\n", "y.txt": "content y\n", "z": "zz"}
    base = tree({"P1": common, "P2": common, "P3": {"x.txt": "content z\n"}})
    reads = Reads()
    result = catalog.scan([base], mode="preview", hooks=reads.hooks)
    assert not reads.counts()
    assert [root.mode for root in result.tree.roots] == ["preview"]
    analysis = catalog.analyze([base])
    assert not analysis.found
    assert claimed(analysis, base, "P1", "P2", verified=False)
    assert not claimed(analysis, base, "P1/x.txt", "P3/x.txt", verified=True)
    assert analysis.partial
    assert [root.mode for root in analysis.roots] == ["preview"]
    # Upgraded to an analysis: only the files of a shared size are read.
    catalog.scan([base], mode="analysis", hooks=reads.hooks)
    assert reads.counts() == {"x.txt": 3, "y.txt": 2, "z": 2}
    analysis = catalog.analyze([base])
    assert claimed(analysis, base, "P1", "P2") and not analysis.partial


def test_inventory_reads_everything_once(tree: TreeBuilder, catalog: Catalog) -> None:
    base = tree({"P1": {"a": "aa", "unique": "unique"}, "P2": {"a": "aa"}})
    reads = Reads()
    catalog.scan([base], hooks=reads.hooks)
    assert reads.counts() == {"a": 2}
    catalog.scan([base], mode="inventory", hooks=reads.hooks)
    assert reads.counts() == {"unique": 1}, "an analysis is upgraded incrementally"
    assert catalog.analyze().stats.unique_files == 0


def test_inventory_directories_and_mode_of_a_splice(tree: TreeBuilder, catalog: Catalog) -> None:
    base = tree({"backup": {"P": {"a": "unique a"}}, "home": {"a": "unique b"}})
    catalog.scan([base / "backup", base / "home"], inventory=[str(base / "backup")])
    db = sqlite3.connect(catalog.path)
    modes = dict(db.execute("SELECT CAST(path AS TEXT), mode FROM root").fetchall())
    assert modes == {str(base / "backup"): "inventory", str(base / "home"): "analysis"}
    catalog.scan([base / "backup" / "P"], mode="preview")
    modes = dict(db.execute("SELECT CAST(path AS TEXT), mode FROM root").fetchall())
    assert modes[str(base / "backup")] == "preview", "the weakest mode of its parts"


# OTHER SNAPSHOTS OF THE CATALOG ###############################################


def test_files_of_other_snapshots_are_read_to_be_compared(
    tree: TreeBuilder, catalog: Catalog
) -> None:
    """Scanned one after the other, two trees are compared as if scanned together: a file of
    the first one, unique when it was scanned, is read when the second one has its size."""
    base = tree({"A": {"f": "same content", "g": "other A"}, "B": {"f2": "same content"}})
    reads = Reads()
    catalog.scan([base / "A"], hooks=reads.hooks)
    assert not reads.counts()
    result = catalog.scan([base / "B"], hooks=reads.hooks)
    assert reads.counts() == {"f": 1, "f2": 1}
    assert result.other_files == 1
    analysis = catalog.analyze()
    assert claimed(analysis, base, "A/f", "B/f2")
    assert not analysis.partial
    # The digest is in the snapshot of A: nothing is read again, a report of A alone is exact.
    catalog.scan([base / "B"], hooks=reads.hooks)
    assert not reads.counts()
    assert not catalog.analyze([base / "A"]).partial


def test_files_of_an_unplugged_volume_stay_unverified(tree: TreeBuilder, catalog: Catalog) -> None:
    """Decision 5: an analyzed volume that is not mounted any more cannot establish anything
    about the files of its sizes; an inventoried one can."""
    base = tree(
        {
            "analyzed": {"f": "content 1"},
            "inventoried": {"g": "content 22"},
            "home": {"f": "content 1", "g": "content 22"},
        }
    )
    catalog.scan([base / "analyzed"], hooks=Reads().hooks)
    catalog.scan([base / "inventoried"], mode="inventory", hooks=Reads().hooks)
    (base / "analyzed").rename(base / "unplugged1")
    (base / "inventoried").rename(base / "unplugged2")
    reads = Reads()
    catalog.scan([base / "home"], hooks=reads.hooks)
    assert reads.counts() == {"f": 1, "g": 1}
    analysis = catalog.analyze()
    assert claimed(analysis, base, "inventoried/g", "home/g")
    assert analysis.partial
    [issue] = [issue for issue in analysis.issues if issue.kind == "not-hashed"]
    assert issue.path == str(base / "analyzed")
    [location] = catalog.locate([base / "home" / "f"])
    assert (location.state, location.found, location.unverified) == ("ok", False, 1)
    [location] = catalog.locate([base / "home" / "g"])
    assert (location.found, location.unverified) == (True, 0)


def test_catalog_of_version_1_is_upgraded(tree: TreeBuilder, tmp_path: Path) -> None:
    """Its roots are inventories (every file was hashed), its digests stay valid."""
    base = tree({"P1": {"a": "aa", "u": "unique"}, "P2": {"a": "aa"}})
    path = tmp_path / "v1.sqlite"
    with Catalog(path) as catalog:
        catalog.scan([base], mode="inventory", hooks=Reads().hooks)
    db = sqlite3.connect(path)
    db.executescript(  # Back to the schema of version 1 (phase 2).
        """
        ALTER TABLE root DROP COLUMN rules;
        ALTER TABLE root DROP COLUMN mode;
        ALTER TABLE node DROP COLUMN partial;
        CREATE TABLE content_v1 (
            volume_id INTEGER NOT NULL REFERENCES volume (id), ident BLOB NOT NULL,
            ino INTEGER NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
            ctime_ns INTEGER NOT NULL, algo TEXT NOT NULL, digest BLOB NOT NULL,
            hashed_ns INTEGER NOT NULL, PRIMARY KEY (volume_id, ident)
        ) STRICT, WITHOUT ROWID;
        INSERT INTO content_v1 SELECT volume_id, ident, ino, size, mtime_ns, ctime_ns, algo,
            digest, hashed_ns FROM content;
        DROP TABLE content;
        ALTER TABLE content_v1 RENAME TO content;
        PRAGMA user_version = 1;
        """
    )
    db.close()
    with pytest.raises(pydfm.catalog.CatalogError, match="a scan upgrades it"):
        Catalog(path, readonly=True)
    reads = Reads()
    with Catalog(path) as catalog:
        assert [root.mode for root in catalog.analyze().roots] == ["inventory"]
        catalog.scan([base], hooks=reads.hooks)
        assert reads.counts() == {"a": 2}, "the partial digests of a shared size"
        assert claimed(catalog.analyze(), base, "P1/a", "P2/a")


# READERS (2.4) ##############################################################


@pytest.fixture(name="processes")
def processes_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every read in reader processes, by batches of 4 files."""
    monkeypatch.setattr("pydfm.contents.PARALLEL_MIN_FILES", 0)
    monkeypatch.setattr("pydfm.contents.BATCH_FILES", 4)


@pytest.mark.usefixtures("processes")
def test_interruption_while_reading_in_processes(tree: TreeBuilder, catalog: Catalog) -> None:
    """A Ctrl-C (or any exception) raised while reading stops every reader, and the scan
    resumes later."""
    base = tree({f"f{i:02}": f"{i:08}" for i in range(40)})
    seen: list[str] = []

    def interrupt(path: str) -> None:
        seen.append(path)
        if len(seen) == 20:
            raise KeyboardInterrupt

    hooks = Hooks(before_open=interrupt, clock=settled)
    with pytest.raises(KeyboardInterrupt):
        catalog.scan([base], hooks=hooks, policy=ReadPolicy(readers=2))
    reads = Reads()
    catalog.scan([base], hooks=reads.hooks, policy=ReadPolicy(readers=2))
    assert 20 < sum(reads.counts().values()) < 40, "the batches read before are kept"
    analysis = catalog.analyze([base])
    assert not analysis.partial and analysis.stats.read_files == 40


@pytest.mark.usefixtures("processes", "small_blocks")
@pytest.mark.parametrize("device_type", ["hdd", "ssd", "nvme"])
def test_every_device_type_gives_the_same_analysis(tree: TreeBuilder, device_type: str) -> None:
    files = {f"f{i}": f"HEAD{i % 7:010}TAIL" for i in range(30)}
    files |= {f"g{i}": f"HEAD{i:010}TAIL" for i in range(5)}
    files |= {"locked": "HEAD0000000000TAIL"}
    base = tree({"P1": files, "P2": files})
    (base / "P2" / "locked").chmod(0)
    try:
        expected = analyze([base], policy=ONE_READER)
        actual = analyze([base], policy=ReadPolicy(device_type=device_type, readers=3))
    finally:
        (base / "P2" / "locked").chmod(0o600)
    assert actual.groups == expected.groups
    assert actual.stats == expected.stats
    assert actual.issues == expected.issues
    assert (actual.tree.read_files, actual.tree.partial_files) == (
        expected.tree.read_files,
        expected.tree.partial_files,
    )
    if os.geteuid() != 0:
        assert [issue.kind for issue in actual.issues] == ["unreadable"]


def test_physical_offset(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(os.urandom(8192))
    os.sync()
    offset = physical_offset(str(path))
    assert offset is None or offset >= 0  # None where FIEMAP is not supported.
    assert physical_offset(str(tmp_path / "missing")) is None


def test_read_contents_records_failures_on_every_link(tree: TreeBuilder) -> None:
    base = tree({"a": "same", "b": "same"})
    os.link(base / "a", base / "c")
    scanned = scan([base])
    (base / "a").chmod(0)
    try:
        read_contents(scanned, policy=ONE_READER)
    finally:
        (base / "a").chmod(0o600)
    statuses = {name: scanned.status[index] for index, name in enumerate(scanned.name)}
    if os.geteuid() != 0:
        assert statuses["a"] == statuses["c"] == Status.UNREADABLE
    assert statuses["b"] == Status.OK


# DEVICES ######################################################################


def _fake_sys(base: Path, disks: dict[str, str], layers: dict[str, list[str]]) -> Path:
    """A fake ``/sys``: ``disks`` (name: rotational) with a partition ``NAME1`` each, and
    ``layers`` (dm-N: its slaves); devices 8:N for the partitions, 254:N for the layers."""
    sys_dir = base / "sys"
    devices = sys_dir / "devices"
    (sys_dir / "dev" / "block").mkdir(parents=True)
    (sys_dir / "block").mkdir()
    for number, (disk, rotational) in enumerate(disks.items()):
        disk_dir = devices / disk
        (disk_dir / "queue").mkdir(parents=True)
        (disk_dir / "queue" / "rotational").write_text(f"{rotational}\n")
        (disk_dir / "removable").write_text("1\n" if disk.startswith("usb") else "0\n")
        part = disk_dir / f"{disk}1"
        part.mkdir()
        (part / "partition").write_text("1\n")
        (sys_dir / "block" / disk).symlink_to(disk_dir)
        (sys_dir / "dev" / "block" / f"8:{number}").symlink_to(part)
        (devices / f"{disk}1-link").symlink_to(part)
    for number, (layer, slaves) in enumerate(layers.items()):
        layer_dir = devices / layer
        (layer_dir / "slaves").mkdir(parents=True)
        for slave in slaves:
            target = devices / slave if slave in layers else devices / f"{slave}-link"
            (layer_dir / "slaves" / slave).symlink_to(target)
        (sys_dir / "dev" / "block" / f"254:{number}").symlink_to(layer_dir)
    return sys_dir


def _mount(device: str, fstype: str = "ext4", source: str = "/dev/x") -> Mount:
    return Mount(device=device, root="/", point="/data", fstype=fstype, source=source)


def test_device_kinds(tmp_path: Path) -> None:
    sys_dir = _fake_sys(
        tmp_path,
        {"sda": "1", "sdb": "0", "nvme0n1": "0", "usbdisk": "0"},
        {"dm-0": ["sda1", "nvme0n11"], "dm-1": ["dm-0"], "dm-2": ["nvme0n11"]},
    )
    kinds = {
        device: device_of(_mount(device), str(sys_dir)).kind
        for device in ["8:0", "8:1", "8:2", "254:0", "254:1", "254:2"]
    }
    assert kinds == {
        "8:0": "hdd",
        "8:1": "ssd",
        "8:2": "nvme",
        "254:0": "hdd",  # LVM over an SSD and a hard disk: the slowest sets the pace.
        "254:1": "hdd",  # dm-crypt over LVM.
        "254:2": "nvme",
    }
    assert device_of(_mount("254:1"), str(sys_dir)).disks == ("nvme0n1", "sda")
    assert device_of(_mount("8:3"), str(sys_dir)).removable
    assert not device_of(_mount("8:2"), str(sys_dir)).removable
    assert device_of(_mount("0:42", "overlay", "overlay"), str(sys_dir)).kind == "unknown"
    assert device_of(None).kind == "unknown"
    assert physical_disks(str(tmp_path / "missing")) is None


def test_read_policy_overrides_the_device() -> None:
    nvme = Device("nvme", ("nvme0n1",), readers=16, whole_max=1 << 20)
    hdd = ReadPolicy(device_type="hdd").apply(nvme)
    assert (hdd.kind, hdd.readers, hdd.disks) == ("hdd", 1, ("nvme0n1",))
    assert ReadPolicy(readers=3).apply(nvme).readers == 3
    assert nvme.pool == ("nvme0n1",) and Device("unknown", ()).pool is None
