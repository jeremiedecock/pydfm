# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock
# pylint: disable=too-many-lines

"""Scan directory trees into a table of entries (the facts), then hash the regular files.

:func:`scan` records one entry per path, in preorder (depth first, the children of a
directory sorted by name), with its type, its identity ``(st_dev, st_ino)``, its size, times
and status, from a single ``lstat`` per entry. Nothing is followed: a symbolic link is
recorded with its target, a special file (FIFO, socket, device) with its type and is never
opened. Roots are resolved with :func:`os.path.realpath`; a root met twice (same path, same
directory inode, or inside another root) is scanned once. Mount points below a root are
recorded and not entered, unless asked (they come from ``/proc/self/mountinfo``, not from
``st_dev`` changes, which every btrfs subvolume has).

:func:`read_digests` and :func:`read_partial` read the content of a regular file (whole, or
its head and tail), following PLAN.md I5: ``lstat`` (during the scan), ``open(O_NOFOLLOW |
O_NONBLOCK | O_NOATIME)``, ``fstat`` (same inode, size and times as the ``lstat``), read and
hash, ``fstat`` again. Any difference raises :class:`ContentError` ("changed"). Which files
are read, and how, is decided by :mod:`pydfm.contents`.

Errors are recorded as :class:`Issue` objects and in the status of the entries, never fatal.
An entry whose status is not :attr:`Status.OK` makes every directory holding it incomplete:
the analysis never reports it as a duplicate of anything; so do the entries excluded by the
user (:class:`Excludes`, shell :class:`Patterns`), which are recorded but never stat'ed nor
entered. An entry without status (excluded, or whose ``lstat`` failed) is a directory when
its listing says so, of an unknown kind otherwise. The scan never writes to the scanned trees:
files and directories are opened with ``O_NOATIME`` when allowed.

When asked (the rule ``ignore_cache_tags`` of PLAN.md 2.3.10), the scan also reads the first
bytes of every regular file named :data:`CACHE_TAG` (:func:`read_cache_tag`, with the checks
of I5): the directories holding a valid one are caches (:attr:`Tree.tagged`).
"""

__all__ = [
    "CACHE_TAG",
    "CACHE_TAG_SIGNATURE",
    "HASH_NAME",
    "NO_HOOKS",
    "NO_STEPS",
    "PARTIAL_BLOCK",
    "PROGRESS_STEP",
    "ContentError",
    "Digests",
    "Excludes",
    "FileState",
    "Hooks",
    "Issue",
    "Kind",
    "Mount",
    "Pattern",
    "Patterns",
    "Progress",
    "ReadCancelled",
    "Root",
    "Steps",
    "Stop",
    "Status",
    "Tree",
    "files_to_hash",
    "name_fragment",
    "normalize_pattern",
    "parse_mountinfo",
    "possible_aliases",
    "partial_input",
    "partial_name",
    "read_cache_tag",
    "read_digest",
    "read_digests",
    "read_mounts",
    "read_partial",
    "scan",
]

import errno
import fnmatch
import hashlib
import io
import itertools
import os
import re
import stat
import time
from array import array
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence, Sized
from dataclasses import dataclass, field
from enum import IntEnum
from typing import TYPE_CHECKING, NamedTuple, Protocol

if TYPE_CHECKING:
    from pydfm.rules import Rules

HASH_NAME = "sha256"
"""The content hash (PLAN.md I4, decision 13)."""

DIGEST_SIZE = hashlib.new(HASH_NAME).digest_size

CHUNK_SIZE = 1 << 20
"""Size of the reads when hashing a file (1 MiB)."""

PARTIAL_BLOCK = 4096
"""Bytes of the head and of the tail of a file compared before reading it whole (PLAN.md
2.3.2): a file of at most twice this size is its own head and tail. Part of the catalog
schema (see :data:`pydfm.catalog.SCHEMA_VERSION`)."""

PARTIAL_DIGEST_SIZE = 16
"""Bytes kept of the partial digest: it only splits groups (different partial digests imply
different contents), never merges them, so that a collision only costs a read."""


def partial_name() -> str:
    """What identifies the partial digests (stored with them: other parameters, other
    digests)."""
    return f"{HASH_NAME}/head+tail/{PARTIAL_BLOCK}/{PARTIAL_DIGEST_SIZE * 8}"


def partial_input(content: bytes) -> bytes:
    """What the partial digest of ``content`` hashes: its first and last
    :data:`PARTIAL_BLOCK` bytes (all of it when not larger than two blocks)."""
    if len(content) <= 2 * PARTIAL_BLOCK:
        return content
    return content[:PARTIAL_BLOCK] + content[-PARTIAL_BLOCK:]


def _partial_digest(data: bytes) -> bytes:
    return hashlib.new(HASH_NAME, data).digest()[:PARTIAL_DIGEST_SIZE]


CACHE_TAG = "CACHEDIR.TAG"
"""The name of the file tagging a cache directory (the Cache Directory Tagging Specification,
https://bford.info/cachedir/, written by pytest, mypy, ruff and cargo, among others)."""

CACHE_TAG_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"
"""What a valid :data:`CACHE_TAG` starts with (43 bytes, anything may follow)."""


# File systems that can be mounted twice with different device numbers (network and FUSE
# file systems): there, (st_dev, st_ino) cannot tell that two mounts alias each other.
NETWORK_FILE_SYSTEMS = frozenset(
    {"9p", "afs", "ceph", "cifs", "davfs", "glusterfs", "nfs", "nfs4", "smb3", "smbfs"}
)


class Kind(IntEnum):
    """Type of an entry."""

    UNKNOWN = 0
    """The entry could not be stat'ed (vanished or unreadable)."""
    DIRECTORY = 1
    FILE = 2
    """A regular file."""
    SYMLINK = 3
    SPECIAL = 4
    """A FIFO, a socket or a device."""


class Status(IntEnum):
    """What is known of an entry: anything but OK makes its directories incomplete."""

    OK = 0
    UNREADABLE = 1
    VANISHED = 2
    CHANGED = 3
    """Changed during the scan."""
    ALIAS = 4
    """A directory already met through another path (bind mount): not entered twice."""
    MOUNT_POINT = 5
    """A mount point below a root, not entered."""
    EXCLUDED = 6
    """Excluded by the user (or the catalog itself), neither stat'ed nor entered."""


ISSUE_KINDS = {
    Status.UNREADABLE: "unreadable",
    Status.VANISHED: "vanished",
    Status.CHANGED: "changed",
    Status.ALIAS: "alias",
    Status.MOUNT_POINT: "mount-point",
    Status.EXCLUDED: "excluded",
}

NOT_ERRORS = frozenset({"mount-point", "excluded"})
"""The kinds of issues that do not make an analysis partial (the user chose them)."""


@dataclass(frozen=True)
class Issue:
    """Something that the scan could not know, or that may make its results unreliable."""

    path: str
    kind: str
    """``unreadable``, ``vanished``, ``changed`` (during the scan), ``alias`` (a directory
    met twice), ``possible-alias`` (two mounts that may be the same network file system),
    ``mount-point`` (not entered), ``excluded`` (by the user) or ``not-in-catalog`` (a path
    asked of a catalog that never scanned it)."""
    detail: str

    @property
    def is_error(self) -> bool:
        """Whether the issue makes the analysis partial (all but the mount points not entered
        and the excluded entries)."""
        return self.kind not in NOT_ERRORS


@dataclass(frozen=True)
class Root:  # pylint: disable=too-many-instance-attributes
    """A root given to :func:`scan` (or to :meth:`pydfm.catalog.Catalog.analyze`)."""

    path: str
    """As given."""
    real_path: str
    """Resolved with :func:`os.path.realpath`."""
    status: str
    """``scanned``; ``same-directory`` or ``inside`` (not scanned twice, see ``other``);
    ``error`` (not scanned, see the issues)."""
    node: int | None = None
    """Index of its entry when scanned."""
    other: str | None = None
    """The scanned root it is the same directory as, or inside of."""
    scanned_ns: int | None = None
    """When it was scanned, for a root loaded from a catalog."""
    updated_ns: int | None = None
    """When a part of it was scanned again, for a root loaded from a catalog."""
    mounted: bool | None = None
    """For a root loaded from a catalog: whether its volume is at its path now (not when the
    disk is unplugged, or another file system is mounted there: its paths are then those of
    its scan)."""
    mode: str | None = None
    """What was read of its files (``preview``, ``analysis`` or ``inventory``, see
    :mod:`pydfm.contents`), when scanned into a catalog."""
    rules: "Rules | None" = None
    """The rules of its scans (PLAN.md 2.3.10), when scanned into a catalog: in the
    ``analysis`` mode, the files that they ignore were not read (see
    :meth:`pydfm.catalog.Catalog.scan`)."""


@dataclass(frozen=True)
class Progress:  # pylint: disable=too-many-instance-attributes
    """Progress of a scan (phase ``scan``), of the hashing of the files (``read``), of the
    loading of snapshots from a catalog (``load``), of an analysis (``analyze``), of the making
    of a :class:`~pydfm.browse.Browser` (``browse``), or of the computations of
    :func:`~pydfm.compare.similar` (``similar``), :func:`~pydfm.compare.compare`
    (``compare``) and :meth:`~pydfm.browse.Browser.where` (``where``: the files never hashed
    of the sizes of an entry, counted over its subtree)."""

    phase: str
    entries: int
    """The entries scanned or loaded so far (``scan``, ``read``, ``load``), or the work done in
    the current pass of the other phases (entries, classes, groups or pairs: see
    :attr:`total`)."""
    files_done: int = 0
    files_total: int = 0
    bytes_done: int = 0
    bytes_total: int = 0
    step: int = 1
    """Reads: 1 (small files whole, heads and tails of the others), 2 (the files whose head
    and tail match another one, in full); ``analyze``, ``browse``, ``similar`` and
    ``compare``: the number of the pass (from 1)."""
    total: int = 0
    """The work of the current pass, when known (the total of :attr:`entries`), 0 otherwise."""


@dataclass(frozen=True)
class Hooks:
    """Optional callbacks: progress reports, and injection points for the tests.

    The ``progress`` callback may raise an exception to cancel the computation that calls it:
    the exception goes through (a scan then keeps the digests computed so far, see
    :meth:`pydfm.catalog.Catalog.scan`; the analyses never write anything)."""

    progress: Callable[[Progress], None] | None = None
    before_stat: Callable[[str], None] | None = None
    """Called with the path of an entry after it has been listed and before its ``lstat``."""
    before_open: Callable[[str], None] | None = None
    """Called with the path of a file after its ``lstat`` and before it is opened to be read."""
    clock: Callable[[], int] = time.time_ns
    """The wall clock (nanoseconds since the epoch), compared with the times of the files."""


NO_HOOKS = Hooks()

PROGRESS_STEP = 100_000
"""The items (entries, classes, groups, pairs) of a pass handled between two progress reports
of :class:`Steps` (at most twice as many)."""


class Steps:
    """The progress of a computation made of passes (phase ``phase``), reported to the
    ``progress`` hook of ``hooks`` at the start of each pass (:meth:`start`) and every
    :data:`PROGRESS_STEP` items of a pass or so, the items being counted by the loops of the
    pass (:meth:`range`, :meth:`each`, :meth:`advance`): a callback can cancel the computation
    by raising an exception.

    Without a progress hook, nothing is counted: :meth:`range` and :meth:`each` return their
    items as they are, so that the loops cost what they cost without progress.
    """

    def __init__(self, hooks: Hooks, phase: str) -> None:
        self._progress = hooks.progress
        self.phase = phase
        self.step = 0
        """The number of the current pass (0 before the first one, or without hook)."""
        self._total = self._done = self._reported = 0

    def start(self, total: int = 0) -> None:
        """Start a new pass, of ``total`` items (0: not known)."""
        if self._progress is None:
            return
        self.step += 1
        self._total, self._done, self._reported = total, 0, 0
        self._report()

    def advance(self, count: int = 1) -> None:
        """Count ``count`` more items done in the current pass."""
        if self._progress is None:
            return
        self._done += count
        if self._done - self._reported >= PROGRESS_STEP:
            self._report()

    def range(self, start: int, stop: int, step: int = 1) -> Iterable[int]:
        """``range(start, stop, step)``, its items counted in the current pass (see
        :meth:`each`)."""
        return self.each(range(start, stop, step))

    def each[T](self, items: Iterable[T]) -> Iterable[T]:
        """``items``, counted in the current pass as they are handled: by slices of a sequence,
        by chunks read ahead of any other iterable; fewer than :data:`PROGRESS_STEP` items (of
        a known number) are counted at once, before they are handled (the reports then come
        at most every ``2 * PROGRESS_STEP`` items)."""
        if self._progress is None:
            return items
        if isinstance(items, Sized) and len(items) < PROGRESS_STEP:
            self.advance(len(items))
            return items
        if isinstance(items, Sequence):
            return itertools.chain.from_iterable(self._slices(items))
        return itertools.chain.from_iterable(self._chunks(iter(items)))

    def _slices[T](self, items: Sequence[T]) -> Iterator[Sequence[T]]:
        for first in range(0, len(items), PROGRESS_STEP):
            chunk = items[first : first + PROGRESS_STEP]
            yield chunk
            self.advance(len(chunk))  # Once the chunk handled: the next one is asked.

    def _chunks[T](self, iterator: Iterator[T]) -> Iterator[list[T]]:
        while chunk := list(itertools.islice(iterator, PROGRESS_STEP)):
            yield chunk
            self.advance(len(chunk))

    def _report(self) -> None:
        self._reported = self._done
        if self._progress is not None:
            self._progress(Progress(self.phase, self._done, step=self.step, total=self._total))


NO_STEPS = Steps(NO_HOOKS, "")
"""Steps reporting nothing (never changed: without hook, nothing is counted)."""


def _new_array(typecode: str) -> "array[int]":
    return array(typecode)


class Digests:
    """Digests of one size by entry: a mapping without a Python object per digest (32 or 16
    bytes each, in one buffer, and a byte telling whether it is known)."""

    def __init__(self, size: int) -> None:
        self.size = size
        self._data = bytearray()
        self._known = bytearray()
        self._count = 0

    def __len__(self) -> int:
        return self._count

    def __contains__(self, index: object) -> bool:
        return isinstance(index, int) and 0 <= index < len(self._known) and bool(self._known[index])

    def __iter__(self) -> Iterator[int]:
        """The entries whose digest is known, in order."""
        known, index = self._known, -1
        while (index := known.find(1, index + 1)) >= 0:
            yield index

    def __getitem__(self, index: int) -> bytes:
        if index not in self:
            raise KeyError(index)
        return bytes(self._data[index * self.size : (index + 1) * self.size])

    def __setitem__(self, index: int, digest: bytes) -> None:
        if len(digest) != self.size or index < 0:
            raise ValueError(f"a digest of {self.size} bytes is expected for entry {index}")
        if index >= len(self._known):  # Grows geometrically.
            more = max(index + 1, 2 * len(self._known), 1024) - len(self._known)
            self._known.extend(bytes(more))
            self._data.extend(bytes(more * self.size))
        if not self._known[index]:
            self._known[index] = 1
            self._count += 1
        self._data[index * self.size : (index + 1) * self.size] = digest

    def get(self, index: int, default: bytes | None = None) -> bytes | None:
        """The digest of entry ``index``, or ``default``."""
        return self[index] if index in self else default

    def setdefault(self, index: int, digest: bytes) -> bytes:
        """The digest of entry ``index``, set to ``digest`` if unknown."""
        if index not in self:
            self[index] = digest
        return self[index]

    def __repr__(self) -> str:
        return f"Digests({self.size}, {len(self)} known)"


@dataclass
class Tree:  # pylint: disable=too-many-instance-attributes
    """The entries found by :func:`scan`, in preorder, as parallel arrays indexed by entry.

    The subtree of entry ``i`` is the range ``i`` to ``end[i]`` (excluded). Paths are built on
    demand from the names (:meth:`path`); a root's name is its real path.
    """

    parent: "array[int]" = field(default_factory=lambda: _new_array("q"))
    """Index of the parent directory, -1 for a root."""
    name: list[str] = field(default_factory=list)
    kind: "array[int]" = field(default_factory=lambda: _new_array("B"))
    status: "array[int]" = field(default_factory=lambda: _new_array("B"))
    dev: "array[int]" = field(default_factory=lambda: _new_array("Q"))
    ino: "array[int]" = field(default_factory=lambda: _new_array("Q"))
    size: "array[int]" = field(default_factory=lambda: _new_array("q"))
    """Size of the regular files (0 for the other entries)."""
    mtime_ns: "array[int]" = field(default_factory=lambda: _new_array("q"))
    ctime_ns: "array[int]" = field(default_factory=lambda: _new_array("q"))
    end: "array[int]" = field(default_factory=lambda: _new_array("q"))
    first_link: "array[int]" = field(default_factory=lambda: _new_array("q"))
    """For a regular file, the first entry of the same inode (itself unless a hard link)."""
    target: dict[int, bytes] = field(default_factory=dict)
    """Target of each symbolic link."""
    special: dict[int, tuple[int, int]] = field(default_factory=dict)
    """File type and ``st_rdev`` of each special file."""
    digest: Digests = field(default_factory=lambda: Digests(DIGEST_SIZE))
    """Content digest of the regular files, by first entry of their inode."""
    partial: Digests = field(default_factory=lambda: Digests(PARTIAL_DIGEST_SIZE))
    """Partial digest (head and tail, :func:`partial_input`) of the regular files, by first
    entry of their inode."""
    roots: list[Root] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    read_files: int = 0
    """Number of files (inodes) read in full (by :func:`pydfm.contents.read_contents`), or
    hashed for a tree loaded from a catalog."""
    read_bytes: int = 0
    partial_files: int = 0
    """Number of files (inodes) whose head and tail were read (some of them in full too)."""
    partial_bytes: int = 0
    hash_name: str = HASH_NAME
    devices: dict[int, int] = field(default_factory=dict)
    """The first directory entered on each device (``st_dev``)."""
    detail: dict[int, str] = field(default_factory=dict)
    """What happened to each entry whose status is not OK."""
    tagged: set[int] = field(default_factory=set)
    """The directories holding a valid :data:`CACHE_TAG` (known only when the scan read the
    tags: :func:`scan` with ``cache_tags``)."""

    def __len__(self) -> int:
        return len(self.name)

    def append(  # pylint: disable=too-many-arguments
        self,
        parent: int,
        name: str,
        kind: Kind,
        *,
        status: Status = Status.OK,
        st: os.stat_result | None = None,
        first_link: int = -1,
    ) -> int:
        """Append an entry (its subtree is closed by :meth:`close`) and return its index."""
        if st is None:
            return self.append_facts(parent, name, kind, status, (0, 0, 0, 0, 0), first_link)
        size = st.st_size if kind == Kind.FILE else 0
        facts = (st.st_dev, st.st_ino, size, st.st_mtime_ns, st.st_ctime_ns)
        return self.append_facts(parent, name, kind, status, facts, first_link)

    def append_facts(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        parent: int,
        name: str,
        kind: Kind,
        status: Status,
        facts: tuple[int, int, int, int, int],
        first_link: int = -1,
    ) -> int:
        """Append an entry from its facts: ``(dev, ino, size, mtime_ns, ctime_ns)``."""
        index = len(self.name)
        self.parent.append(parent)
        self.name.append(name)
        self.kind.append(kind)
        self.status.append(status)
        dev, ino, size, mtime_ns, ctime_ns = facts
        self.dev.append(dev)
        self.ino.append(ino)
        self.size.append(size)
        self.mtime_ns.append(mtime_ns)
        self.ctime_ns.append(ctime_ns)
        self.end.append(index + 1)
        self.first_link.append(index if kind == Kind.FILE and first_link < 0 else first_link)
        return index

    def close(self, index: int) -> None:
        """Mark the end of the subtree of the directory ``index`` (after its last entry)."""
        self.end[index] = len(self.name)

    def children(self, index: int) -> Iterator[int]:
        """The entries of the directory ``index``."""
        child, end = index + 1, self.end[index]
        while child < end:
            yield child
            child = self.end[child]

    def path(self, index: int) -> str:
        """The path of entry ``index``."""
        names = []
        while (parent := self.parent[index]) >= 0:
            names.append(self.name[index])
            index = parent
        return os.path.join(self.name[index], *reversed(names))

    def paths(self) -> list[str]:
        """The paths of all the entries (one pass)."""
        paths: list[str] = []
        for index, name in enumerate(self.name):
            parent = self.parent[index]
            paths.append(name if parent < 0 else os.path.join(paths[parent], name))
        return paths

    def set_status(self, index: int, status: Status, detail: str) -> None:
        """Record a problem with entry ``index``."""
        self.status[index] = status
        self.detail[index] = detail
        self.issues.append(Issue(self.path(index), ISSUE_KINDS[status], detail))

    def find(self, index: int, names: Sequence[str]) -> int | None:
        """The entry at the relative path ``names`` below the directory ``index``."""
        for name in names:
            found = next(
                (child for child in self.children(index) if self.name[child] == name), None
            )
            if found is None:
                return None
            index = found
        return index


# MOUNTS #######################################################################


@dataclass(frozen=True)
class Mount:
    """A line of ``/proc/self/mountinfo``."""

    device: str
    """``major:minor`` of the file system."""
    root: str
    """Path of the mounted directory inside its file system."""
    point: str
    fstype: str
    source: str

    def contains(self, path: str) -> bool:
        """Whether ``path`` (absolute, without symbolic links) is at or below the mount point."""
        return path == self.point or _inside(path, self.point)


def _inside(path: str, directory: str) -> bool:
    """Whether ``path`` is strictly below ``directory`` (both absolute and normalized)."""
    return path.startswith(directory.rstrip("/") + "/") and path != directory


_OCTAL_ESCAPE = re.compile(rb"\\([0-7]{3})")


def _unescape(field_bytes: bytes) -> str:
    """Decode a field of ``mountinfo`` (spaces, tabs, newlines, backslashes are octal escapes)."""
    return os.fsdecode(_OCTAL_ESCAPE.sub(lambda match: bytes([int(match[1], 8)]), field_bytes))


def parse_mountinfo(data: bytes) -> list[Mount]:
    """Parse the content of a ``mountinfo`` file (see proc_pid_mountinfo(5))."""
    mounts = []
    for line in data.splitlines():
        fields = line.split(b" ")
        if b"-" not in fields[6:]:
            continue  # Malformed line.
        separator = fields.index(b"-", 6)
        if len(fields) < separator + 3:
            continue
        mounts.append(
            Mount(
                device=fields[2].decode(),
                root=_unescape(fields[3]),
                point=_unescape(fields[4]),
                fstype=_unescape(fields[separator + 1]),
                source=_unescape(fields[separator + 2]),
            )
        )
    return mounts


def read_mounts(path: str = "/proc/self/mountinfo") -> list[Mount] | None:
    """The mounts of this process, ``None`` when unknown."""
    try:
        with open(path, "rb") as file:
            return parse_mountinfo(file.read())
    except OSError:
        return None


def mount_of(mounts: Sequence[Mount], path: str) -> Mount | None:
    """The mount holding ``path`` (the last one mounted on the deepest mount point)."""
    best = None
    for mount in mounts:
        if mount.contains(path) and (best is None or len(mount.point) >= len(best.point)):
            best = mount
    return best


def _related_sources(source1: str, source2: str) -> bool:
    return source1 == source2 or _inside(source1, source2) or _inside(source2, source1)


def possible_aliases(mounts: Sequence[Mount]) -> list[tuple[Mount, Mount]]:
    """Pairs of network or FUSE mounts that may be the same file system mounted twice.

    Such mounts get different device numbers, so that the inodes cannot tell that they alias:
    same file-system type and the same source (or a source inside the other), as
    ``//server/share`` and ``//server/share/sub``.
    """
    pairs = []
    for i, mount1 in enumerate(mounts):
        if mount1.fstype not in NETWORK_FILE_SYSTEMS and not mount1.fstype.startswith("fuse."):
            continue
        for mount2 in mounts[i + 1 :]:
            if (
                mount2.fstype == mount1.fstype
                and mount2.device != mount1.device
                and _related_sources(mount1.source, mount2.source)
            ):
                pairs.append((mount1, mount2))
    return pairs


# PATTERNS AND EXCLUDES ########################################################


@dataclass(frozen=True)
class Pattern:
    """A shell pattern of :class:`Patterns`, compiled."""

    text: str
    """As given."""
    directories: bool
    """Whether it matches directories only (a trailing ``/``)."""
    path: bool
    """Whether it matches the absolute path of an entry (it holds a ``/``), else its name."""
    regex: re.Pattern[str]
    """What the name, or the absolute path, must match in full."""
    prefix: str = ""
    """For a path pattern: the literal text before its first wildcard, with which every path
    that it matches starts."""
    fragment: str | None = None
    """For a name pattern: a text that ``"\\0" + NAME + "\\0"`` holds for every name that it
    matches (``None`` when it has no literal character): see :func:`name_fragment`."""


class Patterns:
    """Shell patterns matching the entries of a tree (excludes, and the rules of PLAN.md
    2.3.10).

    A pattern without ``/`` (a trailing one aside) is matched against the name of an entry, a
    pattern with a ``/`` against its absolute path (made absolute and normalized, ``~``
    expanded), with the shell wildcards of :mod:`fnmatch`: whole names or paths (``*.pyc``
    does not match ``x.pyc.orig``), ``*`` also matching ``/`` in a path (``*/docs/_build``
    matches that directory in every copy of a project). A trailing ``/`` restricts a pattern
    to directories (``build/`` does not match a script named ``build``).
    """

    def __init__(self, patterns: Sequence[str] = ()) -> None:
        self.patterns = tuple(patterns)
        self.compiled = tuple(_compile(text) for text in self.patterns)
        self._any_name = _union([pattern for pattern in self.compiled if not pattern.path])
        self._any_path = _union([pattern for pattern in self.compiled if pattern.path])

    def __bool__(self) -> bool:
        return bool(self.patterns)

    def __repr__(self) -> str:
        return f"Patterns({self.patterns!r})"

    @property
    def has_paths(self) -> bool:
        """Whether some patterns match paths (whose matching needs the paths of the entries)."""
        return self._any_path is not None

    def match(self, path: str, name: str, is_dir: bool = False) -> int | None:
        """The number of the first pattern matching the entry ``name`` at the absolute ``path``
        (a directory if ``is_dir``), ``None`` if none does."""
        if not (
            (self._any_name is not None and self._any_name.fullmatch(name))
            or (self._any_path is not None and self._any_path.fullmatch(path))
        ):
            return None
        for number, pattern in enumerate(self.compiled):
            if (is_dir or not pattern.directories) and pattern.regex.fullmatch(
                path if pattern.path else name
            ):
                return number
        return None

    def match_name(self, name: str, is_dir: bool = False) -> int | None:
        """The number of the first name pattern (not a path pattern) matching the entry
        ``name`` (a directory if ``is_dir``), ``None`` if none does."""
        if self._any_name is None or not self._any_name.fullmatch(name):
            return None
        for number, pattern in enumerate(self.compiled):
            if (
                not pattern.path
                and (is_dir or not pattern.directories)
                and pattern.regex.fullmatch(name)
            ):
                return number
        return None


def _compile(text: str) -> Pattern:
    body = text.rstrip("/")
    directories = body != text
    if "/" in body:
        normalized = normalize_pattern(body)
        prefix = re.split(r"[*?[]", normalized, maxsplit=1)[0]
        return Pattern(text, directories, True, _regex(normalized), prefix=prefix)
    return Pattern(text, directories, False, _regex(body), fragment=name_fragment(body))


def name_fragment(pattern: str) -> str | None:
    """A text that ``"\\0" + NAME + "\\0"`` holds for every ``NAME`` matching the shell pattern
    ``pattern`` (``None`` if it has no literal character): its longest run of literal
    characters, with a ``"\\0"`` on the side where the run starts or ends the pattern (``*.git``
    gives ``".git\\0"``, ``__pycache__`` gives ``"\\0__pycache__\\0"``).

    The names of a tree can then be searched together, joined by ``"\\0"``: a fast filter
    before :meth:`Patterns.match`, whatever the number of distinct names.
    """
    if not pattern:
        return "\0\0"  # Only the empty name, which no entry has.
    runs: list[tuple[int, int]] = []
    start = position = 0
    while position < len(pattern):
        char = pattern[position]
        if char not in "*?[":
            position += 1
            continue
        if start < position:
            runs.append((start, position))
        position += 1
        if char == "[":  # A set of characters, up to its "]" ("[]...]" and "[!]...]" hold one).
            close = position + (pattern[position : position + 1] == "!")
            close = pattern.find("]", close + (pattern[close : close + 1] == "]"))
            if close >= 0:  # Otherwise a literal "[" for fnmatch: left out all the same.
                position = close + 1
        start = position
    if start < len(pattern):
        runs.append((start, len(pattern)))
    if not runs:
        return None
    length = len(pattern)
    first, stop = max(runs, key=lambda run: run[1] - run[0] + (run[0] == 0) + (run[1] == length))
    return "\0" * (first == 0) + pattern[first:stop] + "\0" * (stop == length)


class Excludes:
    """The entries that the user does not want scanned.

    The entries matching the ``patterns`` (:class:`Patterns`), and ``paths`` exactly, for
    ``reason`` (the files of the catalog). The roots themselves are never excluded.
    """

    def __init__(
        self,
        patterns: Sequence[str] = (),
        paths: Collection[str] = (),
        reason: str = "the pydfm catalog",
    ) -> None:
        self.patterns = tuple(patterns)
        self.paths = frozenset(paths)
        self.reason = reason
        self._patterns = Patterns(self.patterns)

    def __bool__(self) -> bool:
        return bool(self.patterns or self.paths)

    def __repr__(self) -> str:
        return f"Excludes({self.patterns!r}, {sorted(self.paths)!r})"

    def match(self, path: str, name: str, is_dir: bool = False) -> str | None:
        """Why the entry ``name`` at ``path`` (a directory if ``is_dir``) is excluded, ``None``
        if it is not."""
        if path in self.paths:
            return self.reason
        number = self._patterns.match(path, name, is_dir)
        return None if number is None else f"matches {self.patterns[number]!r}"


def normalize_pattern(pattern: str) -> str:
    """A path pattern made absolute and normalized (a name pattern is returned unchanged)."""
    if "/" not in pattern:
        return pattern
    return os.path.abspath(os.path.expanduser(pattern))


def _regex(pattern: str) -> re.Pattern[str]:
    return re.compile(fnmatch.translate(pattern), re.DOTALL)


def _union(patterns: list[Pattern]) -> re.Pattern[str] | None:
    if not patterns:
        return None
    return re.compile("|".join(f"(?:{p.regex.pattern})" for p in patterns), re.DOTALL)


NO_EXCLUDES = Excludes()


# SCAN #########################################################################


def _open(path: str, flags: int) -> int:
    """Open ``path`` with ``O_NOATIME`` when allowed (files of the user), without otherwise."""
    try:
        return os.open(path, flags | os.O_NOATIME | os.O_CLOEXEC)
    except PermissionError:
        return os.open(path, flags | os.O_CLOEXEC)


def _status_of(error: OSError) -> Status:
    if isinstance(error, FileNotFoundError):
        return Status.VANISHED
    if error.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENXIO):
        return Status.CHANGED  # Replaced by a symbolic link, a file, a socket...
    return Status.UNREADABLE


def _detail(error: OSError) -> str:
    return error.strerror or str(error)


def _listed_as_directory(entry: "os.DirEntry[str]") -> bool:
    """Whether the listing gives ``entry`` as a directory (its type in the directory, or an
    ``lstat`` where the file system does not give it)."""
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _kind_of(mode: int) -> Kind:
    if stat.S_ISDIR(mode):
        return Kind.DIRECTORY
    if stat.S_ISREG(mode):
        return Kind.FILE
    if stat.S_ISLNK(mode):
        return Kind.SYMLINK
    return Kind.SPECIAL


@dataclass(frozen=True)
class _Listed:
    """An entry of a directory listing."""

    name: str
    st: os.stat_result | None
    error: OSError | None = None
    target: bytes | None = None
    excluded: str | None = None
    """Why the entry is excluded (it is then not stat'ed)."""
    directory: bool = False
    """Whether the listing gives it as a directory: the kind of an entry without status
    (excluded, or whose ``lstat`` failed), for the patterns restricted to directories."""


@dataclass
class _Frame:
    """A directory being scanned."""

    index: int
    path: str
    entries: Iterator[_Listed]
    mtime_ns: int
    ctime_ns: int


class _Scanner:  # pylint: disable=too-many-instance-attributes
    """The state of one :func:`scan`."""

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        mounts: list[Mount] | None,
        cross_mounts: bool,
        hooks: Hooks,
        excludes: Excludes,
        cache_tags: bool = False,
    ) -> None:
        self.tree = Tree()
        self.mounts = mounts
        self.mount_points = None if mounts is None else {mount.point for mount in mounts}
        self.cross_mounts = cross_mounts
        self.hooks = hooks
        self.excludes = excludes
        self.cache_tags = cache_tags
        """Whether to read the :data:`CACHE_TAG` files (:attr:`Tree.tagged`)."""
        self.directories: dict[tuple[int, int], int] = {}
        """Directories entered, by ``(st_dev, st_ino)`` (aliases)."""
        self.inodes: dict[tuple[int, int], int] = {}
        """Regular files, by ``(st_dev, st_ino)``: their first entry (hard links)."""
        self.crossed: list[str] = []
        """Mount points entered."""
        self.tag_failures: dict[int, ContentError] = {}
        """The tags that could not be read, by first link (their hard links share it)."""

    def scan_root(self, path: str, real_path: str) -> Root:
        """Scan the tree of one root."""
        try:
            st = os.stat(real_path, follow_symlinks=False)
        except OSError as error:
            self.tree.issues.append(
                Issue(real_path, ISSUE_KINDS[_status_of(error)], _detail(error))
            )
            return Root(path, real_path, "error")
        if not stat.S_ISDIR(st.st_mode):
            self.tree.issues.append(Issue(real_path, "unreadable", "not a directory"))
            return Root(path, real_path, "error")
        other = self.directories.get((st.st_dev, st.st_ino))
        if other is not None:
            return Root(path, real_path, "same-directory", other=self.tree.path(other))
        index = self.tree.append(-1, real_path, Kind.DIRECTORY, st=st)
        self._walk(index, real_path)
        return Root(path, real_path, "scanned", node=index)

    def _walk(self, root: int, root_path: str) -> None:
        stack: list[_Frame] = []
        self._enter(root, root_path, stack)
        while stack:
            frame = stack[-1]
            listed = next(frame.entries, None)
            if listed is None:
                stack.pop()
                self._leave(frame)
                continue
            path = os.path.join(frame.path, listed.name)
            index = self._add(frame.index, path, listed)
            if self.tree.kind[index] == Kind.DIRECTORY and self.tree.status[index] == Status.OK:
                self._enter(index, path, stack)

    def _add(self, parent: int, path: str, listed: _Listed) -> int:
        tree = self.tree
        st = listed.st
        if st is None:
            kind = Kind.DIRECTORY if listed.directory else Kind.UNKNOWN  # Not entered.
            index = tree.append(parent, listed.name, kind)
            if listed.excluded is not None:
                tree.set_status(index, Status.EXCLUDED, listed.excluded)
                return index
            error = listed.error or OSError("no status")
            tree.set_status(index, _status_of(error), _detail(error))
            return index
        kind = _kind_of(st.st_mode)
        first_link = -1
        if kind == Kind.FILE:
            first_link = self.inodes.setdefault((st.st_dev, st.st_ino), len(tree))
        index = tree.append(parent, listed.name, kind, st=st, first_link=first_link)
        if listed.target is not None:
            tree.target[index] = listed.target
        elif kind == Kind.SPECIAL:
            tree.special[index] = (stat.S_IFMT(st.st_mode), st.st_rdev)
        if listed.error is not None:
            tree.set_status(index, _status_of(listed.error), _detail(listed.error))
        elif self._is_mount_point(path, st, parent):
            if self.cross_mounts and kind == Kind.DIRECTORY:
                self.crossed.append(path)
            else:
                tree.set_status(index, Status.MOUNT_POINT, "mount point, not entered")
        if kind == Kind.DIRECTORY and tree.status[index] == Status.OK:
            other = self.directories.get((st.st_dev, st.st_ino))
            if other is not None:
                tree.set_status(index, Status.ALIAS, f"same directory as {tree.path(other)}")
        elif self.cache_tags and kind == Kind.FILE and listed.name == CACHE_TAG:
            self._read_tag(index, parent, path, st)
        return index

    def _read_tag(self, index: int, parent: int, path: str, st: os.stat_result) -> None:
        """Read the regular file ``index``, a :data:`CACHE_TAG` of the directory ``parent``
        (PLAN.md I5): if it fails, the file gets the status of the failure (at the end of the
        scan: with its hard links)."""
        if self.tree.status[index] != Status.OK or st.st_size < len(CACHE_TAG_SIGNATURE):
            return  # Not a file that can be read (a mount point...), or too short.
        if self.hooks.before_open is not None:
            self.hooks.before_open(path)
        try:
            if read_cache_tag(path, FileState.of(st)):
                self.tree.tagged.add(parent)
        except ContentError as error:
            self.tag_failures[self.tree.first_link[index]] = error

    def record_tag_failures(self) -> None:
        """Set the status of the tags that could not be read (hard links share it)."""
        if not self.tag_failures:
            return
        tree = self.tree
        for index in range(len(tree)):
            if tree.kind[index] == Kind.FILE:
                failure = self.tag_failures.get(tree.first_link[index])
                if failure is not None:
                    tree.set_status(index, failure.status, failure.detail)

    def _is_mount_point(self, path: str, st: os.stat_result, parent: int) -> bool:
        if self.mount_points is None:  # No mountinfo: fall back to device changes.
            return st.st_dev != self.tree.dev[parent]
        return path in self.mount_points

    def _enter(self, index: int, path: str, stack: list[_Frame]) -> None:
        """List the directory ``index`` and push it on ``stack`` (or record why it cannot)."""
        tree = self.tree
        self.directories[(tree.dev[index], tree.ino[index])] = index
        tree.devices.setdefault(tree.dev[index], index)
        try:
            fd = _open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as error:
            tree.set_status(index, _status_of(error), _detail(error))
            return
        try:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != (tree.dev[index], tree.ino[index]):
                tree.set_status(index, Status.CHANGED, "replaced during the scan")
                return
            with os.scandir(fd) as iterator:
                entries = [self._stat(fd, path, entry) for entry in iterator]
        except OSError as error:
            tree.set_status(index, _status_of(error), _detail(error))
            return
        finally:
            os.close(fd)
        # By name as bytes: the order of a catalog, whatever the encoding of the names.
        entries.sort(key=lambda listed: os.fsencode(listed.name))
        stack.append(_Frame(index, path, iter(entries), st.st_mtime_ns, st.st_ctime_ns))
        if self.hooks.progress is not None:
            self.hooks.progress(Progress("scan", entries=len(tree)))

    def _stat(self, fd: int, directory: str, entry: "os.DirEntry[str]") -> _Listed:
        name = entry.name
        if self.excludes:
            is_dir = _listed_as_directory(entry)
            if reason := self.excludes.match(os.path.join(directory, name), name, is_dir):
                return _Listed(name, None, excluded=reason, directory=is_dir)
        if self.hooks.before_stat is not None:
            self.hooks.before_stat(os.path.join(directory, name))
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError as error:
            return _Listed(name, None, error, directory=_listed_as_directory(entry))
        if stat.S_ISLNK(st.st_mode):
            try:
                return _Listed(name, st, target=os.readlink(os.fsencode(name), dir_fd=fd))
            except OSError as error:
                return _Listed(name, st, error)
        return _Listed(name, st)

    def _leave(self, frame: _Frame) -> None:
        """Close the subtree of a directory, and check that it did not change meanwhile."""
        tree = self.tree
        tree.close(frame.index)
        try:
            st = os.stat(frame.path, follow_symlinks=False)
        except OSError as error:
            tree.set_status(frame.index, _status_of(error), _detail(error))
            return
        before = (tree.dev[frame.index], tree.ino[frame.index], frame.mtime_ns, frame.ctime_ns)
        if (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns) != before:
            tree.set_status(frame.index, Status.CHANGED, "modified during the scan")


def _covering_root(index: int, real_paths: Sequence[str]) -> int | None:
    """The root that covers the root ``index``: the outermost root holding it, or the first
    root with the same path."""
    real_path = real_paths[index]
    best = None
    for other, other_path in enumerate(real_paths):
        if other_path == real_path:
            covers = other < index
        else:
            covers = _inside(real_path, other_path)
        if covers and (best is None or len(other_path) < len(real_paths[best])):
            best = other
    return best


def _stops_before(outer: str, inner: str, mounts: list[Mount] | None, cross_mounts: bool) -> bool:
    """Whether the scan of ``outer`` stops at a mount point before reaching ``inner``."""
    if cross_mounts or mounts is None:
        return False
    return any(_inside(mount.point, outer) and mount.contains(inner) for mount in mounts)


def _check_aliased_mounts(tree: Tree, mounts: list[Mount], crossed: list[str]) -> None:
    """Warn about the mounts scanned that may be the same network file system."""
    used = [mount_of(mounts, root.real_path) for root in tree.roots if root.node is not None]
    used += [mount_of(mounts, path) for path in crossed]
    distinct = list({id(mount): mount for mount in used if mount is not None}.values())
    for mount1, mount2 in possible_aliases(distinct):
        detail = (
            f"may be the same {mount1.fstype} file system as {mount2.point} "
            f"({mount1.source}, {mount2.source}): their duplicates may be aliases"
        )
        tree.issues.append(Issue(mount1.point, "possible-alias", detail))


def scan(  # pylint: disable=too-many-arguments
    roots: Sequence[str | os.PathLike[str]],
    *,
    cross_mounts: bool = False,
    hooks: Hooks = NO_HOOKS,
    mounts: list[Mount] | None = None,
    excludes: Excludes = NO_EXCLUDES,
    cache_tags: bool = False,
) -> Tree:
    """Scan the directory trees rooted at ``roots`` (file contents are not read).

    Mount points below the roots are entered only if ``cross_mounts`` is true; ``mounts``
    defaults to :func:`read_mounts`. The entries matching ``excludes`` are recorded as
    excluded, and neither stat'ed nor entered. With ``cache_tags``, the first bytes of the
    regular files named :data:`CACHE_TAG` are read (:func:`read_cache_tag`): the directories
    holding a valid one are :attr:`Tree.tagged`.
    """
    if mounts is None:
        mounts = read_mounts()
    scanner = _Scanner(mounts, cross_mounts, hooks, excludes, cache_tags)
    tree = scanner.tree
    given = [os.fspath(root) for root in roots]
    real_paths = [os.path.realpath(path) for path in given]
    for index, (path, real_path) in enumerate(zip(given, real_paths)):
        covering = _covering_root(index, real_paths)
        if covering is not None and not _stops_before(
            real_paths[covering], real_path, mounts, cross_mounts
        ):
            relation = "same-directory" if real_paths[covering] == real_path else "inside"
            tree.roots.append(Root(path, real_path, relation, other=real_paths[covering]))
        else:
            tree.roots.append(scanner.scan_root(path, real_path))
    scanner.record_tag_failures()
    if mounts is not None:
        _check_aliased_mounts(tree, mounts, scanner.crossed)
    return tree


# CONTENTS ###################################################################


class FileState(NamedTuple):
    """What must not change while a file is read."""

    dev: int
    ino: int
    size: int
    mtime_ns: int
    ctime_ns: int

    @classmethod
    def of(cls, st: os.stat_result) -> "FileState":
        """The state recorded in ``st``."""
        return cls(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


class ContentError(Exception):
    """The content of a file could not be read consistently."""

    def __init__(self, status: Status, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class ReadCancelled(Exception):
    """A read stopped before its end because it was asked to (an interrupted scan)."""


def _advise(fd: int, advice: int) -> None:
    try:
        os.posix_fadvise(fd, 0, 0, advice)
    except OSError:  # Not supported by the file system: only an optimization.
        pass


def _open_file(path: str, expected: FileState) -> int:
    """Open the regular file at ``path``, which must still be in the state ``expected``."""
    try:
        fd = _open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise ContentError(_status_of(error), _detail(error)) from error
    try:
        before = os.fstat(fd)
    except OSError as error:
        os.close(fd)
        raise ContentError(_status_of(error), _detail(error)) from error
    if not stat.S_ISREG(before.st_mode) or FileState.of(before) != expected:
        os.close(fd)
        raise ContentError(Status.CHANGED, "changed between its listing and its reading")
    return fd


class Stop(Protocol):  # pylint: disable=too-few-public-methods
    """What tells a read to stop (a :class:`threading.Event`, or a multiprocessing one)."""

    def is_set(self) -> bool:
        """Whether to stop."""


def read_digests(  # pylint: disable=too-many-locals
    path: str, expected: FileState, stop: Stop | None = None, block: int | None = None
) -> tuple[bytes, bytes]:
    """Return the digest (:data:`HASH_NAME`) and the partial digest of the content of the
    regular file at ``path``, read whole.

    ``expected`` is the state of the file when it was stat'ed: the file must still be a
    regular file in that state when opened, and stay in it while it is read (PLAN.md I5).
    Raise :class:`ContentError` otherwise, or when it cannot be read; :class:`ReadCancelled`
    if ``stop`` is set meanwhile. The pages read are dropped from the page cache afterwards,
    so that streaming a volume does not evict the cached metadata (2.4.4). ``block`` is the
    size of the head and of the tail (:data:`PARTIAL_BLOCK` by default).
    """
    fd = _open_file(path, expected)
    with io.FileIO(fd, "r", closefd=True) as file:
        try:
            _advise(fd, os.POSIX_FADV_SEQUENTIAL)
            hasher = hashlib.new(HASH_NAME)
            buffer = bytearray(CHUNK_SIZE)
            view = memoryview(buffer)
            block = PARTIAL_BLOCK if block is None else block
            total, head, tail = 0, b"", b""
            while count := file.readinto(buffer):
                chunk = view[:count]
                hasher.update(chunk)
                if total < block:
                    head += chunk[: block - total]
                tail = (
                    chunk[count - block :].tobytes() if count >= block else (tail + chunk)[-block:]
                )
                total += count
                if stop is not None and stop.is_set():
                    raise ReadCancelled(path)
            if total != expected.size or FileState.of(os.fstat(fd)) != expected:
                raise ContentError(Status.CHANGED, "changed while it was read")
        except OSError as error:
            raise ContentError(_status_of(error), _detail(error)) from error
        finally:
            _advise(fd, os.POSIX_FADV_DONTNEED)
    if total <= block:
        data = head
    elif total <= 2 * block:
        data = head + tail[-(total - block) :]
    else:
        data = head + tail
    return hasher.digest(), _partial_digest(data)


def read_digest(path: str, expected: FileState) -> bytes:
    """The digest of the regular file at ``path``, read whole (see :func:`read_digests`)."""
    return read_digests(path, expected)[0]


def read_partial(path: str, expected: FileState, block: int | None = None) -> bytes:
    """Return the partial digest of the regular file at ``path``: its head and tail only
    (:func:`partial_input`), with the checks of :func:`read_digests`."""
    fd = _open_file(path, expected)
    try:
        _advise(fd, os.POSIX_FADV_RANDOM)  # No readahead: it would read 3 times as much.
        size, block = expected.size, PARTIAL_BLOCK if block is None else block
        head = os.pread(fd, min(size, block), 0)
        tail = (
            os.pread(fd, min(size - block, block), max(block, size - block))
            if size > block
            else b""
        )
        if len(head) + len(tail) != min(size, 2 * block):
            raise ContentError(Status.CHANGED, "changed while it was read")
        if FileState.of(os.fstat(fd)) != expected:
            raise ContentError(Status.CHANGED, "changed while it was read")
    except OSError as error:
        raise ContentError(_status_of(error), _detail(error)) from error
    finally:
        _advise(fd, os.POSIX_FADV_DONTNEED)
        os.close(fd)
    return _partial_digest(head + tail)


def read_cache_tag(path: str, expected: FileState) -> bool:
    """Whether the regular file at ``path`` starts with :data:`CACHE_TAG_SIGNATURE`: only
    these bytes are read, with the checks of :func:`read_digests` (which raise
    :class:`ContentError`)."""
    size = len(CACHE_TAG_SIGNATURE)
    if expected.size < size:
        return False
    fd = _open_file(path, expected)
    try:
        head = os.pread(fd, size, 0)
        if len(head) != size or FileState.of(os.fstat(fd)) != expected:
            raise ContentError(Status.CHANGED, "changed while it was read")
    except OSError as error:
        raise ContentError(_status_of(error), _detail(error)) from error
    finally:
        _advise(fd, os.POSIX_FADV_DONTNEED)
        os.close(fd)
    return head == CACHE_TAG_SIGNATURE


def files_to_hash(
    tree: Tree, first: int = 0, stop: int | None = None, steps: Steps = NO_STEPS
) -> list[int]:
    """The entries whose content needs a class: the non-empty regular files that are OK,
    one per inode (the first link); those of the range ``first`` to ``stop`` only, if given
    (the entries counted in the current pass of ``steps``)."""
    return [
        index
        for index in steps.range(first, len(tree) if stop is None else stop)
        if tree.kind[index] == Kind.FILE
        and tree.status[index] == Status.OK
        and tree.first_link[index] == index
        and tree.size[index] > 0
    ]
