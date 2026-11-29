# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""The catalog: a SQLite database remembering the scans (PLAN.md, 2.5, 2.6 and I6).

Usage::

    from pydfm.catalog import Catalog
    from pydfm.report import format_text

    with Catalog(Catalog.default_path()) as catalog:
        catalog.scan(["/path/to/tree", "/media/backup"])
        print(format_text(catalog.analyze()))

It holds:

- the *volumes* (:mod:`pydfm.volumes`), identified by their file-system UUID, so that a disk
  mounted elsewhere is still recognized: roots are stored by their path in the file system;
- a *snapshot* of every root scanned: its entries (``node``), keyed by their path relative to
  the root with the names joined by NUL bytes, so that the order of the keys is the preorder
  of the tree and a subtree is a range of keys. A scan replaces the snapshots of the roots it
  covers, and the part of a larger root that it scans again;
- the *contents* hashed (``content``): the digest of every file read, with the facts it was
  read with, keyed by inode where inode numbers are stable (the files of a moved directory
  are not read again) and by path elsewhere. A digest is reused only when the inode, size,
  ``mtime_ns`` and ``ctime_ns`` are unchanged (``ctime`` cannot be set from user space) and
  the file was not *racy*: its times were older than the moment it was read by more than
  :data:`RACY_MARGIN_NS`, since a change within the same clock tick keeps the times (Linux
  6.12 timestamps are coarse). The digests are committed at least every
  :data:`CHECKPOINT_SECONDS` while files are read, so that an interrupted scan resumes.

The analysis (:meth:`Catalog.analyze`) loads snapshots into a :class:`~pydfm.scan.Tree` and
runs :func:`~pydfm.core.analyze_tree` on it: the analyzed trees are not touched. The claims
are exact as of the scans, which may have been made at different times (each root shows its
scan time). An inconsistency between snapshots taken at different times (a directory moved
between the scans of two roots: twice in the catalog) makes the entries concerned incomplete,
never duplicates of themselves.
"""

__all__ = ["CHECKPOINT_SECONDS", "RACY_MARGIN_NS", "Catalog", "CatalogError", "ScanResult"]

import contextlib
import hashlib
import json
import os
import sqlite3
import struct
import time
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass

from pydfm import __version__
from pydfm.core import Analysis, Location, analyze_tree, locate
from pydfm.scan import (
    HASH_NAME,
    NO_HOOKS,
    Excludes,
    Hooks,
    Issue,
    Kind,
    Mount,
    Root,
    Status,
    Tree,
    files_to_hash,
    read_contents,
    read_mounts,
    scan,
)
from pydfm.volumes import VolumeInfo, anonymous_volume, identify_volume

RACY_MARGIN_NS = 3 * 10**9
"""A digest is reused only if the file had not changed for this long when it was read: more
than a clock tick of Linux, and than the 2-second times of FAT."""

CHECKPOINT_SECONDS = 2.0
"""The digests computed are committed at least this often during a scan."""

SCHEMA_VERSION = 1
APPLICATION_ID = 0x7079_6466  # "pydf"

_SCHEMA = """
CREATE TABLE volume (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,
    uuid TEXT,
    fstype TEXT NOT NULL,
    source TEXT NOT NULL,
    mount_point TEXT NOT NULL,
    mount_root TEXT NOT NULL,
    stable_inodes INTEGER NOT NULL,
    seen_ns INTEGER NOT NULL
) STRICT;
CREATE TABLE scan (
    id INTEGER PRIMARY KEY,
    started_ns INTEGER NOT NULL,
    finished_ns INTEGER,
    status TEXT NOT NULL,
    roots TEXT NOT NULL,
    options TEXT NOT NULL,
    version TEXT NOT NULL,
    entries INTEGER NOT NULL DEFAULT 0,
    read_files INTEGER NOT NULL DEFAULT 0,
    read_bytes INTEGER NOT NULL DEFAULT 0,
    reused_files INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE TABLE root (
    id INTEGER PRIMARY KEY,
    volume_id INTEGER NOT NULL REFERENCES volume (id),
    fs_path BLOB NOT NULL,
    path BLOB NOT NULL,
    scan_id INTEGER NOT NULL REFERENCES scan (id),
    scanned_ns INTEGER NOT NULL,
    updated_ns INTEGER,
    issues TEXT NOT NULL,
    UNIQUE (volume_id, fs_path)
) STRICT;
CREATE TABLE node (
    root_id INTEGER NOT NULL REFERENCES root (id),
    key BLOB NOT NULL,
    kind INTEGER NOT NULL,
    status INTEGER NOT NULL,
    volume_id INTEGER NOT NULL REFERENCES volume (id),
    ino INTEGER NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    ctime_ns INTEGER NOT NULL,
    extra BLOB,
    digest BLOB,
    detail TEXT,
    PRIMARY KEY (root_id, key)
) STRICT, WITHOUT ROWID;
CREATE TABLE content (
    volume_id INTEGER NOT NULL REFERENCES volume (id),
    ident BLOB NOT NULL,
    ino INTEGER NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    ctime_ns INTEGER NOT NULL,
    algo TEXT NOT NULL,
    digest BLOB NOT NULL,
    hashed_ns INTEGER NOT NULL,
    PRIMARY KEY (volume_id, ident)
) STRICT, WITHOUT ROWID;
"""

_NODE_COLUMNS = "key, kind, status, volume_id, ino, size, mtime_ns, ctime_ns, extra, digest, detail"


class CatalogError(Exception):
    """The catalog cannot be used as asked (missing, of another version, unknown path...)."""


# KEYS AND VALUES ##############################################################


def _subtree(key: bytes) -> tuple[str, tuple[bytes, ...]]:
    """A ``WHERE`` clause (and its parameters) selecting the node ``key`` and its subtree."""
    if not key:
        return "", ()
    return " AND (key = ? OR (key >= ? AND key < ?))", (key, key + b"\0", key + b"\1")


def _signed(value: int) -> int:
    """An unsigned 64-bit integer as SQLite stores it (signed)."""
    return value - (1 << 64) if value >= 1 << 63 else value


def _unsigned(value: int) -> int:
    return value + (1 << 64) if value < 0 else value


def _inside(path: bytes, directory: bytes) -> bool:
    return path.startswith(directory.rstrip(b"/") + b"/") and path != directory


def _relative_key(path: bytes, directory: bytes) -> bytes:
    """The key of ``path`` relative to ``directory`` (equal to it, or inside it)."""
    if path == directory:
        return b""
    return path[len(directory.rstrip(b"/")) + 1 :].replace(b"/", b"\0")


def _covers(key: bytes, other: bytes) -> bool:
    """Whether the key ``other`` is the key ``key`` or one of its ancestors."""
    return other in (b"", key) or key.startswith(other + b"\0")


@dataclass(frozen=True)
class _Volume:
    id: int
    info: VolumeInfo


@dataclass(frozen=True)
class _RootRow:  # pylint: disable=too-many-instance-attributes
    id: int
    volume_id: int
    volume_key: str
    fs_path: bytes
    path: bytes
    scanned_ns: int
    updated_ns: int | None
    issues: tuple[Issue, ...]

    @property
    def display(self) -> str:
        """Its path at its last scan."""
        return os.fsdecode(self.path)


type _Found = tuple[_RootRow, bytes]
"""A root of the catalog, and the key of an entry in it."""


@dataclass(frozen=True)
class ScanResult:
    """What :meth:`Catalog.scan` did."""

    tree: Tree
    """The entries scanned (with the digests, read or reused)."""
    reused_files: int
    """Files (inodes) whose digest came from the catalog, without being read."""
    reused_bytes: int
    catalog: str

    @property
    def partial(self) -> bool:
        """Whether some entries could not be scanned (see the issues)."""
        return any(issue.is_error for issue in self.tree.issues)


def _ident(tree: Tree, index: int, volume: _Volume) -> bytes:
    """The key of the content of the file ``index`` in its volume: its inode where inode
    numbers are stable, a digest of its path elsewhere (128 bits: a collision would also need
    the same inode, size and times to be harmful)."""
    if volume.info.stable_inodes:
        return b"i" + tree.ino[index].to_bytes(8, "big")
    path = os.fsencode(volume.info.fs_path(tree.path(index)))
    return b"p" + hashlib.sha256(path).digest()[:16]


def _still_valid(row: tuple[int, int, int, int, str, int], tree: Tree, index: int) -> bool:
    """Whether a digest computed with the facts of ``row`` is valid for the file ``index``:
    same inode, size and times (I6), same hash, and not racy."""
    ino, size, mtime_ns, ctime_ns, algo, hashed_ns = row
    facts = (tree.ino[index], tree.size[index], tree.mtime_ns[index], tree.ctime_ns[index])
    return (
        (_unsigned(ino), size, mtime_ns, ctime_ns) == facts
        and algo == HASH_NAME
        and max(mtime_ns, ctime_ns) < hashed_ns - RACY_MARGIN_NS
    )


# CATALOG ######################################################################


class Catalog:
    """A pydfm catalog (a SQLite database file, or ``:memory:``).

    A missing catalog is created, unless ``readonly``: then it must exist, and no SQL
    statement can change it (``PRAGMA query_only``; it is still opened for writing when
    allowed, so that SQLite removes its ``-wal`` and ``-shm`` files when closing it). Only
    :meth:`scan` and :meth:`forget` write to it; the analyzed trees are only read.
    """

    def __init__(self, path: str | os.PathLike[str], *, readonly: bool = False) -> None:
        self.path = os.fspath(path)
        self.readonly = readonly
        in_memory = self.path == ":memory:"
        if not in_memory and readonly and not os.path.exists(self.path):
            raise CatalogError(f"no catalog at {self.path}: scan some directories first")
        if not in_memory and not readonly:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), mode=0o700, exist_ok=True)
        try:
            if readonly and not in_memory and not os.access(self.path, os.W_OK):
                uri = f"file:{os.path.abspath(self.path)}?mode=ro"
                self._db = sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)
            else:
                self._db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            self._setup()
            if readonly:
                self._db.execute("PRAGMA query_only = ON")
        except sqlite3.DatabaseError as error:
            raise CatalogError(f"cannot open the catalog {self.path}: {error}") from error

    @staticmethod
    def default_path() -> str:
        """``$XDG_DATA_HOME/pydfm/catalog.sqlite`` (``~/.local/share/pydfm/catalog.sqlite``)."""
        data_home = os.environ.get("XDG_DATA_HOME", "")
        if not os.path.isabs(data_home):
            data_home = os.path.join(os.path.expanduser("~"), ".local", "share")
        return os.path.join(data_home, "pydfm", "catalog.sqlite")

    def _setup(self) -> None:
        db = self._db
        db.execute("PRAGMA foreign_keys = ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        application_id = db.execute("PRAGMA application_id").fetchone()[0]
        if version == 0 and application_id == 0:
            if self.readonly:
                raise CatalogError(f"{self.path} is not a pydfm catalog")
            db.execute("PRAGMA journal_mode = WAL")
            with self._transaction():
                if db.execute("SELECT count(*) FROM sqlite_schema").fetchone()[0]:
                    if db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
                        raise CatalogError(f"{self.path} is not a pydfm catalog")
                else:  # Created now (or by another process meanwhile, just above).
                    for statement in _SCHEMA.split(";"):
                        if statement.strip():
                            db.execute(statement)
                    db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif application_id != APPLICATION_ID:
            raise CatalogError(f"{self.path} is not a pydfm catalog")
        elif version != SCHEMA_VERSION:
            raise CatalogError(
                f"the catalog {self.path} has version {version}, this pydfm reads version "
                f"{SCHEMA_VERSION}"
            )
        db.execute("PRAGMA synchronous = NORMAL")

    def close(self) -> None:
        """Close the database."""
        self._db.close()

    def __enter__(self) -> "Catalog":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield self._db
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def own_files(self) -> frozenset[str]:
        """The files of the catalog (never scanned)."""
        if self.path == ":memory:":
            return frozenset()
        path = os.path.realpath(self.path)
        return frozenset([path, *(path + suffix for suffix in ("-wal", "-shm", "-journal"))])

    # SCAN #####################################################################

    def scan(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        roots: Sequence[str | os.PathLike[str]],
        *,
        cross_mounts: bool = False,
        exclude: Sequence[str] = (),
        rehash: bool = False,
        hooks: Hooks = NO_HOOKS,
    ) -> ScanResult:
        """Scan the trees at ``roots`` into the catalog (they are only read).

        Only the files that are new, changed, or racy are read, unless ``rehash``. The
        entries matching the ``exclude`` patterns (:class:`~pydfm.scan.Excludes`) are not
        scanned. On an interruption (``KeyboardInterrupt``), the digests computed so far stay
        in the catalog and the snapshots are left as they were.
        """
        if self.readonly:
            raise CatalogError("the catalog is open read-only")
        given = [os.fspath(root) for root in roots]
        options = {"cross_mounts": cross_mounts, "exclude": list(exclude), "rehash": rehash}
        started = hooks.clock()
        with self._transaction() as db:
            cursor = db.execute(
                "INSERT INTO scan (started_ns, status, roots, options, version)"
                " VALUES (?, 'running', ?, ?, ?)",
                (started, json.dumps(given), json.dumps(options), __version__),
            )
        scan_id = int(cursor.lastrowid or 0)
        run = _ScanRun(self, scan_id, started, hooks)
        try:
            result = run.run(given, cross_mounts, Excludes(exclude, self.own_files()), rehash)
        except BaseException as error:
            status = "interrupted" if isinstance(error, KeyboardInterrupt) else "failed"
            with contextlib.suppress(sqlite3.Error):
                run.flush()  # The digests computed so far: the next scan resumes.
                self._finish(scan_id, status, hooks.clock())
            raise
        self._finish(scan_id, "partial" if result.partial else "complete", hooks.clock(), result)
        if self.path != ":memory:":
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return result

    def _finish(
        self, scan_id: int, status: str, now: int, result: ScanResult | None = None
    ) -> None:
        counts = (0, 0, 0, 0, 0)
        if result is not None:
            tree = result.tree
            errors = sum(issue.is_error for issue in tree.issues)
            counts = (len(tree), tree.read_files, tree.read_bytes, errors, result.reused_files)
        with self._transaction() as db:
            db.execute(
                "UPDATE scan SET finished_ns = ?, status = ?, entries = ?, read_files = ?,"
                " read_bytes = ?, errors = ?, reused_files = ? WHERE id = ?",
                (now, status, *counts, scan_id),
            )

    def _volume_id(self, info: VolumeInfo, now: int) -> int:
        fields = asdict(info) | {"stable_inodes": int(info.stable_inodes), "now": now}
        row = self._db.execute(
            "INSERT INTO volume (key, uuid, fstype, source, mount_point, mount_root,"
            " stable_inodes, seen_ns) VALUES (:key, :uuid, :fstype, :source, :mount_point,"
            " :mount_root, :stable_inodes, :now) ON CONFLICT (key) DO UPDATE SET"
            " fstype = :fstype, source = :source, mount_point = :mount_point,"
            " mount_root = :mount_root, stable_inodes = :stable_inodes, seen_ns = :now"
            " RETURNING id",
            fields,
        ).fetchone()
        return int(row[0])

    def _roots(self) -> list[_RootRow]:
        rows = self._db.execute(
            "SELECT root.id, volume_id, volume.key, fs_path, path, scanned_ns, updated_ns, issues"
            " FROM root JOIN volume ON volume.id = volume_id ORDER BY path"
        ).fetchall()
        return [
            _RootRow(
                id=row[0],
                volume_id=row[1],
                volume_key=row[2],
                fs_path=row[3],
                path=row[4],
                scanned_ns=row[5],
                updated_ns=row[6],
                issues=tuple(Issue(**issue) for issue in json.loads(row[7])),
            )
            for row in rows
        ]

    def _has_node(self, root_id: int, key: bytes) -> bool:
        query = "SELECT 1 FROM node WHERE root_id = ? AND key = ?"
        return self._db.execute(query, (root_id, key)).fetchone() is not None

    def _delete_root(self, root_id: int) -> None:
        self._db.execute("DELETE FROM node WHERE root_id = ?", (root_id,))
        self._db.execute("DELETE FROM root WHERE id = ?", (root_id,))

    # ANALYSIS #################################################################

    def load(self, paths: Sequence[str | os.PathLike[str]] | None = None) -> Tree:
        """The snapshots of ``paths`` (directories scanned, or inside a root scanned), or of
        every root of the catalog, as a tree whose files have their digests."""
        return self._load(paths)[0]

    def analyze(self, paths: Sequence[str | os.PathLike[str]] | None = None) -> Analysis:
        """The duplicates among ``paths`` (or the whole catalog), as of their scans."""
        return analyze_tree(self.load(paths))

    def locate(self, paths: Sequence[str | os.PathLike[str]]) -> list[Location]:
        """Every copy, in the whole catalog, of the contents of each path of ``paths``.

        Raise :class:`CatalogError` for a path that the catalog does not know.
        """
        targets = self._find_all(paths)
        tree, indexes = self._load(None)
        analysis = analyze_tree(tree)
        locations = []
        for path, (row, key) in zip(paths, targets):
            names = [os.fsdecode(name) for name in key.split(b"\0")] if key else []
            index = tree.find(indexes[row.id], names)
            if index is None:  # Below an alias found when loading.
                raise CatalogError(f"{os.fspath(path)} is not in the analysis (see the errors)")
            locations.append(locate(analysis, index))
        return locations

    def forget(self, paths: Sequence[str | os.PathLike[str]]) -> list[str]:
        """Remove the roots at ``paths`` from the catalog (whole roots only: removing a part of
        a snapshot would make its directories look smaller than they are)."""
        targets = self._find_all(paths)
        for path, (row, key) in zip(paths, targets):
            if key:
                raise CatalogError(
                    f"{os.fspath(path)} is inside the root {row.display}: only whole roots can "
                    "be forgotten"
                )
        with self._transaction():
            for row, _ in targets:
                self._delete_root(row.id)
        return [row.display for row, _ in targets]

    def _find_all(self, paths: Sequence[str | os.PathLike[str]]) -> list[_Found]:
        mounts = read_mounts()
        rows = self._roots()
        found = []
        for path in paths:
            target = self._find(os.fspath(path), rows, mounts)
            if target is None:
                raise CatalogError(f"{os.fspath(path)} is not in the catalog")
            found.append(target)
        return found

    def _find(self, path: str, rows: list[_RootRow], mounts: list[Mount] | None) -> _Found | None:
        """The root holding ``path`` and the key of ``path`` in it (``None`` if unknown).

        An existing path is found by its volume, then by the paths of the roots at their last
        scan (a volume not mounted any more).
        """
        real = os.path.realpath(path)
        candidates = _by_volume(real, rows, mounts) if os.path.lexists(real) else []
        if not candidates:
            real_bytes = os.fsencode(real)
            candidates = [
                (row, _relative_key(real_bytes, row.path))
                for row in rows
                if row.path == real_bytes or _inside(real_bytes, row.path)
            ]
        for row, key in sorted(candidates, key=lambda item: -len(item[0].fs_path)):
            if self._has_node(row.id, key):
                return row, key
        return None

    def _load(  # pylint: disable=too-many-locals
        self, paths: Sequence[str | os.PathLike[str]] | None
    ) -> tuple[Tree, dict[int, int]]:
        """The tree of ``paths`` (or of every root), and the entry of every root loaded whole."""
        rows = self._roots()
        loader = _Loader(self._db)
        tree = loader.tree
        mounts = read_mounts()
        if paths is None:
            for row in rows:
                index = loader.load(row, b"", row.display)
                mounted = _mounted(row.display, row, b"", mounts)
                tree.roots.append(_loaded_root(row.display, row.display, row, index, mounted))
            return loader.finish(), loader.indexes
        given = [os.fspath(path) for path in paths]
        found = [self._find(path, rows, mounts) for path in given]
        displays = [os.path.realpath(path) for path in given]
        for position, (path, display, target) in enumerate(zip(given, displays, found)):
            covering = _covering(position, found)
            if target is None:
                tree.roots.append(Root(path, display, "error"))
                detail = "not in the catalog: scan it first"
                tree.issues.append(Issue(display, "not-in-catalog", detail))
            elif covering is not None:
                relation = "same-directory" if found[covering] == target else "inside"
                tree.roots.append(Root(path, display, relation, other=displays[covering]))
            else:
                index = loader.load(target[0], target[1], display)
                mounted = _mounted(display, target[0], target[1], mounts)
                tree.roots.append(_loaded_root(path, display, target[0], index, mounted))
        return loader.finish(), loader.indexes


def _by_volume(real: str, rows: list[_RootRow], mounts: list[Mount] | None) -> list[_Found]:
    """The roots holding the existing path ``real``, found by its volume."""
    directory = real if os.path.isdir(real) else os.path.dirname(real)
    info = identify_volume(directory, mounts)
    fs_path = os.fsencode(info.fs_path(directory))
    if directory != real:
        fs_path = os.path.join(fs_path, os.fsencode(os.path.basename(real)))
    return [
        (row, _relative_key(fs_path, row.fs_path))
        for row in rows
        if row.volume_key == info.key and (row.fs_path == fs_path or _inside(fs_path, row.fs_path))
    ]


def _covering(position: int, found: Sequence[_Found | None]) -> int | None:
    """The requested path that covers the one at ``position``: the outermost one holding it,
    or the first one that is the same."""
    target = found[position]
    if target is None:
        return None
    row, key = target
    best, best_length = None, 0
    for other, other_target in enumerate(found):
        if other_target is None or other_target[0].id != row.id or other == position:
            continue
        other_key = other_target[1]
        covers = other < position if other_key == key else _covers(key, other_key)
        if covers and (best is None or len(other_key) < best_length):
            best, best_length = other, len(other_key)
    return best


def _mounted(display: str, row: _RootRow, key: bytes, mounts: list[Mount] | None) -> bool:
    """Whether the entry ``key`` of the root ``row`` is on its volume at ``display`` now."""
    if not os.path.isdir(display):
        return False
    return any(found == key for _, found in _by_volume(display, [row], mounts))


def _loaded_root(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    path: str, display: str, row: _RootRow, index: int, mounted: bool
) -> Root:
    return Root(
        path,
        display,
        "scanned",
        node=index,
        scanned_ns=row.scanned_ns,
        updated_ns=row.updated_ns,
        mounted=mounted,
    )


# STORING A SCAN ###############################################################


class _ScanRun:  # pylint: disable=too-many-instance-attributes
    """One scan into a catalog: walk, reuse the digests known, read the others, store."""

    def __init__(self, catalog: Catalog, scan_id: int, started: int, hooks: Hooks) -> None:
        self.catalog = catalog
        self.db = catalog._db  # pylint: disable=protected-access
        self.scan_id = scan_id
        self.started = started
        self.hooks = hooks
        self.tree = Tree()
        self.volumes: list[_Volume] = []
        self.rows: list[tuple[object, ...]] = []
        """Digests computed and not committed yet."""
        self.last = time.monotonic()

    def run(
        self, roots: list[str], cross_mounts: bool, excludes: Excludes, rehash: bool
    ) -> ScanResult:
        """Scan ``roots`` and store them."""
        mounts = read_mounts()
        hooks = self.hooks
        self.tree = scan(
            roots, cross_mounts=cross_mounts, hooks=hooks, mounts=mounts, excludes=excludes
        )
        self.volumes = self._volumes(mounts)
        reused_files, reused_bytes = (0, 0) if rehash else self._reuse()
        read_contents(self.tree, hooks, self.add)
        self.flush()
        self._store()
        return ScanResult(self.tree, reused_files, reused_bytes, self.catalog.path)

    def _volume(self, info: VolumeInfo) -> _Volume:
        return _Volume(
            self.catalog._volume_id(info, self.started), info  # pylint: disable=protected-access
        )  # pylint: disable=protected-access

    def _volumes(self, mounts: list[Mount] | None) -> list[_Volume]:
        """The volume of every entry of the tree (recorded in the catalog)."""
        tree = self.tree
        by_device: dict[int, _Volume] = {}
        with self.catalog._transaction():  # pylint: disable=protected-access
            for device, index in tree.devices.items():
                info = identify_volume(tree.path(index), mounts)
                if any(volume.info.key == info.key for volume in by_device.values()):
                    info = anonymous_volume(info, device)  # The same UUID: a cloned disk.
                by_device[device] = self._volume(info)
            volumes: list[_Volume] = []
            for index in range(len(tree)):
                volume = by_device.get(tree.dev[index])
                if volume is None:
                    parent = tree.parent[index]
                    if parent < 0:  # A root that could not be entered.
                        volume = self._volume(identify_volume(tree.path(index), mounts))
                    elif tree.kind[index] == Kind.FILE and tree.status[index] == Status.OK:
                        # A file on a device of its own (overlayfs without xino, a bind-mounted
                        # file entered with cross_mounts): keyed by path, never merged.
                        volume = self._volume(
                            anonymous_volume(volumes[parent].info, tree.dev[index])
                        )
                        by_device[tree.dev[index]] = volume
                    else:
                        volume = volumes[parent]
                volumes.append(volume)
        return volumes

    def _reuse(self) -> tuple[int, int]:
        """Set the digests that the catalog knows and that are still valid (I6)."""
        tree, files, size = self.tree, 0, 0
        query = (
            "SELECT ino, size, mtime_ns, ctime_ns, algo, hashed_ns, digest FROM content"
            " WHERE volume_id = ? AND ident = ?"
        )
        for index in files_to_hash(tree):
            volume = self.volumes[index]
            row = self.db.execute(query, (volume.id, _ident(tree, index, volume))).fetchone()
            if row is not None and _still_valid(row[:6], tree, index):
                tree.digest[index] = row[6]
                files += 1
                size += tree.size[index]
        return files, size

    def add(self, index: int, digest: bytes, hashed_ns: int) -> None:
        """Record the digest of the file ``index``, read from ``hashed_ns`` on (commit it if the
        last checkpoint is old enough)."""
        tree, volume = self.tree, self.volumes[index]
        facts = (tree.size[index], tree.mtime_ns[index], tree.ctime_ns[index])
        ident = _ident(tree, index, volume)
        self.rows.append(
            (volume.id, ident, _signed(tree.ino[index]), *facts, HASH_NAME, digest, hashed_ns)
        )
        if time.monotonic() - self.last >= CHECKPOINT_SECONDS:
            self.flush()

    def flush(self) -> None:
        """Commit the digests recorded (a checkpoint)."""
        self.last = time.monotonic()
        if not self.rows:
            return
        with self.catalog._transaction() as db:  # pylint: disable=protected-access
            db.executemany(
                "INSERT OR REPLACE INTO content (volume_id, ident, ino, size, mtime_ns, ctime_ns,"
                " algo, digest, hashed_ns) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self.rows,
            )
        self.rows = []

    def _store(self) -> None:
        """Replace the snapshots of what the tree covers, in one transaction: the roots that it
        covers are replaced, and so is the part of a root that it scanned again."""
        tree = self.tree
        aliases = json.dumps(
            [asdict(issue) for issue in tree.issues if issue.kind == "possible-alias"]
        )
        with self.catalog._transaction():  # pylint: disable=protected-access
            for root in tree.roots:
                if root.node is not None:
                    root_id, key = self._replace(root, aliases)
                    self.db.executemany(
                        f"INSERT INTO node (root_id, {_NODE_COLUMNS})"
                        f" VALUES ({', '.join('?' * 12)})",
                        _node_rows(tree, root.node, root_id, key, self.volumes),
                    )

    def _replace(self, root: Root, aliases: str) -> tuple[int, bytes]:
        """Remove what the scanned ``root`` replaces; return the root to store it in, and its
        key there."""
        catalog, node = self.catalog, root.node or 0
        volume = self.volumes[node]
        fs_path = os.fsencode(volume.info.fs_path(root.real_path))
        rows = [
            row
            for row in catalog._roots()  # pylint: disable=protected-access
            if row.volume_id == volume.id
        ]
        for row in rows:
            if row.fs_path == fs_path or _inside(row.fs_path, fs_path):
                catalog._delete_root(row.id)  # pylint: disable=protected-access
        outer = max(
            (row for row in rows if _inside(fs_path, row.fs_path)),
            key=lambda row: len(row.fs_path),
            default=None,
        )
        if outer is not None:
            key = _relative_key(fs_path, outer.fs_path)
            if self._can_splice(outer.id, key):
                where, parameters = _subtree(key)
                self.db.execute(
                    f"DELETE FROM node WHERE root_id = ?{where}", (outer.id, *parameters)
                )
                self.db.execute(
                    "UPDATE root SET updated_ns = ? WHERE id = ?", (self.started, outer.id)
                )
                return outer.id, key
        cursor = self.db.execute(
            "INSERT INTO root (volume_id, fs_path, path, scan_id, scanned_ns, issues)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (volume.id, fs_path, os.fsencode(root.real_path), self.scan_id, self.started, aliases),
        )
        return int(cursor.lastrowid or 0), b""

    def _can_splice(self, root_id: int, key: bytes) -> bool:
        """Whether the subtree ``key`` of a root can be replaced: its parent must be a
        directory entered by the scan of that root."""
        parent = key.rpartition(b"\0")[0]
        row = self.db.execute(
            "SELECT kind, status FROM node WHERE root_id = ? AND key = ?", (root_id, parent)
        ).fetchone()
        return row is not None and tuple(row) == (Kind.DIRECTORY, Status.OK)


def _node_rows(
    tree: Tree, top: int, root_id: int, prefix: bytes, volumes: list[_Volume]
) -> Iterator[tuple[object, ...]]:
    """The rows of the subtree of ``top``, with keys below ``prefix``."""
    keys: dict[int, bytes] = {top: prefix}
    for index in range(top, tree.end[top]):
        if index != top:
            parent_key = keys[tree.parent[index]]
            name = os.fsencode(tree.name[index])
            keys[index] = parent_key + b"\0" + name if parent_key else name
        kind = tree.kind[index]
        extra: bytes | None = None
        if kind == Kind.SYMLINK:
            extra = tree.target.get(index)
        elif kind == Kind.SPECIAL:
            extra = struct.pack(">IQ", *tree.special[index])
        digest = tree.digest.get(tree.first_link[index]) if kind == Kind.FILE else None
        facts = (tree.size[index], tree.mtime_ns[index], tree.ctime_ns[index])
        yield (
            root_id,
            keys[index],
            kind,
            tree.status[index],
            volumes[index].id,
            _signed(tree.ino[index]),
            *facts,
            extra,
            digest,
            tree.detail.get(index),
        )


# LOADING SNAPSHOTS ##############################################################


class _Loader:
    """Builds a :class:`~pydfm.scan.Tree` from snapshots."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.tree = Tree()
        self.indexes: dict[int, int] = {}
        """The entry of every root loaded whole, by root id."""
        self.inodes: dict[tuple[int, int], tuple[int, tuple[int, ...]]] = {}
        """Files by inode: their first entry and its facts (size and times)."""
        self.directories: dict[tuple[int, int], int] = {}
        """Directories by inode: the same directory loaded twice is an alias."""
        self.issues: set[Issue] = set()

    def load(  # pylint: disable=too-many-locals
        self, row: _RootRow, key: bytes, display: str
    ) -> int:
        """Load the node ``key`` of the root ``row`` and its subtree, shown at ``display``."""
        tree = self.tree
        where, parameters = _subtree(key)
        cursor = self.db.execute(
            f"SELECT {_NODE_COLUMNS} FROM node WHERE root_id = ?{where} ORDER BY key",
            (row.id, *parameters),
        )
        top = len(tree)
        stack: list[tuple[bytes, int]] = []  # The directories entered holding the next node.
        for node_key, kind, status, *facts, extra, digest, detail in cursor:
            if node_key == key:
                relative, parent, name = b"", -1, display
            else:
                relative = node_key[len(key) + 1 :] if key else node_key
                parent_key, _, name_bytes = relative.rpartition(b"\0")
                while stack and not _covers(relative, stack[-1][0]):
                    tree.close(stack.pop()[1])
                if not stack or stack[-1][0] != parent_key:
                    continue  # Below an entry that is not a directory entered: left out.
                parent, name = stack[-1][1], os.fsdecode(name_bytes)
            index = self._append(parent, name, (Kind(kind), Status(status)), facts, detail)
            self._set_content(index, extra, digest)
            # The children of a directory as scanned (also of one that changed during its
            # scan), but not of the second copy of a directory found when loading.
            alias = tree.status[index] == Status.ALIAS and status == Status.OK
            if kind == Kind.DIRECTORY and not alias:
                stack.append((relative, index))
        while stack:
            tree.close(stack.pop()[1])
        if not key:
            self.indexes[row.id] = top
        for issue in row.issues:
            if issue not in self.issues:
                self.issues.add(issue)
                tree.issues.append(issue)
        return top

    def _append(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
        self,
        parent: int,
        name: str,
        kind_status: tuple[Kind, Status],
        facts: list[int],
        detail: str | None,
    ) -> int:
        tree = self.tree
        kind, status = kind_status
        volume_id, ino, size, mtime_ns, ctime_ns = facts
        ino = _unsigned(ino)
        first_link, other = -1, -1
        if kind == Kind.FILE:
            other, other_facts = self.inodes.setdefault(
                (volume_id, ino), (len(tree), (size, mtime_ns, ctime_ns))
            )
            if other_facts == (size, mtime_ns, ctime_ns):
                first_link, other = other, -1  # A hard link (or the file itself).
        elif kind == Kind.DIRECTORY and status == Status.OK:
            other = self.directories.setdefault((volume_id, ino), len(tree))
            other = -1 if other == len(tree) else other
        index = tree.append_facts(
            parent, name, kind, Status.OK, (volume_id, ino, size, mtime_ns, ctime_ns), first_link
        )
        if status != Status.OK:
            tree.set_status(index, status, detail or "")
        elif other >= 0 and kind == Kind.DIRECTORY:
            # Both scanned through different roots: shown once, like the aliases of a scan.
            tree.set_status(index, Status.ALIAS, f"same directory as {tree.path(other)}")
        elif other >= 0:
            # The same inode with other times: moved or rewritten between the scans of their
            # roots (or the inode of a file deleted, reused): never a copy of anything.
            detail = f"same inode as {tree.path(other)}, scanned at another time: scan both again"
            tree.set_status(index, Status.CHANGED, detail)
        return index

    def _set_content(self, index: int, extra: bytes | None, digest: bytes | None) -> None:
        tree = self.tree
        kind = tree.kind[index]
        if kind == Kind.SYMLINK and extra is not None:
            tree.target[index] = extra
        elif kind == Kind.SPECIAL and extra is not None:
            tree.special[index] = struct.unpack(">IQ", extra)
        elif kind == Kind.FILE and digest is not None and tree.first_link[index] == index:
            tree.digest[index] = digest

    def finish(self) -> Tree:
        """The tree loaded."""
        tree = self.tree
        hashed = [index for index in tree.digest if tree.kind[index] == Kind.FILE]
        tree.read_files = len(hashed)
        tree.read_bytes = sum(tree.size[index] for index in hashed)
        return tree
