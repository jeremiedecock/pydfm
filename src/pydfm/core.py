# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""The analysis: exact duplicate groups of files and directories (PLAN.md, section 2.3).

Usage::

    from pydfm.core import analyze
    from pydfm.report import format_text

    analysis = analyze(["/path/to/tree", "/path/to/another/tree"])
    print(format_text(analysis))

:func:`analyze` scans the trees and reads the files (:mod:`pydfm.scan`), then
:func:`analyze_tree` computes, in one bottom-up pass over the entries, three exact classes
for every entry (Aho-Hopcroft-Ullman canonical naming of unordered trees: no hash at the
directory level, hence no new collision risk):

- the *content* class (relation C of 2.3.1): equal for two regular files with the same bytes
  (same size and SHA-256 digest), two symbolic links with the same target, two special files
  of the same type, and two directories whose entries match one to one with equal kinds and
  classes, recursively, names ignored. Every kind has its own keys, so that an empty
  directory never equals an empty file, nor a directory a file holding a digest;
- the *layout* class (relation N): the same with the names of the entries;
- the *physical* class: the same with the inodes of the non-empty files, so that hard-linked
  copies (``cp -al``) are the same data, not duplicates.

An incomplete entry (unreadable, vanished, changed during the scan, a directory alias, a
mount point not entered) gets a class of its own, and so does every directory holding one:
it is never reported as a duplicate of anything.

Each class with two distinct copies or more is reported once at each of its distinct
*positions* (2.3.4): the members inside copies of a duplicated parent are implied by it, so
that the groups are the top-most ones, without hiding the duplicates that exist inside a
duplicated directory or with a root (B1), and are collapsed (B3). Empty items (empty files,
directories holding only empty items) and hard links are summarized instead.
"""

__all__ = [
    "Analysis",
    "Classes",
    "Copy",
    "Group",
    "HardLinks",
    "Location",
    "Member",
    "Stats",
    "analyze",
    "analyze_tree",
    "locate",
]

import dataclasses
import os
from array import array
from collections import defaultdict
from collections.abc import Hashable, Sequence
from dataclasses import dataclass

from pydfm.scan import NO_HOOKS, Hooks, Issue, Kind, Root, Status, Tree, read_contents, scan


@dataclass(frozen=True)
class Member:
    """A copy shown in a group."""

    path: str
    same_data: tuple[str, ...] = ()
    """Other paths of the same data: hard links of the file, or hard-linked copies of the
    directory (deleting the member alone frees nothing)."""


@dataclass(frozen=True)
class Group:
    """A group of duplicated files or directories (same contents)."""

    kind: str
    """``directory`` or ``file``."""
    size: int
    """Bytes of regular file content in one copy."""
    files: int
    """Regular files in one copy."""
    members: tuple[Member, ...]
    """One copy per distinct position, in scan order."""
    implied_copies: int
    """Further copies inside duplicated directories (implied by a group of their parents)."""
    names_differ: bool
    """Whether the names differ between the copies: the names of their entries,
    recursively, for directories; their own names for files."""
    inside_duplicate: bool
    """Whether every member is inside a duplicated directory (internal duplicates, B1)."""

    @property
    def recoverable(self) -> int:
        """Bytes freed by keeping one member only (the implied copies are counted by the
        groups of their parents)."""
        return self.size * (len(self.members) - 1)


@dataclass(frozen=True)
class HardLinks:
    """The same data under several paths: nothing to recover by deleting one."""

    kind: str
    """``directory`` (hard-linked copies of a tree) or ``file`` (hard links)."""
    size: int
    paths: tuple[str, ...]


@dataclass(frozen=True)
class Stats:  # pylint: disable=too-many-instance-attributes
    """Counts of the entries scanned."""

    directories: int
    files: int
    symlinks: int
    special_files: int
    bytes: int
    """Bytes of the regular files (hard links counted once per path)."""
    read_files: int
    read_bytes: int
    empty_files: int
    """Empty files outside the empty directories."""
    empty_directories: int
    """Top-most directories holding only empty items (or nothing)."""


@dataclass(frozen=True)
class Analysis:  # pylint: disable=too-many-instance-attributes
    """Result of :func:`analyze` (plain data, absolute paths)."""

    roots: tuple[Root, ...]
    stats: Stats
    groups: tuple[Group, ...]
    """The duplicated directories, the duplicated files, then the duplicates inside
    duplicated directories, each by decreasing recoverable bytes."""
    hard_links: tuple[HardLinks, ...]
    issues: tuple[Issue, ...]
    hash_name: str
    tree: Tree
    """The scanned entries (low level)."""
    classes: "Classes"
    """The classes of every entry of ``tree`` (low level)."""
    min_size: int = 0
    """The groups and hard links smaller than this are left out (:meth:`with_min_size`)."""

    @property
    def content_class(self) -> "array[int]":
        """The content class of every entry of ``tree`` (low level)."""
        return self.classes.content

    def with_min_size(self, min_size: int) -> "Analysis":
        """The same analysis without the groups and hard links of less than ``min_size``
        bytes (per copy)."""
        return dataclasses.replace(
            self,
            groups=tuple(group for group in self.groups if group.size >= min_size),
            hard_links=tuple(links for links in self.hard_links if links.size >= min_size),
            min_size=min_size,
        )

    @property
    def partial(self) -> bool:
        """Whether some entries could not be analyzed (see the issues)."""
        return any(issue.is_error for issue in self.issues)

    @property
    def found(self) -> bool:
        """Whether duplicates were found."""
        return bool(self.groups)


def analyze(
    roots: Sequence[str | os.PathLike[str]], *, cross_mounts: bool = False, hooks: Hooks = NO_HOOKS
) -> Analysis:
    """Find the duplicated files and directories of the trees rooted at ``roots``.

    The trees are only read. Mount points below the roots are entered only if
    ``cross_mounts`` is true.
    """
    tree = scan(roots, cross_mounts=cross_mounts, hooks=hooks)
    read_contents(tree, hooks)
    return analyze_tree(tree)


def analyze_tree(tree: Tree) -> Analysis:
    """Analyze the entries of a scanned tree whose files have been read."""
    classes = Classes(tree)
    finder = _GroupFinder(tree, classes)
    groups = finder.groups()
    stats = Stats(
        directories=tree.kind.count(Kind.DIRECTORY),
        files=tree.kind.count(Kind.FILE),
        symlinks=tree.kind.count(Kind.SYMLINK),
        special_files=tree.kind.count(Kind.SPECIAL),
        bytes=sum(tree.size),
        read_files=tree.read_files,
        read_bytes=tree.read_bytes,
        empty_files=classes.top_empty.count(Kind.FILE),
        empty_directories=classes.top_empty.count(Kind.DIRECTORY),
    )
    return Analysis(
        roots=tuple(tree.roots),
        stats=stats,
        groups=tuple(groups),
        hard_links=tuple(finder.hard_links()),
        issues=tuple(tree.issues),
        hash_name=tree.hash_name,
        tree=tree,
        classes=classes,
    )


def _zeros(typecode: str, length: int) -> "array[int]":
    return array(typecode, bytes(array(typecode).itemsize * length))


class Classes:  # pylint: disable=too-many-instance-attributes,too-few-public-methods
    """The classes of every entry, and the facts about their subtrees (low level)."""

    def __init__(self, tree: Tree) -> None:
        length = len(tree)
        self.content = _zeros("q", length)
        self.layout = _zeros("q", length)
        self.physical = _zeros("q", length)
        self.bytes = _zeros("q", length)
        self.files = _zeros("q", length)
        self.empty = bytearray(length)
        """Only empty files and directories in the subtree."""
        self.incomplete = bytearray(length)
        self.top_empty = bytearray(length)
        """The kind of the top-most empty entries, 0 elsewhere."""
        self._table: dict[Hashable, int] = {}
        for index in range(length - 1, -1, -1):  # Children before their parent.
            self._classify(tree, index)
        for index in range(length):
            parent = tree.parent[index]
            if self.empty[index] and (parent < 0 or not self.empty[parent]):
                self.top_empty[index] = tree.kind[index]

    def _intern(self, key: Hashable) -> int:
        """The class of ``key``: equal keys, equal classes."""
        return self._table.setdefault(key, len(self._table))

    def _unique(self) -> int:
        """A class of its own."""
        return self._intern(object())

    def _classify(self, tree: Tree, index: int) -> None:
        kind = tree.kind[index]
        if tree.status[index] != Status.OK:
            self._set_incomplete(index)
        elif kind == Kind.DIRECTORY:
            self._classify_directory(tree, index)
        elif kind == Kind.FILE:
            size = tree.size[index]
            self.files[index] = 1
            self.bytes[index] = size
            if size == 0:
                self.empty[index] = 1
                self._set(index, self._intern(("file", 0)))
            elif (digest := tree.digest.get(tree.first_link[index])) is None:
                self._set_incomplete(index)  # Not read.
            else:
                self._set(index, self._intern(("file", size, digest)))
                self.physical[index] = -1 - tree.first_link[index]  # Negative: one per inode.
        elif kind == Kind.SYMLINK:
            self._set(index, self._intern(("symlink", tree.target[index])))
        else:
            self._set(index, self._intern(("special", *tree.special[index])))

    def _classify_directory(self, tree: Tree, index: int) -> None:
        children = list(tree.children(index))
        if any(self.incomplete[child] for child in children):
            self._set_incomplete(index)
            return
        self.content[index] = self._intern(
            ("dir", tuple(sorted(self.content[child] for child in children)))
        )
        self.layout[index] = self._intern(
            ("layout", tuple(sorted((tree.name[child], self.layout[child]) for child in children)))
        )
        self.physical[index] = self._intern(
            ("physical", tuple(sorted(self.physical[child] for child in children)))
        )
        self.bytes[index] = sum(self.bytes[child] for child in children)
        self.files[index] = sum(self.files[child] for child in children)
        self.empty[index] = all(self.empty[child] for child in children)

    def _set(self, index: int, class_id: int) -> None:
        self.content[index] = self.layout[index] = self.physical[index] = class_id

    def _set_incomplete(self, index: int) -> None:
        self.incomplete[index] = 1
        self._set(index, self._unique())


class _GroupFinder:
    """The groups of duplicates and of hard links of a classified tree."""

    def __init__(self, tree: Tree, classes: Classes) -> None:
        self.tree = tree
        self.classes = classes
        self.members: dict[int, list[int]] = defaultdict(list)
        """The distinct copies (one entry per physical class) of every content class."""
        self.same_data: dict[int, list[int]] = defaultdict(list)
        """The other entries of the same physical class, by first entry."""
        first_of: dict[int, int] = {}
        for index in range(len(tree)):
            if classes.incomplete[index] or classes.empty[index]:
                continue
            kind = tree.kind[index]
            if kind == Kind.FILE or (kind == Kind.DIRECTORY and classes.bytes[index] > 0):
                first = first_of.setdefault(classes.physical[index], index)
                if first != index:
                    self.same_data[first].append(index)
                    continue
            elif kind != Kind.DIRECTORY:
                continue  # Symbolic links and special files only matter in their directory.
            self.members[classes.content[index]].append(index)

    def positions(self, members: list[int]) -> list[int]:
        """One member per distinct position (PLAN.md 2.3.4).

        A root has a position of its own; the other members are grouped by the class of their
        parent: the class-c members of one directory of that class stand for those of all the
        others (the one holding the most, then the first one).
        """
        tree, content = self.tree, self.classes.content
        shown = [member for member in members if tree.parent[member] < 0]
        by_parent_class: dict[int, dict[int, list[int]]] = defaultdict(lambda: defaultdict(list))
        for member in members:
            parent = tree.parent[member]
            if parent >= 0:
                by_parent_class[content[parent]][parent].append(member)
        for by_parent in by_parent_class.values():
            _, best = min(by_parent.items(), key=lambda item: (-len(item[1]), item[0]))
            shown.extend(best)
        return sorted(shown)

    def groups(self) -> list[Group]:
        """The groups of duplicates, sorted."""
        tree, classes = self.tree, self.classes
        shown = {}
        for class_id, members in self.members.items():
            if len(members) >= 2 and len(positions := self.positions(members)) >= 2:
                shown[class_id] = positions
        duplicated_dirs = {
            class_id
            for class_id, members in shown.items()
            if tree.kind[members[0]] == Kind.DIRECTORY
        }
        # Whether a proper ancestor of the entry is a duplicated directory, and the names
        # (files) or layouts (directories) of the entries of each class shown.
        inside = bytearray(len(tree))
        names: dict[int, set[object]] = defaultdict(set)
        for index in range(len(tree)):
            parent = tree.parent[index]
            if parent >= 0 and (inside[parent] or classes.content[parent] in duplicated_dirs):
                inside[index] = 1
            if classes.content[index] in shown:
                if tree.kind[index] == Kind.DIRECTORY:
                    names[classes.content[index]].add(classes.layout[index])
                else:
                    names[classes.content[index]].add(tree.name[index])
        found = []
        for class_id, positions in shown.items():
            group = self._group(
                positions, len(self.members[class_id]), len(names[class_id]) > 1, inside
            )
            section = (group.inside_duplicate, group.kind != "directory")
            found.append(((*section, -group.recoverable, positions[0]), group))
        found.sort(key=lambda item: item[0])
        return [group for _, group in found]

    def _group(
        self, positions: list[int], copies: int, names_differ: bool, inside: bytearray
    ) -> Group:
        tree, first = self.tree, positions[0]
        return Group(
            kind="directory" if tree.kind[first] == Kind.DIRECTORY else "file",
            size=self.classes.bytes[first],
            files=self.classes.files[first],
            members=tuple(
                Member(tree.path(member), tuple(map(tree.path, self.same_data.get(member, ()))))
                for member in positions
            ),
            implied_copies=copies - len(positions),
            names_differ=names_differ,
            inside_duplicate=all(inside[member] for member in positions),
        )

    def hard_links(self) -> list[HardLinks]:
        """The hard-linked copies of directories, and the hard links of files outside them."""
        tree = self.tree
        folded = bytearray(len(tree))
        for first, others in self.same_data.items():
            if tree.kind[first] == Kind.DIRECTORY:
                for other in others:
                    folded[other] = 1
        under_folded = bytearray(len(tree))
        for index in range(len(tree)):
            parent = tree.parent[index]
            if parent >= 0 and (under_folded[parent] or folded[parent]):
                under_folded[index] = 1
        found = []
        for first, others in self.same_data.items():
            entries = [first, *(other for other in others if not under_folded[other])]
            if len(entries) >= 2 and not under_folded[first]:
                kind = "directory" if tree.kind[first] == Kind.DIRECTORY else "file"
                links = HardLinks(kind, self.classes.bytes[first], tuple(map(tree.path, entries)))
                found.append((-links.size, first, links))
        found.sort(key=lambda item: item[:2])
        return [item[2] for item in found]


# COPIES OF ONE ENTRY ##########################################################


@dataclass(frozen=True)
class Copy:
    """Another entry with the same contents as a located entry."""

    path: str
    same_data: bool
    """A hard link of the file, or a hard-linked copy of the directory: the same data, not an
    independent copy."""
    names_differ: bool
    """Whether its name (file) or the names of its entries (directory) differ."""
    mounted: bool = True
    """Whether its root is at its path now (see :attr:`pydfm.scan.Root.mounted`)."""


@dataclass(frozen=True)
class Location:
    """Every copy of the contents of one entry (:func:`locate`)."""

    path: str
    kind: str
    """``directory``, ``file``, ``symlink``, ``special`` or ``unknown``."""
    state: str
    """``ok`` (contents known), ``incomplete`` (not fully known: no copy can be claimed),
    ``empty`` (only empty files and directories: never compared) or ``not-compared``
    (symbolic links and special files only count within their directories)."""
    size: int
    files: int
    copies: tuple[Copy, ...]
    """The other entries with the same contents, in scan order (``ok`` only)."""

    @property
    def found(self) -> bool:
        """Whether an independent copy exists (not only the same data under another path)."""
        return any(not copy.same_data for copy in self.copies)


_KIND_NAMES = {
    Kind.UNKNOWN: "unknown",
    Kind.DIRECTORY: "directory",
    Kind.FILE: "file",
    Kind.SYMLINK: "symlink",
    Kind.SPECIAL: "special",
}


def _root_of(tree: Tree, index: int) -> int:
    while (parent := tree.parent[index]) >= 0:
        index = parent
    return index


def locate(analysis: Analysis, index: int) -> Location:
    """Every copy of the contents of the entry ``index`` of ``analysis.tree``."""
    tree, classes = analysis.tree, analysis.classes
    kind = Kind(tree.kind[index])
    copies: tuple[Copy, ...] = ()
    if classes.incomplete[index]:
        state = "incomplete"
    elif kind not in (Kind.DIRECTORY, Kind.FILE):
        state = "not-compared"
    elif classes.empty[index]:
        state = "empty"
    else:
        state = "ok"
        # Without bytes, the physical class of a directory says nothing (see _GroupFinder).
        shares_data = kind == Kind.FILE or classes.bytes[index] > 0
        names = tree.name if kind == Kind.FILE else classes.layout
        unmounted = {root.node for root in analysis.roots if root.mounted is False}
        copies = tuple(
            Copy(
                path=tree.path(other),
                same_data=shares_data and classes.physical[other] == classes.physical[index],
                names_differ=names[other] != names[index],
                mounted=_root_of(tree, other) not in unmounted,
            )
            for other in range(len(tree))
            if classes.content[other] == classes.content[index] and other != index
        )
    return Location(
        path=tree.path(index),
        kind=_KIND_NAMES[kind],
        state=state,
        size=classes.bytes[index],
        files=classes.files[index],
        copies=copies,
    )
