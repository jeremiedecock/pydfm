# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""Scan directory trees into a table of entries (the facts), then hash the regular files.

:func:`scan` records one entry per path, in preorder (depth first, the children of a
directory sorted by name), with its type, its identity ``(st_dev, st_ino)``, its size, times
and status, from a single ``lstat`` per entry. Nothing is followed: a symbolic link is
recorded with its target, a special file (FIFO, socket, device) with its type and is never
opened. Roots are resolved with :func:`os.path.realpath`; a root met twice (same path, same
directory inode, or inside another root) is scanned once. Mount points below a root are
recorded and not entered, unless asked (they come from ``/proc/self/mountinfo``, not from
``st_dev`` changes, which every btrfs subvolume has).

:func:`read_contents` then hashes the content of every non-empty regular file, once per
inode, following PLAN.md I5: ``lstat`` (during the scan), ``open(O_NOFOLLOW | O_NONBLOCK |
O_NOATIME)``, ``fstat`` (same inode, size and times as the ``lstat``), read and hash,
``fstat`` again. Any difference marks the entry "changed".

Errors are recorded as :class:`Issue` objects and in the status of the entries, never fatal.
An entry whose status is not :attr:`Status.OK` makes every directory holding it incomplete:
the analysis never reports it as a duplicate of anything; so do the entries excluded by the
user (:class:`Excludes`), which are recorded but never stat'ed nor entered. The scan never
writes to the scanned trees: files and directories are opened with ``O_NOATIME`` when allowed.
"""

__all__ = [
    "HASH_NAME",
    "ContentError",
    "Excludes",
    "FileState",
    "Hooks",
    "Issue",
    "Kind",
    "Mount",
    "Progress",
    "Root",
    "Status",
    "Tree",
    "files_to_hash",
    "normalize_pattern",
    "parse_mountinfo",
    "possible_aliases",
    "read_contents",
    "read_digest",
    "read_mounts",
    "scan",
]

import errno
import fnmatch
import hashlib
import io
import os
import re
import stat
import time
from array import array
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field
from enum import IntEnum
from typing import NamedTuple

HASH_NAME = "sha256"
"""The content hash (PLAN.md I4, decision 13)."""

CHUNK_SIZE = 1 << 20
"""Size of the reads when hashing a file (1 MiB)."""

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


@dataclass(frozen=True)
class Progress:
    """Progress of a scan (phase ``scan``) or of the hashing of the files (phase ``read``)."""

    phase: str
    entries: int
    files_done: int = 0
    files_total: int = 0
    bytes_done: int = 0
    bytes_total: int = 0


@dataclass(frozen=True)
class Hooks:
    """Optional callbacks: progress reports, and injection points for the tests."""

    progress: Callable[[Progress], None] | None = None
    before_stat: Callable[[str], None] | None = None
    """Called with the path of an entry after it has been listed and before its ``lstat``."""
    before_open: Callable[[str], None] | None = None
    """Called with the path of a file after its ``lstat`` and before it is opened to be read."""
    clock: Callable[[], int] = time.time_ns
    """The wall clock (nanoseconds since the epoch), compared with the times of the files."""


NO_HOOKS = Hooks()


def _new_array(typecode: str) -> "array[int]":
    return array(typecode)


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
    digest: dict[int, bytes] = field(default_factory=dict)
    """Content digest of the regular files, by first entry of their inode."""
    roots: list[Root] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    read_files: int = 0
    """Number of files (inodes) read, or hashed for a tree loaded from a catalog."""
    read_bytes: int = 0
    hash_name: str = HASH_NAME
    devices: dict[int, int] = field(default_factory=dict)
    """The first directory entered on each device (``st_dev``)."""
    detail: dict[int, str] = field(default_factory=dict)
    """What happened to each entry whose status is not OK."""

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


# EXCLUDES #####################################################################


class Excludes:
    """The entries that the user does not want scanned.

    A pattern without ``/`` is matched against the name of every entry, a pattern with a ``/``
    against its absolute path (made absolute and normalized, ``~`` expanded), with the shell
    wildcards of :mod:`fnmatch` (``*`` also matches ``/`` in a path). ``paths`` are excluded
    exactly, for ``reason`` (the files of the catalog). The roots themselves are never
    excluded.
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
        self._names = [(p, _regex(p)) for p in self.patterns if "/" not in p]
        self._paths = [(p, _regex(normalize_pattern(p))) for p in self.patterns if "/" in p]
        self._any_name = _union(self._names)
        self._any_path = _union(self._paths)

    def __bool__(self) -> bool:
        return bool(self.patterns or self.paths)

    def __repr__(self) -> str:
        return f"Excludes({self.patterns!r}, {sorted(self.paths)!r})"

    def match(self, path: str, name: str) -> str | None:
        """Why the entry ``name`` at ``path`` is excluded, ``None`` if it is not."""
        if path in self.paths:
            return self.reason
        for text, union, patterns in (
            (name, self._any_name, self._names),
            (path, self._any_path, self._paths),
        ):
            if union is not None and union.fullmatch(text):
                pattern = next(p for p, regex in patterns if regex.fullmatch(text))
                return f"matches {pattern!r}"
        return None


def normalize_pattern(pattern: str) -> str:
    """A path pattern made absolute and normalized (a name pattern is returned unchanged)."""
    if "/" not in pattern:
        return pattern
    return os.path.abspath(os.path.expanduser(pattern))


def _regex(pattern: str) -> re.Pattern[str]:
    return re.compile(fnmatch.translate(pattern), re.DOTALL)


def _union(patterns: list[tuple[str, re.Pattern[str]]]) -> re.Pattern[str] | None:
    if not patterns:
        return None
    return re.compile("|".join(f"(?:{regex.pattern})" for _, regex in patterns), re.DOTALL)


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


@dataclass
class _Frame:
    """A directory being scanned."""

    index: int
    path: str
    entries: Iterator[_Listed]
    mtime_ns: int
    ctime_ns: int


class _Scanner:  # pylint: disable=too-many-instance-attributes,too-few-public-methods
    """The state of one :func:`scan`."""

    def __init__(
        self, mounts: list[Mount] | None, cross_mounts: bool, hooks: Hooks, excludes: Excludes
    ) -> None:
        self.tree = Tree()
        self.mounts = mounts
        self.mount_points = None if mounts is None else {mount.point for mount in mounts}
        self.cross_mounts = cross_mounts
        self.hooks = hooks
        self.excludes = excludes
        self.directories: dict[tuple[int, int], int] = {}
        """Directories entered, by ``(st_dev, st_ino)`` (aliases)."""
        self.inodes: dict[tuple[int, int], int] = {}
        """Regular files, by ``(st_dev, st_ino)``: their first entry (hard links)."""
        self.crossed: list[str] = []
        """Mount points entered."""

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
            index = tree.append(parent, listed.name, Kind.UNKNOWN)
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
        return index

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
                entries = [self._stat(fd, path, entry.name) for entry in iterator]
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

    def _stat(self, fd: int, directory: str, name: str) -> _Listed:
        if self.excludes and (reason := self.excludes.match(os.path.join(directory, name), name)):
            return _Listed(name, None, excluded=reason)
        if self.hooks.before_stat is not None:
            self.hooks.before_stat(os.path.join(directory, name))
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError as error:
            return _Listed(name, None, error)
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
) -> Tree:
    """Scan the directory trees rooted at ``roots`` (file contents are not read).

    Mount points below the roots are entered only if ``cross_mounts`` is true; ``mounts``
    defaults to :func:`read_mounts`. The entries matching ``excludes`` are recorded as
    excluded, and neither stat'ed nor entered.
    """
    if mounts is None:
        mounts = read_mounts()
    scanner = _Scanner(mounts, cross_mounts, hooks, excludes)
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


def read_digest(path: str, expected: FileState) -> bytes:
    """Return the digest (:data:`HASH_NAME`) of the content of the regular file at ``path``.

    ``expected`` is the state of the file when it was stat'ed: the file must still be a
    regular file in that state when opened, and stay in it while it is read (PLAN.md I5).
    Raise :class:`ContentError` otherwise, or when it cannot be read.
    """
    try:
        fd = _open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise ContentError(_status_of(error), _detail(error)) from error
    with io.FileIO(fd, "r", closefd=True) as file:
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or FileState.of(before) != expected:
                raise ContentError(Status.CHANGED, "changed between its listing and its reading")
            hasher = hashlib.new(HASH_NAME)
            buffer = bytearray(CHUNK_SIZE)
            view = memoryview(buffer)
            total = 0
            while count := file.readinto(buffer):
                hasher.update(view[:count])
                total += count
            if total != expected.size or FileState.of(os.fstat(fd)) != expected:
                raise ContentError(Status.CHANGED, "changed while it was read")
        except OSError as error:
            raise ContentError(_status_of(error), _detail(error)) from error
    return hasher.digest()


def files_to_hash(tree: Tree) -> list[int]:
    """The entries whose content needs a digest: the non-empty regular files that are OK, one
    per inode (the first link)."""
    return [
        index
        for index in range(len(tree))
        if tree.kind[index] == Kind.FILE
        and tree.status[index] == Status.OK
        and tree.first_link[index] == index
        and tree.size[index] > 0
    ]


def read_contents(
    tree: Tree,
    hooks: Hooks = NO_HOOKS,
    on_digest: Callable[[int, bytes, int], None] | None = None,
) -> None:
    """Hash every non-empty regular file of ``tree`` that is OK, once per inode.

    The files whose digest is already known (``tree.digest``) are not read. ``on_digest`` is
    called with the entry, the digest and the time (:attr:`Hooks.clock`) just before the file
    was opened, after each successful read.
    """
    todo = [index for index in files_to_hash(tree) if index not in tree.digest]
    bytes_total = sum(tree.size[index] for index in todo)
    failed: dict[int, ContentError] = {}
    for count, index in enumerate(todo):
        if hooks.progress is not None:
            hooks.progress(
                Progress("read", len(tree), count, len(todo), tree.read_bytes, bytes_total)
            )
        path = tree.path(index)
        if hooks.before_open is not None:
            hooks.before_open(path)
        state = FileState(
            tree.dev[index],
            tree.ino[index],
            tree.size[index],
            tree.mtime_ns[index],
            tree.ctime_ns[index],
        )
        started_ns = hooks.clock()
        try:
            digest = tree.digest[index] = read_digest(path, state)
        except ContentError as error:
            failed[index] = error
            continue
        tree.read_files += 1
        tree.read_bytes += tree.size[index]
        if on_digest is not None:
            on_digest(index, digest, started_ns)
    if hooks.progress is not None:
        hooks.progress(
            Progress("read", len(tree), len(todo), len(todo), tree.read_bytes, bytes_total)
        )
    if failed:  # Hard links share the status of their inode.
        for index in range(len(tree)):
            failure = failed.get(tree.first_link[index]) if tree.kind[index] == Kind.FILE else None
            if failure is not None:
                tree.set_status(index, failure.status, failure.detail)
