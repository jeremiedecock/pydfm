# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock
# pylint: disable=too-many-lines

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
- the *contents* hashed (``content``): the digest and the partial digest (head and tail) of
  every file read, with the facts it was read with, keyed by inode where inode numbers are
  stable (the files of a moved directory are not read again) and by path elsewhere. A digest
  is reused only when the inode, size, ``mtime_ns`` and ``ctime_ns`` are unchanged (``ctime``
  cannot be set from user space) and the file was not *racy*: its times were older than the
  moment it was read by more than :data:`RACY_MARGIN_NS`, since a change within the same
  clock tick keeps the times (Linux 6.12 timestamps are coarse). The digests are committed at
  least every :data:`CHECKPOINT_SECONDS` while files are read, so that an interrupted scan
  resumes.

A scan reads what the I/O funnel needs (:mod:`pydfm.contents`, decision 5): in ``analysis``
mode, the files whose size is shared with another file of the scan *or of the other
snapshots* (read too when their volume is mounted: their digests are added to their
snapshots), in ``inventory`` mode every file, in ``preview`` mode none. The files that the
rules of the scan ignore (PLAN.md 2.3.10), in the scan or in the other snapshots, are neither
read nor compared, but in ``inventory`` mode. Each snapshot records the mode and the rules it
was scanned with, and every file its hash state (no digest, partial, full); with the rule
``ignore_cache_tags``, the scan reads the ``CACHEDIR.TAG`` files, and each directory holding a
valid one is flagged in its snapshot.

The analysis (:meth:`Catalog.analyze`) loads snapshots into a :class:`~pydfm.scan.Tree` and
runs :func:`~pydfm.core.analyze_tree` on it: the analyzed trees are not touched. The claims
are exact as of the scans, which may have been made at different times (each root shows its
scan time). An inconsistency between snapshots taken at different times (a directory moved
between the scans of two roots: twice in the catalog) makes the entries concerned incomplete,
never duplicates of themselves.
"""

__all__ = ["CHECKPOINT_SECONDS", "RACY_MARGIN_NS", "Catalog", "CatalogError", "ScanResult"]

import contextlib
import dataclasses
import hashlib
import json
import os
import sqlite3
import struct
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass

from pydfm import __version__
from pydfm.contents import MODES, Externals, read_contents
from pydfm.core import (
    Analysis,
    Location,
    analyze_tree,
    files_to_read,
    issues_not_ignored,
    locate,
)
from pydfm.devices import DEFAULT_POLICY, Device, ReadPolicy, device_of
from pydfm.rules import IGNORED, NO_RULES, PLAIN, UNIT, Masks, Rules
from pydfm.scan import (
    HASH_NAME,
    NO_HOOKS,
    NO_STEPS,
    Excludes,
    Hooks,
    Issue,
    Kind,
    Mount,
    Patterns,
    Root,
    Status,
    Steps,
    Tree,
    files_to_hash,
    mount_of,
    normalize_pattern,
    partial_name,
    read_mounts,
    scan,
)
from pydfm.volumes import VolumeInfo, anonymous_volume, identify_volume

RACY_MARGIN_NS = 3 * 10**9
"""A digest is reused only if the file had not changed for this long when it was read: more
than a clock tick of Linux, and than the 2-second times of FAT."""

CHECKPOINT_SECONDS = 2.0
"""The digests computed are committed at least this often during a scan."""

SCHEMA_VERSION = 3
"""Version 2 fixes the parameters of the partial digests of the snapshots (``node.partial``
has no tag, unlike ``content.partial_algo``): changing :func:`~pydfm.scan.partial_name` needs a
new version that clears them, or files would be told apart by digests of other bytes. Version 3
records the rules of the scans of each snapshot (``root.rules``), and, since step 4b.4, the
directories holding a valid ``CACHEDIR.TAG`` (:data:`_TAGGED` in ``node.extra``, NULL for the
directories before: a scan without the rule ``ignore_cache_tags`` does not read the tags)."""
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
    mode TEXT NOT NULL,
    rules TEXT NOT NULL,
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
    partial BLOB,
    PRIMARY KEY (root_id, key)
) STRICT, WITHOUT ROWID;
CREATE TABLE content (
    volume_id INTEGER NOT NULL REFERENCES volume (id),
    ident BLOB NOT NULL,
    ino INTEGER NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    ctime_ns INTEGER NOT NULL,
    algo TEXT,
    digest BLOB,
    hashed_ns INTEGER NOT NULL,
    partial_algo TEXT,
    partial BLOB,
    PRIMARY KEY (volume_id, ident)
) STRICT, WITHOUT ROWID;
"""

_CONTENT_V2 = _SCHEMA[_SCHEMA.index("CREATE TABLE content") :].replace(
    "content (", "content_v2 (", 1
)

_MIGRATION_FROM_1 = f"""
ALTER TABLE root ADD COLUMN mode TEXT NOT NULL DEFAULT 'inventory';
ALTER TABLE node ADD COLUMN partial BLOB;
{_CONTENT_V2};
INSERT INTO content_v2 (volume_id, ident, ino, size, mtime_ns, ctime_ns, algo, digest, hashed_ns)
    SELECT volume_id, ident, ino, size, mtime_ns, ctime_ns, algo, digest, hashed_ns FROM content;
DROP TABLE content;
ALTER TABLE content_v2 RENAME TO content;
"""
"""Version 1 (phase 2) hashed every file: its roots are inventories."""

_NO_RULES_JSON = '{"ignore": [], "atomic": []}'

_MIGRATION_FROM_2 = f"""
ALTER TABLE root ADD COLUMN rules TEXT NOT NULL DEFAULT '{_NO_RULES_JSON}';
"""
"""Version 2 ignored nothing: its scans read what the funnel needed."""

_MIGRATIONS = {1: _MIGRATION_FROM_1, 2: _MIGRATION_FROM_2}
"""The statements upgrading a catalog from each version to the next one."""

_NODE_COLUMNS = (
    "key, kind, status, volume_id, ino, size, mtime_ns, ctime_ns, extra, digest, detail, partial"
)

_TAGGED = 1
"""The flag of a directory holding a valid ``CACHEDIR.TAG``, in its ``node.extra`` (a byte of
flags; NULL: none, or the tags were not read)."""


def _is_tagged(extra: bytes | None) -> bool:
    """Whether the ``extra`` of a directory flags it as tagged (:data:`_TAGGED`)."""
    return bool(extra and extra[0] & _TAGGED)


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
    mode: str = "inventory"
    rules: Rules = NO_RULES
    """The rules of its scans (merged, see :func:`_merged_rules`)."""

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
    other_files: int = 0
    """Files of other snapshots read to be compared with the files scanned."""
    masks: Masks | None = None
    """The entries of ``tree`` that the rules of the scan ignore or make atomic units (low
    level): the files ignored were not read, but in ``inventory`` mode."""

    @property
    def rules(self) -> Rules:
        """The rules of the scan, recorded with its snapshots."""
        return NO_RULES if self.masks is None else self.masks.rules

    @property
    def issues(self) -> list[Issue]:
        """The issues of the scan, but those of the entries that its rules ignore."""
        return self.tree.issues if self.masks is None else issues_not_ignored(self.tree, self.masks)

    @property
    def partial(self) -> bool:
        """Whether some entries could not be scanned (see the issues)."""
        return any(issue.is_error for issue in self.issues)


def _still_valid(row: tuple[int, int, int, int, int], tree: Tree, index: int) -> bool:
    """Whether digests computed with the facts of ``row`` are valid for the file ``index``:
    same inode, size and times (I6), and not racy."""
    ino, size, mtime_ns, ctime_ns, hashed_ns = row
    facts = (tree.ino[index], tree.size[index], tree.mtime_ns[index], tree.ctime_ns[index])
    return (_unsigned(ino), size, mtime_ns, ctime_ns) == facts and max(
        mtime_ns, ctime_ns
    ) < hashed_ns - RACY_MARGIN_NS


def _mode_order(mode: str) -> int:
    return MODES.index(mode) if mode in MODES else 0


def _rules_json(rules: Rules) -> str:
    """The rules of a snapshot as stored (the built-in atomic rules are implied)."""
    return json.dumps(
        {
            "ignore": list(rules.ignore),
            "atomic": list(rules.atomic),
            "ignore_cache_tags": rules.ignore_cache_tags,
        }
    )


def _rules_of(text: str) -> Rules:
    data = json.loads(text)
    return Rules(
        tuple(data["ignore"]), tuple(data["atomic"]), bool(data.get("ignore_cache_tags", False))
    )


def _merged_rules(old: Rules, new: Rules) -> Rules:
    """The rules of a snapshot whose part scanned with the rules ``old`` is replaced by a scan
    with the rules ``new``: those under which a file may not have been read, every ignore rule
    of both and the atomic rules common to both (as the weakest mode is kept); but the rule of
    the cache directories only if both had it, as it also says that the tags were read (an
    analysis with it then says that some cache directories are not known, while the files that
    a part did not read are never hashed, as in a preview)."""
    if old.equivalent(new):
        return old
    return Rules(
        (*old.ignore, *new.ignore),
        tuple(pattern for pattern in old.atomic if pattern in new.atomic),
        old.ignore_cache_tags and new.ignore_cache_tags,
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
        elif version in _MIGRATIONS and not self.readonly:
            self._migrate()
        elif version != SCHEMA_VERSION:
            upgrade = " (a scan upgrades it)" if version < SCHEMA_VERSION else ""
            raise CatalogError(
                f"the catalog {self.path} has version {version}, this pydfm reads version "
                f"{SCHEMA_VERSION}{upgrade}"
            )
        db.execute("PRAGMA synchronous = NORMAL")

    def _migrate(self) -> None:
        """Upgrade the catalog to :data:`SCHEMA_VERSION`, one version after the other."""
        db = self._db
        with self._transaction():
            version = db.execute("PRAGMA user_version").fetchone()[0]  # Maybe done meanwhile.
            while version in _MIGRATIONS:
                for statement in _MIGRATIONS[version].split(";"):
                    if statement.strip():
                        db.execute(statement)
                version += 1
            db.execute(f"PRAGMA user_version = {version}")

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
        mode: str | None = None,
        inventory: Sequence[str] = (),
        policy: ReadPolicy = DEFAULT_POLICY,
        hooks: Hooks = NO_HOOKS,
        ignore: Sequence[str] = (),
        atomic: Sequence[str] = (),
        ignore_cache_tags: bool = False,
    ) -> ScanResult:
        """Scan the trees at ``roots`` into the catalog (they are only read).

        ``mode`` (:data:`~pydfm.contents.MODES`) says what is read; by default ``inventory``
        for the roots at or inside a directory of ``inventory`` and on removable disks,
        ``analysis`` otherwise. Only the files that are new, changed, or racy are read,
        unless ``rehash``. The entries matching the ``exclude`` patterns
        (:class:`~pydfm.scan.Excludes`) are not scanned. ``policy`` overrides what is found
        of the devices. ``ignore``, ``atomic`` and ``ignore_cache_tags`` are the rules of the
        analyses to come (:class:`~pydfm.rules.Rules`): the files that they ignore are not read
        (but in the ``inventory`` mode), and they are recorded with the snapshots (an analysis
        with other rules may see some files as never hashed); with ``ignore_cache_tags``, the
        ``CACHEDIR.TAG`` files are read (in every mode), and the directories holding a valid
        one recorded. On an interruption (``KeyboardInterrupt``), the digests computed so far
        stay in the catalog and the snapshots are left as they were.
        """
        if self.readonly:
            raise CatalogError("the catalog is open read-only")
        if mode is not None and mode not in MODES:
            raise ValueError(f"unknown mode: {mode!r}")
        given = [os.fspath(root) for root in roots]
        options = {
            "cross_mounts": cross_mounts,
            "exclude": list(exclude),
            "ignore": list(ignore),
            "atomic": list(atomic),
            "ignore_cache_tags": ignore_cache_tags,
            "rehash": rehash,
            "mode": mode,
            "inventory": list(inventory),
            "device_type": policy.device_type,
            "readers": policy.readers,
        }
        started = hooks.clock()
        with self._transaction() as db:
            cursor = db.execute(
                "INSERT INTO scan (started_ns, status, roots, options, version)"
                " VALUES (?, 'running', ?, ?, ?)",
                (started, json.dumps(given), json.dumps(options), __version__),
            )
        scan_id = int(cursor.lastrowid or 0)
        run = _ScanRun(self, scan_id, started, hooks, policy)
        excludes = Excludes(exclude, self.own_files())
        rules = Rules(tuple(ignore), tuple(atomic), ignore_cache_tags)
        try:
            result = run.run(given, cross_mounts, excludes, rehash, (mode, tuple(inventory)), rules)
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
            errors = sum(issue.is_error for issue in result.issues)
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
            "SELECT root.id, volume_id, volume.key, fs_path, path, scanned_ns, updated_ns,"
            " issues, mode, rules FROM root JOIN volume ON volume.id = volume_id ORDER BY path"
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
                mode=row[8],
                rules=_rules_of(row[9]),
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

    def load(
        self, paths: Sequence[str | os.PathLike[str]] | None = None, *, hooks: Hooks = NO_HOOKS
    ) -> Tree:
        """The snapshots of ``paths`` (directories scanned, or inside a root scanned), or of
        every root of the catalog, as a tree whose files have their digests.

        The progress is reported to ``hooks`` (phase ``load``: the entries loaded, then the
        digests counted), whose callback may raise to cancel the loading (nothing is written).
        """
        return self._load(paths, hooks)[0]

    def analyze(  # pylint: disable=too-many-arguments
        self,
        paths: Sequence[str | os.PathLike[str]] | None = None,
        *,
        ignore: Sequence[str] = (),
        atomic: Sequence[str] = (),
        ignore_cache_tags: bool = False,
        hooks: Hooks = NO_HOOKS,
    ) -> Analysis:
        """The duplicates among ``paths`` (or the whole catalog), as of their scans, under the
        rules ``ignore``, ``atomic`` and ``ignore_cache_tags`` (:class:`~pydfm.rules.Rules`:
        the cache directories are known where the scans read the tags).

        The progress is reported to ``hooks`` (phases ``load``, then ``analyze``: see
        :meth:`load` and :func:`~pydfm.core.analyze_tree`), whose callback may raise to cancel
        the analysis (nothing is written).
        """
        rules = Rules(tuple(ignore), tuple(atomic), ignore_cache_tags)
        return analyze_tree(self.load(paths, hooks=hooks), rules, hooks=hooks)

    def locate(
        self,
        paths: Sequence[str | os.PathLike[str]],
        *,
        ignore: Sequence[str] = (),
        atomic: Sequence[str] = (),
        ignore_cache_tags: bool = False,
    ) -> list[Location]:
        """Every copy, in the whole catalog, of the contents of each path of ``paths`` (under
        the rules ``ignore``, ``atomic`` and ``ignore_cache_tags``).

        Raise :class:`CatalogError` for a path that the catalog does not know.
        """
        targets = self._find_all(paths)
        tree, indexes = self._load(None)
        analysis = analyze_tree(tree, Rules(tuple(ignore), tuple(atomic), ignore_cache_tags))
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
        self, paths: Sequence[str | os.PathLike[str]] | None, hooks: Hooks = NO_HOOKS
    ) -> tuple[Tree, dict[int, int]]:
        """The tree of ``paths`` (or of every root), and the entry of every root loaded whole
        (the progress reported to ``hooks``)."""
        rows = self._roots()
        loader = _Loader(self._db, Steps(hooks, "load"))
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
        mode=row.mode,
        rules=row.rules,
    )


# STORING A SCAN ###############################################################


@dataclass(frozen=True)
class _Replacement:
    """What the snapshot of a scanned root replaces in the catalog."""

    deleted: tuple[int, ...]
    """The roots that it covers (removed)."""
    splice: tuple[_RootRow, bytes] | None
    """The root that holds it (and its key there), if it replaces a part of that root."""


@dataclass(frozen=True)
class _ExternalRow:
    """A file of another snapshot, compared with the files scanned."""

    volume_id: int
    ident: bytes
    ino: int
    nodes: list[tuple[int, bytes]]
    """Its rows ``(root id, key)`` in the snapshots (the same file in several of them)."""


class _ScanRun:  # pylint: disable=too-many-instance-attributes
    """One scan into a catalog: walk, reuse the digests known, read the others, store."""

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, catalog: Catalog, scan_id: int, started: int, hooks: Hooks, policy: ReadPolicy
    ) -> None:
        self.catalog = catalog
        self.db = catalog._db  # pylint: disable=protected-access
        self.scan_id = scan_id
        self.started = started
        self.hooks = hooks
        self.policy = policy
        self.tree = Tree()
        self.volumes: list[_Volume] = []
        self.externals = Externals()
        self.external_rows: list[_ExternalRow] = []
        self.links: dict[int, list[tuple[int, bytes]]] = {}
        """The rows of other snapshots that are the same files as files of the tree."""
        self.rows: list[tuple[object, ...]] = []
        """Digests computed and not committed yet."""
        self.updates: list[tuple[object, ...]] = []
        """Digests of the files of other snapshots, not committed yet."""
        self.other_files = 0
        self.fs_directories: dict[tuple[int, int], bytes] = {}
        """The path in its file system of each directory holding files keyed by path."""
        self.last = time.monotonic()

    def run(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
        self,
        roots: list[str],
        cross_mounts: bool,
        excludes: Excludes,
        rehash: bool,
        modes: tuple[str | None, tuple[str, ...]],
        rules: Rules,
    ) -> ScanResult:
        """Scan ``roots`` and store them."""
        mounts = read_mounts()
        hooks = self.hooks
        self.tree = scan(
            roots,
            cross_mounts=cross_mounts,
            hooks=hooks,
            mounts=mounts,
            excludes=excludes,
            cache_tags=rules.ignore_cache_tags,
        )
        self.volumes = self._volumes(mounts)
        root_modes = self._modes(*modes, mounts)
        replacements = self._replacements()
        reused_files, reused_bytes = (0, 0) if rehash else self._reuse()
        masks = Masks(self.tree, rules)
        files = files_to_read(self.tree, masks, root_modes)
        self._find_externals(replacements, mounts, files, rules)
        read_contents(
            self.tree,
            mode=root_modes,
            externals=self.externals,
            policy=self.policy,
            hooks=hooks,
            on_result=self.add,
            mounts=mounts,
            files=files,
        )
        self.flush()
        self._store(replacements, root_modes, rules)
        tree = self.tree
        tree.roots = [
            (
                root
                if root.node is None
                else dataclasses.replace(root, mode=root_modes[root.node], rules=rules)
            )
            for root in tree.roots
        ]
        return ScanResult(
            tree, reused_files, reused_bytes, self.catalog.path, self.other_files, masks
        )

    def _volume(self, info: VolumeInfo) -> _Volume:
        return _Volume(
            self.catalog._volume_id(info, self.started), info  # pylint: disable=protected-access
        )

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

    def _modes(
        self, mode: str | None, inventory: tuple[str, ...], mounts: list[Mount] | None
    ) -> dict[int, str]:
        """The mode of every root scanned: ``mode``, or ``inventory`` for the roots inside a
        directory of ``inventory`` or on a removable disk, ``analysis`` otherwise."""
        directories = [os.path.realpath(normalize_pattern(path)) for path in inventory]
        modes = {}
        for root in self.tree.roots:
            if root.node is None:
                continue
            chosen = mode
            if chosen is None:
                real = root.real_path
                inside = any(real == d or real.startswith(d.rstrip("/") + "/") for d in directories)
                mount = None if mounts is None else mount_of(mounts, real)
                removable = self.policy.apply(device_of(mount)).removable
                chosen = "inventory" if inside or removable else "analysis"
            modes[root.node] = chosen
        return modes

    def _replacements(self) -> dict[int, _Replacement]:
        """What the snapshot of every root scanned replaces (by root entry)."""
        catalog, tree = self.catalog, self.tree
        rows = catalog._roots()  # pylint: disable=protected-access
        replacements = {}
        for root in tree.roots:
            if root.node is None:
                continue
            volume = self.volumes[root.node]
            fs_path = os.fsencode(volume.info.fs_path(root.real_path))
            same = [row for row in rows if row.volume_id == volume.id]
            deleted = tuple(
                row.id for row in same if row.fs_path == fs_path or _inside(row.fs_path, fs_path)
            )
            outer = max(
                (row for row in same if _inside(fs_path, row.fs_path)),
                key=lambda row: len(row.fs_path),
                default=None,
            )
            splice = None
            if outer is not None:
                key = _relative_key(fs_path, outer.fs_path)
                if self._can_splice(outer.id, key):
                    splice = (outer, key)
            replacements[root.node] = _Replacement(deleted, splice)
        return replacements

    def _reuse(self) -> tuple[int, int]:
        """Set the digests that the catalog knows and that are still valid (I6)."""
        tree, db = self.tree, self.db
        indexes = files_to_hash(tree)
        db.execute(
            "CREATE TEMP TABLE IF NOT EXISTS wanted"
            " (entry INTEGER PRIMARY KEY, volume_id INTEGER NOT NULL, ident BLOB NOT NULL)"
        )
        db.execute("DELETE FROM temp.wanted")
        db.executemany(
            "INSERT INTO temp.wanted VALUES (?, ?, ?)",
            ((index, self.volumes[index].id, self._ident(index)) for index in indexes),
        )
        query = (
            "SELECT entry, ino, size, mtime_ns, ctime_ns, hashed_ns, algo, digest, partial_algo,"
            " partial FROM temp.wanted JOIN content USING (volume_id, ident)"
        )
        files = size = 0
        partial_algo = partial_name()
        for index, *facts, algo, digest, row_partial_algo, partial in db.execute(query):
            if not _still_valid((facts[0], facts[1], facts[2], facts[3], facts[4]), tree, index):
                continue
            if partial is not None and row_partial_algo == partial_algo:
                tree.partial[index] = partial
            if digest is not None and algo == HASH_NAME:
                tree.digest[index] = digest
                files += 1
                size += tree.size[index]
        db.execute("DELETE FROM temp.wanted")
        return files, size

    def _find_externals(  # pylint: disable=too-many-locals
        self,
        replacements: dict[int, _Replacement],
        mounts: list[Mount] | None,
        indexes: list[int],
        rules: Rules,
    ) -> None:
        """The files of the other snapshots whose size is that of a file of ``indexes`` (the
        files of the scan to be read), but those that ``rules`` ignore: they take part in the
        comparisons (and are read if their volume is mounted at their path)."""
        tree, db = self.tree, self.db
        if not indexes:
            return
        db.execute("CREATE TEMP TABLE IF NOT EXISTS sizes (size INTEGER PRIMARY KEY)")
        db.execute("DELETE FROM temp.sizes")
        db.executemany(
            "INSERT OR IGNORE INTO temp.sizes VALUES (?)",
            ((size,) for size in {tree.size[index] for index in indexes}),
        )
        where, parameters = _not_replaced(replacements)
        query = (
            "SELECT node.root_id, node.key, node.volume_id, node.ino, node.size, node.mtime_ns,"
            " node.ctime_ns, node.digest, node.partial, volume.stable_inodes, volume.mount_point,"
            " volume.mount_root, root.path FROM node"
            " JOIN root ON root.id = root_id JOIN volume ON volume.id = node.volume_id"
            f" WHERE node.kind = {int(Kind.FILE)} AND node.status = {int(Status.OK)}"
            " AND node.size > 0 AND node.size IN (SELECT size FROM temp.sizes)" + where
        )
        mine: dict[tuple[int, ...], int] | None = None  # Built when needed (memory).
        rows = {row.id: row for row in self.catalog._roots()}  # pylint: disable=protected-access
        readable: dict[int, tuple[bool, Device]] = {}
        known: dict[tuple[int, ...], int] = {}
        ignored = _IgnoredFiles(rules, self._tagged)
        for root_id, key, volume_id, ino, size, mtime_ns, ctime_ns, *rest in db.execute(
            query, parameters
        ):
            digest, partial = rest[:2]
            identity = (volume_id, _unsigned(ino), size, mtime_ns, ctime_ns)
            if mine is None:
                mine = {
                    (self.volumes[index].id, tree.ino[index], *self._facts(index)): index
                    for index in indexes
                }
            if (index := mine.get(identity)) is not None:  # The same file as one scanned.
                self.links.setdefault(index, []).append((root_id, key))
            elif (number := known.get(identity)) is not None:  # In several snapshots.
                self.external_rows[number].nodes.append((root_id, key))
                if digest is not None:
                    self.externals.digest.setdefault(number, digest)
                if partial is not None:
                    self.externals.partial.setdefault(number, partial)
            elif not ignored(root_id, rows[root_id].display, key):
                if root_id not in readable:
                    readable[root_id] = self._readable(rows[root_id], mounts)
                mounted, device = readable[root_id]
                names = [os.fsdecode(name) for name in key.split(b"\0")]
                path = os.path.join(rows[root_id].display, *names) if mounted else None
                facts = (_unsigned(ino), size, mtime_ns, ctime_ns)
                known[identity] = self.externals.add(path, facts, device, digest, partial)
                ident = _external_ident(_unsigned(ino), key, *rest[2:])
                self.external_rows.append(_ExternalRow(volume_id, ident, ino, [(root_id, key)]))
        db.execute("DELETE FROM temp.sizes")

    def _tagged(self, root_id: int, key: bytes) -> bool:
        """Whether the node ``key`` of the snapshot ``root_id`` is a directory holding a valid
        ``CACHEDIR.TAG`` (known if its scan read the tags)."""
        row = self.db.execute(
            f"SELECT extra FROM node WHERE root_id = ? AND key = ? AND kind = {int(Kind.DIRECTORY)}",
            (root_id, key),
        ).fetchone()
        return row is not None and _is_tagged(row[0])

    def _readable(self, row: _RootRow, mounts: list[Mount] | None) -> tuple[bool, Device]:
        """Whether the files of the root ``row`` can be read now, and their device."""
        mounted = row.mode != "preview" and _mounted(row.display, row, b"", mounts)
        mount = None if mounts is None else mount_of(mounts, row.display)
        return mounted, self.policy.apply(device_of(mount))

    def _ident(self, index: int) -> bytes:
        """The key of the content of the file ``index`` in its volume: its inode where inode
        numbers are stable, a digest of its path in the file system elsewhere (128 bits: a
        collision would also need the same inode, size and times to be harmful)."""
        tree, volume = self.tree, self.volumes[index]
        if volume.info.stable_inodes:
            return b"i" + tree.ino[index].to_bytes(8, "big")
        parent = tree.parent[index]
        directory = self.fs_directories.get((parent, volume.id))
        if directory is None:  # Computed once per directory.
            directory = os.fsencode(volume.info.fs_path(tree.path(parent)))
            self.fs_directories[(parent, volume.id)] = directory
        path = os.path.join(directory, os.fsencode(tree.name[index]))
        return b"p" + hashlib.sha256(path).digest()[:16]

    def _facts(self, index: int) -> tuple[int, int, int]:
        tree = self.tree
        return tree.size[index], tree.mtime_ns[index], tree.ctime_ns[index]

    def add(self, ref: int, digest: bytes | None, partial: bytes, hashed_ns: int) -> None:
        """Record the digests of the file ``ref`` (an entry, or ``-1 - j`` for the external
        file ``j``), read from ``hashed_ns`` on (commit them if the last checkpoint is old
        enough)."""
        algo = HASH_NAME if digest is not None else None
        if ref >= 0:
            tree, volume = self.tree, self.volumes[ref]
            ident, volume_id, ino = self._ident(ref), volume.id, _signed(tree.ino[ref])
            facts = self._facts(ref)
            nodes = self.links.get(ref, [])
        else:
            row = self.external_rows[-1 - ref]
            ident, volume_id, ino = row.ident, row.volume_id, row.ino
            facts = self.externals.facts[-1 - ref][1:]
            nodes = row.nodes
            self.other_files += 1
        self.rows.append(
            (volume_id, ident, ino, *facts, algo, digest, hashed_ns, partial_name(), partial)
        )
        self.updates.extend((digest, partial, root_id, key) for root_id, key in nodes)
        if time.monotonic() - self.last >= CHECKPOINT_SECONDS:
            self.flush()

    def flush(self) -> None:
        """Commit the digests recorded (a checkpoint)."""
        self.last = time.monotonic()
        if not self.rows and not self.updates:
            return
        with self.catalog._transaction() as db:  # pylint: disable=protected-access
            db.executemany(
                "INSERT OR REPLACE INTO content (volume_id, ident, ino, size, mtime_ns, ctime_ns,"
                " algo, digest, hashed_ns, partial_algo, partial)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self.rows,
            )
            db.executemany(
                "UPDATE node SET digest = coalesce(?, digest), partial = ?"
                " WHERE root_id = ? AND key = ?",
                self.updates,
            )
        self.rows = []
        self.updates = []

    def _store(
        self, replacements: dict[int, _Replacement], modes: dict[int, str], rules: Rules
    ) -> None:
        """Replace the snapshots of what the tree covers, in one transaction: the roots that it
        covers are replaced, and so is the part of a root that it scanned again."""
        tree = self.tree
        aliases = json.dumps(
            [asdict(issue) for issue in tree.issues if issue.kind == "possible-alias"]
        )
        with self.catalog._transaction():  # pylint: disable=protected-access
            for root in tree.roots:
                if root.node is not None:
                    replacement = replacements[root.node]
                    root_id, key = self._replace(
                        root, replacement, (modes[root.node], rules), aliases
                    )
                    self.db.executemany(
                        f"INSERT INTO node (root_id, {_NODE_COLUMNS})"
                        f" VALUES ({', '.join('?' * 13)})",
                        _node_rows(tree, root.node, root_id, key, self.volumes),
                    )

    def _replace(  # pylint: disable=too-many-locals
        self, root: Root, replacement: _Replacement, how: tuple[str, Rules], aliases: str
    ) -> tuple[int, bytes]:
        """Remove what the scanned ``root`` replaces; return the root to store it in, and its
        key there. ``how``: the mode and the rules of its scan."""
        catalog, node = self.catalog, root.node or 0
        mode, rules = how
        for row_id in replacement.deleted:
            catalog._delete_root(row_id)  # pylint: disable=protected-access
        if replacement.splice is not None:
            outer, key = replacement.splice
            where, parameters = _subtree(key)
            self.db.execute(f"DELETE FROM node WHERE root_id = ?{where}", (outer.id, *parameters))
            weakest = min(outer.mode, mode, key=_mode_order)
            self.db.execute(
                "UPDATE root SET updated_ns = ?, mode = ?, rules = ? WHERE id = ?",
                (self.started, weakest, _rules_json(_merged_rules(outer.rules, rules)), outer.id),
            )
            return outer.id, key
        volume = self.volumes[node]
        fs_path = os.fsencode(volume.info.fs_path(root.real_path))
        cursor = self.db.execute(
            "INSERT INTO root (volume_id, fs_path, path, scan_id, scanned_ns, issues, mode, rules)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                volume.id,
                fs_path,
                os.fsencode(root.real_path),
                self.scan_id,
                self.started,
                aliases,
                mode,
                _rules_json(rules),
            ),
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


class _IgnoredFiles:  # pylint: disable=too-few-public-methods
    """Whether the files of other snapshots, known by their keys, are ignored by ``rules``: as
    in :class:`~pydfm.rules.Masks`, the first entry from their root down that matches an
    ignore rule (a pattern, or a directory that ``tagged`` says holds a valid ``CACHEDIR.TAG``,
    with :attr:`~pydfm.rules.Rules.ignore_cache_tags`) or an atomic rule decides (ignored, or
    a unit: the rules do not apply inside), and a root is never ignored, but is a unit when its
    name matches."""

    def __init__(self, rules: Rules, tagged: Callable[[int, bytes], bool]) -> None:
        self.ignore = Patterns(rules.ignore)
        self.atomic = Patterns(rules.atomic_patterns)
        self.tagged = tagged if rules.ignore_cache_tags else None
        """Whether a directory of a snapshot (its id and key) is a cache, if they are ignored."""
        self.paths = self.ignore.has_paths or self.atomic.has_paths
        self.states: dict[tuple[int, bytes], int] = {}
        """The state of the directories met (:data:`~pydfm.rules.PLAIN`,
        :data:`~pydfm.rules.IGNORED`, or :data:`~pydfm.rules.UNIT` for a unit or a directory
        inside one), by snapshot and key."""

    def __call__(self, root_id: int, root: str, key: bytes) -> bool:
        """Whether the file ``key`` of the snapshot ``root_id``, at ``root``, is ignored."""
        if not self.ignore and self.tagged is None:
            return False
        parent, _, name = key.rpartition(b"\0")
        state = self._state(root_id, root, parent)
        if state != PLAIN:
            return state == IGNORED
        return self.ignore.match(self._path(root, key), os.fsdecode(name)) is not None

    def _state(self, root_id: int, root: str, key: bytes) -> int:
        found = self.states.get((root_id, key))
        if found is not None:
            return found
        if not key:
            unit = self.atomic.match(root, os.path.basename(root), True) is not None
            found = UNIT if unit else PLAIN
        else:
            parent, _, name = key.rpartition(b"\0")
            found = self._state(root_id, root, parent)
            if found == PLAIN:
                path, text = self._path(root, key), os.fsdecode(name)
                if self.ignore.match(path, text, True) is not None or (
                    self.tagged is not None and self.tagged(root_id, key)
                ):
                    found = IGNORED
                elif self.atomic.match(path, text, True) is not None:
                    found = UNIT
        self.states[(root_id, key)] = found
        return found

    def _path(self, root: str, key: bytes) -> str:
        """The path of ``key`` below ``root`` (only when some patterns match paths)."""
        if not self.paths:
            return ""
        return os.path.join(root, *(os.fsdecode(name) for name in key.split(b"\0")))


def _not_replaced(replacements: dict[int, _Replacement]) -> tuple[str, list[int | bytes]]:
    """A ``WHERE`` clause (and its parameters) leaving out the nodes that the snapshots of a
    scan replace."""
    where: list[str] = []
    parameters: list[int | bytes] = []
    deleted = [row_id for replacement in replacements.values() for row_id in replacement.deleted]
    if deleted:
        where.append(f"node.root_id NOT IN ({', '.join('?' * len(deleted))})")
        parameters.extend(deleted)
    for replacement in replacements.values():
        if replacement.splice is not None:  # Its key is never empty.
            outer, key = replacement.splice
            where.append(
                "NOT (node.root_id = ? AND (node.key = ? OR (node.key >= ? AND node.key < ?)))"
            )
            parameters.extend([outer.id, key, key + b"\0", key + b"\1"])
    return "".join(f" AND {clause}" for clause in where), parameters


def _external_ident(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    ino: int, key: bytes, stable_inodes: int, mount_point: str, mount_root: str, root_path: bytes
) -> bytes:
    """The key of the content of a file of a snapshot, as :meth:`_ScanRun._ident` computes it
    when the file is scanned (by its path at its scan where inode numbers are not stable)."""
    if stable_inodes:
        return b"i" + ino.to_bytes(8, "big")
    scanned = os.path.join(root_path, key.replace(b"\0", b"/"))
    relative = os.path.relpath(scanned, os.fsencode(mount_point))
    fs_path = os.path.normpath(os.path.join(os.fsencode(mount_root), relative))
    return b"p" + hashlib.sha256(fs_path).digest()[:16]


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
        digest = partial = None
        if kind == Kind.SYMLINK:
            extra = tree.target.get(index)
        elif kind == Kind.SPECIAL:
            extra = struct.pack(">IQ", *tree.special[index])
        elif kind == Kind.DIRECTORY:
            extra = bytes([_TAGGED]) if index in tree.tagged else None
        elif kind == Kind.FILE:
            digest = tree.digest.get(tree.first_link[index])
            partial = tree.partial.get(tree.first_link[index])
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
            partial,
        )


# LOADING SNAPSHOTS ##############################################################


class _Loader:
    """Builds a :class:`~pydfm.scan.Tree` from snapshots."""

    def __init__(self, db: sqlite3.Connection, steps: Steps = NO_STEPS) -> None:
        self.db = db
        self.steps = steps
        """The entries loaded, counted in its first pass (the total is not known)."""
        steps.start()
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
        for node_key, kind, status, *facts, extra, digest, detail, partial in self.steps.each(
            cursor
        ):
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
            self._set_content(index, extra, digest, partial)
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

    def _set_content(
        self, index: int, extra: bytes | None, digest: bytes | None, partial: bytes | None
    ) -> None:
        tree = self.tree
        kind = tree.kind[index]
        if kind == Kind.SYMLINK and extra is not None:
            tree.target[index] = extra
        elif kind == Kind.SPECIAL and extra is not None:
            tree.special[index] = struct.unpack(">IQ", extra)
        elif kind == Kind.DIRECTORY and _is_tagged(extra):
            tree.tagged.add(index)
        elif kind == Kind.FILE and tree.first_link[index] >= 0:
            # Hard links (or the same file in two snapshots) share what any of them knows.
            first = tree.first_link[index]
            if digest is not None:
                tree.digest.setdefault(first, digest)
            if partial is not None:
                tree.partial.setdefault(first, partial)

    def finish(self) -> Tree:
        """The tree loaded."""
        tree = self.tree
        self.steps.start(len(tree.digest))
        hashed = [index for index in self.steps.each(tree.digest) if tree.kind[index] == Kind.FILE]
        tree.read_files = len(hashed)
        tree.read_bytes = sum(tree.size[index] for index in hashed)
        return tree
