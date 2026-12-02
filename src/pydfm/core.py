# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock
# pylint: disable=too-many-lines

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
  directory never equals an empty file, nor a directory a file holding a digest. A file
  without a digest (the I/O funnel, :mod:`pydfm.contents`) is unique when no other file has
  its size, or its size and partial digest (head and tail); otherwise it is *unverified*:
  its class is that of the files of the same size (and partial digest) *and name*, a
  candidate that is never claimed a duplicate, and so is every directory holding one;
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

The *containment* (2.3.5) tells, for every directory, what deleting it would lose: the
contents (classes of files, symbolic links, special files and empty directories) all of whose
copies are inside it. The directories that would lose nothing, or almost nothing, without
being exact copies of another directory, are reported with the places where their copies are
(:class:`Redundant`).

The rules of 2.3.10 (:mod:`pydfm.rules`) change what is compared. The *ignored* entries are
analyzed as if they had been deleted beforehand: no class, group, position, containment,
status nor issue of the other entries depends on them (each gets a class of its own, and the
directories are classified without them), only the physical figures do (the bytes freed by
deleting a directory, and the counts of ignored entries and bytes given apart). An *atomic
unit* is one content, keyed by its layout (relation N: the names inside a ``.git`` are data),
and never equal to an entry that is not a unit; the entries inside it are classified as usual,
are copies of the contents outside, but no content of their own: nothing strictly inside a
unit is reported by itself (groups and hard links only inside units are counted, not listed;
its members in other groups are flagged), units are never redundant directories, and a
directory holding a unit is redundant only if an identical unit exists outside it.
"""

__all__ = [
    "ALMOST_REDUNDANT",
    "Analysis",
    "ClassIndex",
    "Classes",
    "Containment",
    "Copy",
    "Group",
    "HardLinks",
    "KIND_NAMES",
    "Location",
    "Member",
    "Redundant",
    "Stats",
    "Unique",
    "Witness",
    "analyze",
    "analyze_tree",
    "compared_files",
    "copy_of",
    "files_to_read",
    "issues_not_ignored",
    "locate",
    "holds_same_data",
    "state_of",
]

import bisect
import dataclasses
import os
import struct
from array import array
from collections import defaultdict
from collections.abc import Collection, Hashable, Mapping, Sequence
from dataclasses import dataclass, field

from pydfm.contents import read_contents
from pydfm.devices import DEFAULT_POLICY, ReadPolicy
from pydfm.rules import (
    IGNORED,
    INSIDE,
    NO_RULES,
    PLAIN,
    UNIT,
    IgnoredDirectory,
    IgnoredTotal,
    Masks,
    Rules,
    roots_of,
)
from pydfm.scan import (
    NO_HOOKS,
    NO_STEPS,
    Hooks,
    Issue,
    Kind,
    Root,
    Status,
    Steps,
    Tree,
    files_to_hash,
    scan,
)


@dataclass(frozen=True)
class Member:  # pylint: disable=too-many-instance-attributes
    """A copy shown in a group."""

    path: str
    same_data: tuple[str, ...] = ()
    """Other paths of the same data: hard links of the file, or hard-linked copies of the
    directory (deleting the member alone frees nothing)."""
    ignored: int = 0
    """The ignored entries that it holds (the top-most ones matching an ignore rule): the
    copies are identical except these entries."""
    ignored_bytes: int = 0
    """The bytes of the regular files of its ignored entries (not in :attr:`Group.size`)."""
    inside_unit: bool = False
    """Whether it is strictly inside an atomic unit: a copy, not to be acted upon by itself."""
    unit: bool = False
    """Whether it is an atomic unit itself."""
    entry: int = field(compare=False, kw_only=True)
    """Its index in :attr:`Analysis.tree` (the members compare by their paths)."""
    same_data_entries: tuple[int, ...] = field(compare=False, kw_only=True)
    """The indices of the paths of :attr:`same_data` in :attr:`Analysis.tree`."""


@dataclass(frozen=True)
class Group:  # pylint: disable=too-many-instance-attributes
    """A group of duplicated files or directories (same contents)."""

    kind: str
    """``directory`` or ``file``."""
    size: int
    """Bytes of regular file content in one copy (the ignored entries aside)."""
    files: int
    """Regular files in one copy (the ignored entries aside)."""
    members: tuple[Member, ...]
    """One copy per distinct position, in scan order."""
    implied_copies: int
    """Further copies inside duplicated directories (implied by a group of their parents)."""
    names_differ: bool
    """Whether the names differ between the copies: the names of their entries,
    recursively, for directories; their own names for files."""
    inside_duplicate: bool
    """Whether every member is inside a duplicated directory (internal duplicates, B1)."""
    verified: bool = True
    """``False`` for candidates: some files were never hashed (preview, or a volume not
    mounted when compared), the members only have the same sizes and names."""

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
    entries: tuple[int, ...] = field(compare=False, kw_only=True)
    """The indices of the paths in :attr:`Analysis.tree`."""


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
    """Files (inodes) whose content was hashed in full."""
    read_bytes: int
    empty_files: int
    """Empty files outside the empty directories."""
    empty_directories: int
    """Top-most directories holding only empty items (or nothing)."""
    unique_files: int = 0
    """Files (inodes) not hashed in full, as no other file has their size, or their size and
    partial digest: unique without being read (or only their head and tail)."""
    unique_bytes: int = 0
    unverified_files: int = 0
    """Files (inodes) never hashed although other files have the same size (and partial
    digest): their duplicates are only candidates (:attr:`Group.verified`)."""
    unverified_bytes: int = 0


ALMOST_REDUNDANT = 0.95
"""The share of its bytes that must exist elsewhere for a directory to be reported as almost
redundant, with the list of its contents found nowhere else."""

WITNESSES = 3
"""The number of directories holding copies kept for each redundant directory."""

IGNORED_DIRECTORIES = 10
"""The number of directories holding the most ignored bytes kept in an analysis."""


@dataclass(frozen=True)
class Witness:
    """A directory holding copies of contents of a redundant directory."""

    path: str
    bytes: int
    """The bytes of the redundant directory whose copies were found there (each byte is
    credited to one place only)."""
    mounted: bool = True
    """Whether its root is at its path now (see :attr:`pydfm.scan.Root.mounted`)."""
    entry: int = field(compare=False, kw_only=True)
    """Its index in :attr:`Analysis.tree`."""


@dataclass(frozen=True)
class Unique:
    """A content of a directory found nowhere else (one entry per content)."""

    path: str
    kind: str
    """``directory`` (an empty one, or a unit), ``file``, ``symlink`` or ``special``."""
    size: int
    unit: bool = False
    """Whether it is an atomic unit (one content, whatever it holds)."""
    entry: int = field(compare=False, kw_only=True)
    """Its index in :attr:`Analysis.tree`."""


@dataclass(frozen=True)
class Redundant:  # pylint: disable=too-many-instance-attributes
    """A directory whose contents all exist elsewhere, or almost all of them (2.3.5), without
    being an exact copy of another directory (those are groups).

    Each directory is judged alone: deleting several of them can lose data, as their copies
    may be in each other (see :attr:`witnesses`).
    """

    path: str
    size: int
    """Bytes of its regular files (the ignored entries aside: :attr:`ignored_bytes`)."""
    files: int
    freed: int
    """Bytes freed by deleting it: less than :attr:`size` when some of its files have hard
    links elsewhere, more when it holds ignored entries."""
    unique: tuple[Unique, ...]
    """Its contents found nowhere else (none when it is fully redundant), by decreasing size
    then in scan order."""
    witnesses: tuple[Witness, ...]
    """The directories holding the most of its copies, by decreasing bytes (a unit for the
    copies inside it)."""
    other_witnesses: int
    """The number of further directories holding some of its copies."""
    ignored: int = 0
    """The ignored entries that it holds (see :attr:`Member.ignored`)."""
    ignored_bytes: int = 0
    entry: int = field(compare=False, kw_only=True)
    """Its index in :attr:`Analysis.tree`."""

    @property
    def fully(self) -> bool:
        """Whether all its contents exist elsewhere."""
        return not self.unique

    @property
    def unique_bytes(self) -> int:
        """Bytes of the contents found nowhere else (one copy each)."""
        return sum(unique.size for unique in self.unique)


@dataclass(frozen=True)
class Analysis:  # pylint: disable=too-many-instance-attributes
    """Result of :func:`analyze` (plain data, absolute paths)."""

    roots: tuple[Root, ...]
    stats: Stats
    groups: tuple[Group, ...]
    """The duplicated directories, the duplicated files, the duplicates inside duplicated
    directories, then the unverified candidates, each by decreasing recoverable bytes."""
    hard_links: tuple[HardLinks, ...]
    issues: tuple[Issue, ...]
    hash_name: str
    tree: Tree
    """The scanned entries (low level)."""
    classes: "Classes"
    """The classes of every entry of ``tree`` (low level)."""
    index: "ClassIndex"
    """The entries of every class (low level)."""
    containment: "Containment"
    """What deleting each directory of ``tree`` would lose (low level)."""
    masks: Masks
    """The entries of ``tree`` that the rules ignore or make atomic units (low level)."""
    redundant: tuple[Redundant, ...] = ()
    """The top-most directories whose contents all exist elsewhere, then those whose contents
    almost all exist elsewhere, each by decreasing bytes freed (exact copies are groups)."""
    min_size: int = 0
    """The groups, hard links and redundant directories smaller than this are left out
    (:meth:`with_min_size`)."""
    rules: Rules = NO_RULES
    """The rules in effect (PLAN.md 2.3.10)."""
    ignored_totals: tuple[IgnoredTotal, ...] = ()
    """What each ignore rule ignores."""
    ignored_directories: tuple[IgnoredDirectory, ...] = ()
    """The directories holding the most ignored bytes (at most :data:`IGNORED_DIRECTORIES`),
    by decreasing bytes."""
    groups_inside_units: int = 0
    """The groups whose members are all inside atomic units: counted, not listed."""

    @property
    def content_class(self) -> "array[int]":
        """The content class of every entry of ``tree`` (low level)."""
        return self.classes.content

    def with_min_size(self, min_size: int) -> "Analysis":
        """The same analysis without the groups, hard links and redundant directories of less
        than ``min_size`` bytes (per copy)."""
        return dataclasses.replace(
            self,
            groups=tuple(group for group in self.groups if group.size >= min_size),
            hard_links=tuple(links for links in self.hard_links if links.size >= min_size),
            redundant=tuple(item for item in self.redundant if item.size >= min_size),
            min_size=min_size,
        )

    @property
    def partial(self) -> bool:
        """Whether some entries could not be analyzed (see the issues)."""
        return any(issue.is_error for issue in self.issues)

    @property
    def found(self) -> bool:
        """Whether duplicates were found (verified ones)."""
        return any(group.verified for group in self.groups)


def analyze(  # pylint: disable=too-many-arguments
    roots: Sequence[str | os.PathLike[str]],
    *,
    cross_mounts: bool = False,
    mode: str = "analysis",
    policy: ReadPolicy = DEFAULT_POLICY,
    hooks: Hooks = NO_HOOKS,
    ignore: Sequence[str] = (),
    atomic: Sequence[str] = (),
    ignore_cache_tags: bool = False,
) -> Analysis:
    """Find the duplicated files and directories of the trees rooted at ``roots``.

    The trees are only read: what the classes need (``mode``: see :mod:`pydfm.contents`), not
    the files that the rules ``ignore``, ``atomic`` and ``ignore_cache_tags`` ignore
    (:class:`~pydfm.rules.Rules`) but in the ``inventory`` mode. Mount points below the roots
    are entered only if ``cross_mounts`` is true.
    """
    rules = Rules(tuple(ignore), tuple(atomic), ignore_cache_tags)
    tree = scan(roots, cross_mounts=cross_mounts, hooks=hooks, cache_tags=ignore_cache_tags)
    files = files_to_read(tree, Masks(tree, rules), mode)
    read_contents(tree, mode=mode, policy=policy, hooks=hooks, files=files)
    return analyze_tree(tree, rules)


def analyze_tree(tree: Tree, rules: Rules = NO_RULES, *, hooks: Hooks = NO_HOOKS) -> Analysis:
    """Analyze the entries of a scanned tree whose files have been read, under ``rules``.

    Its progress is reported to ``hooks`` (phase ``analyze``, by passes over the entries, the
    classes or the groups: :class:`~pydfm.scan.Steps`), whose callback may raise to cancel it.
    """
    steps = Steps(hooks, "analyze")
    masks = Masks(tree, rules, steps)
    files, remap = compared_files(tree, masks, steps)
    classes = Classes(tree, masks, files, remap, steps)
    index = ClassIndex(classes.content, classes.count, steps)
    containment = Containment(tree, classes, index, masks, steps)
    finder = _GroupFinder(tree, classes, masks, steps)
    groups = finder.groups()
    steps.start(len(tree.digest))
    hashed = [index for index in steps.each(tree.digest) if tree.kind[index] == Kind.FILE]
    steps.start(len(files))
    unique = [
        index
        for index in steps.each(files)
        if index not in tree.digest and index not in classes.unresolved
    ]
    stats = Stats(
        directories=tree.kind.count(Kind.DIRECTORY),
        files=tree.kind.count(Kind.FILE),
        symlinks=tree.kind.count(Kind.SYMLINK),
        special_files=tree.kind.count(Kind.SPECIAL),
        bytes=sum(tree.size),
        read_files=len(hashed),
        read_bytes=sum(tree.size[index] for index in hashed),
        empty_files=classes.top_empty.count(Kind.FILE),
        empty_directories=classes.top_empty.count(Kind.DIRECTORY),
        unique_files=len(unique),
        unique_bytes=sum(tree.size[index] for index in unique),
        unverified_files=len(classes.unresolved),
        unverified_bytes=sum(tree.size[index] for index in classes.unresolved),
    )
    return Analysis(
        roots=tuple(tree.roots),
        stats=stats,
        groups=tuple(groups),
        hard_links=tuple(finder.hard_links()),
        issues=(
            *issues_not_ignored(tree, masks),
            *_unverified_issues(tree, classes, rules, steps),
        ),
        hash_name=tree.hash_name,
        tree=tree,
        classes=classes,
        index=index,
        containment=containment,
        masks=masks,
        redundant=tuple(
            _redundant(tree, classes, index, containment, finder.members, masks, steps)
        ),
        rules=rules,
        ignored_totals=masks.totals(),
        ignored_directories=tuple(
            IgnoredDirectory(tree.path(directory), count, size, entry=directory)
            for directory, count, size in masks.holders(tree)[:IGNORED_DIRECTORIES]
        ),
        groups_inside_units=finder.inside_units,
    )


def issues_not_ignored(tree: Tree, masks: Masks) -> list[Issue]:
    """The issues of ``tree``, but those of the entries that ``masks`` ignore (they never make
    a scan nor an analysis partial: the user declared these entries irrelevant)."""
    hidden = {tree.path(index) for index in tree.detail if masks.ignored[index]}
    if not hidden:
        return tree.issues
    return [issue for issue in tree.issues if issue.path not in hidden]


def _unverified_issues(
    tree: Tree, classes: "Classes", rules: Rules, steps: Steps = NO_STEPS
) -> list[Issue]:
    """One issue per root holding unverified files (naming the other rules of its scan, if
    any: the files that they ignored were not read)."""
    tops = list(roots_of(tree))
    counts: dict[int, int] = defaultdict(int)
    steps.start(len(classes.unresolved))
    for index in steps.each(classes.unresolved):  # The roots are disjoint ranges of entries.
        index = classes.remap.get(index, index)
        counts[tops[bisect.bisect_right(tops, index) - 1]] += 1
    scan_rules = {root.node: root.rules for root in tree.roots if root.node is not None}
    issues = []
    for top, count in sorted(counts.items()):
        other = scan_rules.get(top)
        if other is not None and other.equivalent(rules):
            other = None
        issues.append(Issue(tree.path(top), "not-hashed", _not_hashed(count, other)))
    return issues


def _not_hashed(count: int, other: Rules | None) -> str:
    """The detail of the issue of ``count`` unverified files of a root scanned with the
    ``other`` rules than those of the analysis (``None``: the same)."""
    files = "1 file" if count == 1 else f"{count:,} files"
    reasons, again = "a preview, or a volume not mounted when compared", "with every volume"
    if other is not None:
        atomic = ", ".join(map(repr, other.atomic))
        reasons = (
            "a preview, a volume not mounted when compared, or the other rules of its scan, "
            f"which ignored {other.ignoring()}"
            + (f" with the atomic units {atomic}" if atomic else "")
        )
        again = "with the rules of this analysis and every volume"
    return (
        f"{files} never hashed although other files have the same size ({reasons}): their "
        "copies, and the uniqueness of the files of their sizes, are not established (scan "
        f"again in analysis mode {again} mounted)"
    )


def _zeros(typecode: str, length: int) -> "array[int]":
    return array(typecode, bytes(array(typecode).itemsize * length))


class Classes:  # pylint: disable=too-many-instance-attributes,too-few-public-methods
    """The classes of every entry, and the facts about their subtrees (low level).

    With ``masks``, the ignored entries get a class of their own each, and no fact about them
    is counted (no bytes, no files: the directories are classified without them), and the
    units are keyed apart (see :meth:`_make_unit`). ``files`` are the files compared, and
    ``remap`` the first link compared of the files whose first link is ignored (both computed
    by :func:`compared_files` if not given). Its passes are counted by ``steps``.
    """

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        tree: Tree,
        masks: Masks | None = None,
        files: Sequence[int] | None = None,
        remap: Mapping[int, int] | None = None,
        steps: Steps = NO_STEPS,
    ) -> None:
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
        """The kind of the top-most empty entries, 0 elsewhere (none inside a unit)."""
        self.unverified = bytearray(length)
        """Unverified files, and the directories holding one (their classes are candidates)."""
        if files is None:
            files, remap = (
                (files_to_hash(tree), {}) if masks is None else compared_files(tree, masks)
            )
        self.unresolved = _unresolved(tree, files, steps)
        """The files (first links) without a digest that may have a copy."""
        self.remap: Mapping[int, int] = remap or {}
        """The first link compared of the files whose first link is ignored."""
        self._parents = masks.parents if masks is not None else frozenset()
        self._ignored = masks.ignored if masks is not None else bytearray()
        self._table: dict[Hashable, int] = {}
        steps.start(length)
        if masks is None:
            for index in steps.range(length - 1, -1, -1):  # Children before their parent.
                self._classify(tree, index)
            self.count = len(self._table)
            """The number of classes (they are numbered from 0)."""
        else:
            self.count = self._classify_ranges(tree, masks, steps)
        steps.start(length)
        for index in steps.range(0, length):
            parent = tree.parent[index]
            if self.empty[index] and (parent < 0 or not self.empty[parent]):
                self.top_empty[index] = tree.kind[index]
        if masks is not None:
            for unit in masks.units:  # Nothing strictly inside a unit is listed by itself.
                end = tree.end[unit]
                self.top_empty[unit + 1 : end] = bytes(end - unit - 1)
        del self._table

    def _classify_ranges(self, tree: Tree, masks: Masks, steps: Steps) -> int:
        """Classify the entries but the ignored ones, then give each of these a class of its
        own; return the number of classes."""
        for first, stop, kind in reversed(masks.ranges(len(tree))):
            if kind == IGNORED:
                steps.advance(stop - first)
                continue
            for index in steps.range(stop - 1, first - 1, -1):  # Children before their parent.
                self._classify(tree, index)
            if kind == UNIT:
                self._make_unit(tree, first)
        count = len(self._table)
        for top in masks.tops:
            stop = tree.end[top]
            classes = array("q", range(count, count + stop - top))
            self.content[top:stop] = self.layout[top:stop] = self.physical[top:stop] = classes
            count += stop - top
        return count

    # The keys are bytes (or tuples of references to the names of the tree): no Python object
    # per child. Each kind has its own first byte, so that keys of different kinds never meet.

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
            first = tree.first_link[index]
            if size == 0:
                self.empty[index] = 1
                self._set(index, self._intern(b"f"))
                return
            if (digest := tree.digest.get(first)) is not None:
                self._set(index, self._intern(b"f" + size.to_bytes(8) + digest))
            elif first in self.unresolved:
                self.unverified[index] = 1
                partial = tree.partial.get(first)
                known = b"\0" if partial is None else b"\1" + partial
                key = b"u" + size.to_bytes(8) + known + os.fsencode(tree.name[index])
                self._set(index, self._intern(key))
            else:  # Unique by its size, or by its size and partial digest.
                self._set(index, self._intern(b"i" + first.to_bytes(8)))
            self.physical[index] = -1 - first  # Negative: one per inode.
        elif kind == Kind.SYMLINK:
            self._set(index, self._intern(b"l" + tree.target[index]))
        else:
            self._set(index, self._intern(b"s" + struct.pack(">IQ", *tree.special[index])))

    def _classify_directory(self, tree: Tree, index: int) -> None:
        children = list(tree.children(index))
        if index in self._parents:  # As if its ignored entries had been deleted.
            children = [child for child in children if not self._ignored[child]]
        if any(self.incomplete[child] for child in children):
            self._set_incomplete(index)
            return
        content, layout, physical = self.content, self.layout, self.physical
        self.content[index] = self._intern(
            b"d" + array("q", sorted(content[child] for child in children)).tobytes()
        )
        children.sort(key=tree.name.__getitem__)  # The names of a directory are distinct.
        self.layout[index] = self._intern(
            (
                tuple(tree.name[child] for child in children),
                array("q", [layout[child] for child in children]).tobytes(),
            )
        )
        self.physical[index] = self._intern(
            b"p" + array("q", sorted(physical[child] for child in children)).tobytes()
        )
        self.bytes[index] = sum(self.bytes[child] for child in children)
        self.files[index] = sum(self.files[child] for child in children)
        self.empty[index] = all(self.empty[child] for child in children)
        self.unverified[index] = any(self.unverified[child] for child in children)

    def _make_unit(self, tree: Tree, index: int) -> None:
        """Key the classes of the unit ``index`` (classified as usual) apart from those of the
        other entries: a unit is one content, equal to the units of the same layout (relation
        N) only, and so are the directories holding units, at the same places."""
        if self.incomplete[index]:
            return  # A class of its own already.
        if tree.kind[index] == Kind.DIRECTORY:
            children = sorted(tree.children(index), key=tree.name.__getitem__)
            names = tuple(tree.name[child] for child in children)
            physical = array("q", [self.physical[child] for child in children]).tobytes()
            self.physical[index] = self._intern((b"U", names, physical))
        elif tree.kind[index] == Kind.FILE:  # Its inode: the same data, only as a unit.
            self.physical[index] = self._intern(
                b"V" + self.physical[index].to_bytes(8, signed=True)
            )
        unit = self._intern(b"U" + self.layout[index].to_bytes(8))
        self.content[index] = self.layout[index] = unit
        if tree.kind[index] not in (Kind.DIRECTORY, Kind.FILE):
            self.physical[index] = unit

    def _set(self, index: int, class_id: int) -> None:
        self.content[index] = self.layout[index] = self.physical[index] = class_id

    def _set_incomplete(self, index: int) -> None:
        self.incomplete[index] = 1
        self._set(index, self._unique())


def compared_files(
    tree: Tree, masks: Masks, steps: Steps = NO_STEPS
) -> tuple[list[int], dict[int, int]]:
    """The files compared (those of :func:`~pydfm.scan.files_to_hash` that are not ignored),
    and, for those whose first link is ignored while another link is not, the first link not
    ignored (by first link): their contents are compared, through that link."""
    steps.start(len(tree))
    if not masks.tops:
        return files_to_hash(tree, steps=steps), {}
    ranges = [(first, stop) for first, stop, what in masks.ranges(len(tree)) if what != IGNORED]
    files = [index for first, stop in ranges for index in files_to_hash(tree, first, stop, steps)]
    remap = _remap(tree, masks, ranges, steps)
    if remap:
        files += [link for link in remap if tree.status[link] == Status.OK and tree.size[link]]
        files.sort()
    return files, remap


def files_to_read(tree: Tree, masks: Masks, mode: str | Mapping[int, str]) -> list[int]:
    """The files (first links, in preorder) that a scan reads what their classes need of
    (:func:`~pydfm.contents.read_contents`): the files compared under the rules of ``masks``
    (:func:`compared_files`), or every one in the ``inventory`` mode (``mode``: that of every
    root, or a mode by root entry, ``analysis`` by default)."""
    if isinstance(mode, str):
        return files_to_hash(tree) if mode == "inventory" else compared_files(tree, masks)[0]
    files, _ = compared_files(tree, masks)
    if not masks.tops or "inventory" not in mode.values():
        return files
    chosen = []
    for root in roots_of(tree):
        stop = tree.end[root]
        if mode.get(root) == "inventory":
            chosen += files_to_hash(tree, root, stop)
        else:
            chosen += files[bisect.bisect_left(files, root) : bisect.bisect_left(files, stop)]
    return chosen


def _remap(
    tree: Tree, masks: Masks, ranges: Sequence[tuple[int, int]], steps: Steps
) -> dict[int, int]:
    """The first link in ``ranges`` (the entries not ignored) of the files whose first link
    is ignored, by first link."""
    kind, first_link, ignored = tree.kind, tree.first_link, masks.ignored
    steps.start(len(tree))
    if not any(
        kind[index] == Kind.FILE and first_link[index] == index
        for top in masks.tops
        for index in steps.range(top, tree.end[top])
    ):
        return {}  # No file first met in an ignored entry.
    steps.start(len(tree))
    remap: dict[int, int] = {}
    for first, stop in ranges:
        for index in [index for index in steps.range(first, stop) if first_link[index] != index]:
            if (link := first_link[index]) >= 0 and ignored[link]:  # Others: -1, not files.
                remap.setdefault(link, index)
    return remap


def _unresolved(tree: Tree, files: Sequence[int], steps: Steps = NO_STEPS) -> set[int]:
    """The files (first links) of ``files`` without a digest whose uniqueness is not
    established: another file has the same size, and their partial digests do not tell them
    apart (one of them is missing, or they are equal)."""
    steps.start(len(files))
    sizes = {tree.size[index] for index in steps.each(files) if index not in tree.digest}
    by_size: dict[int, list[int]] = defaultdict(list)
    steps.start(len(files))
    for index in steps.each(files):
        if tree.size[index] in sizes:
            by_size[tree.size[index]].append(index)
    unresolved = set()
    steps.start(len(by_size) + len(files))  # The sizes, and the files of the shared ones.
    for members in steps.each(by_size.values()):
        if len(members) < 2:
            continue
        partials: dict[bytes | None, int] = defaultdict(int)
        for index in steps.each(members):
            partials[tree.partial.get(index)] += 1
        for index in members:
            partial = tree.partial.get(index)
            if index not in tree.digest and (
                partial is None or partials[partial] > 1 or partials[None] > 0
            ):
                unresolved.add(index)
    return unresolved


class _GroupFinder:
    """The groups of duplicates and of hard links of a classified tree.

    The ignored entries are in no group (each has a class of its own); a group whose members
    are all strictly inside units is only counted (:attr:`inside_units`).
    """

    def __init__(
        self,
        tree: Tree,
        classes: Classes,
        masks: Masks | None = None,
        steps: Steps = NO_STEPS,
    ) -> None:
        self.tree = tree
        self.classes = classes
        self.masks = masks
        self.steps = steps
        self.inside_units = 0
        """The groups whose members are all strictly inside units (not listed)."""
        self.members: dict[int, list[int]] = defaultdict(list)
        """The distinct copies (one entry per physical class) of the content classes that
        have several."""
        self.same_data: dict[int, list[int]] = defaultdict(list)
        """The other entries of the same physical class, by first entry."""
        # Arrays rather than dictionaries (memory): the first entry of every physical class
        # (by inode for the files, by class for the directories), the copies of every class.
        first_of_inode = array("q", [-1]) * len(tree)
        first_of_class = array("q", [-1]) * classes.count
        copies = array("q", [0]) * classes.count
        distinct = bytearray(len(tree))
        steps.start(len(tree))
        for index in steps.range(0, len(tree)):
            if classes.incomplete[index] or classes.empty[index]:
                continue
            kind = tree.kind[index]
            if kind == Kind.FILE or (kind == Kind.DIRECTORY and classes.bytes[index] > 0):
                physical = classes.physical[index]
                firsts, key = (
                    (first_of_inode, -1 - physical) if physical < 0 else (first_of_class, physical)
                )
                if firsts[key] >= 0:
                    self.same_data[firsts[key]].append(index)
                    continue
                firsts[key] = index
            elif kind != Kind.DIRECTORY:
                continue  # Symbolic links and special files only matter in their directory.
            distinct[index] = 1
            copies[classes.content[index]] += 1
        del first_of_inode, first_of_class
        steps.start(len(tree))
        for index in steps.range(0, len(tree)):
            if distinct[index] and copies[classes.content[index]] > 1:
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
        self.steps.start(len(self.members))
        for class_id, members in self.steps.each(self.members.items()):
            if len(members) >= 2 and len(positions := self.positions(members)) >= 2:
                shown[class_id] = positions
        duplicated_dirs = {
            class_id
            for class_id, members in shown.items()
            if tree.kind[members[0]] == Kind.DIRECTORY and not classes.unverified[members[0]]
        }
        # Whether a proper ancestor of the entry is a duplicated directory, and the names
        # (files) or layouts (directories) of the entries of each class shown.
        inside = bytearray(len(tree))
        names: dict[int, set[object]] = defaultdict(set)
        self.steps.start(len(tree))
        for index in self.steps.range(0, len(tree)):
            parent = tree.parent[index]
            if parent >= 0 and (inside[parent] or classes.content[parent] in duplicated_dirs):
                inside[index] = 1
            if classes.content[index] in shown:
                if tree.kind[index] == Kind.DIRECTORY:
                    names[classes.content[index]].add(classes.layout[index])
                else:
                    names[classes.content[index]].add(tree.name[index])
        found = []
        # The groups and their members (each counted: about 4 µs of work per item).
        self.steps.start(len(shown) + sum(map(len, shown.values())))
        for class_id, positions in shown.items():
            self.steps.advance()
            if self._inside_units(positions):
                self.inside_units += 1
                continue
            group = self._group(
                positions, len(self.members[class_id]), len(names[class_id]) > 1, inside
            )
            section = (not group.verified, group.inside_duplicate, group.kind != "directory")
            found.append(((*section, -group.recoverable, positions[0]), group))
        self.steps.start()  # Before the sort, whose progress is not known.
        found.sort(key=lambda item: item[0])
        return [group for _, group in found]

    def _inside_units(self, entries: Sequence[int]) -> bool:
        """Whether all ``entries`` are strictly inside units (none is listed then)."""
        return self.masks is not None and all(self.masks.inside[entry] for entry in entries)

    def _group(
        self, positions: list[int], copies: int, names_differ: bool, inside: bytearray
    ) -> Group:
        tree, first = self.tree, positions[0]
        return Group(
            kind="directory" if tree.kind[first] == Kind.DIRECTORY else "file",
            size=self.classes.bytes[first],
            files=self.classes.files[first],
            members=tuple(map(self._member, self.steps.each(positions))),
            implied_copies=copies - len(positions),
            names_differ=names_differ,
            inside_duplicate=all(inside[member] for member in positions),
            verified=not self.classes.unverified[first],
        )

    def _member(self, member: int) -> Member:
        tree, masks = self.tree, self.masks
        others = tuple(self.same_data.get(member, ()))
        same_data = tuple(map(tree.path, others))
        if masks is None:
            return Member(tree.path(member), same_data, entry=member, same_data_entries=others)
        ignored = ignored_bytes = 0
        if masks.counted and tree.end[member] > member + 1:  # Only a directory holds some.
            ignored, ignored_bytes = masks.ignored_in(member, tree.end[member])
        return Member(
            tree.path(member),
            same_data,
            ignored=ignored,
            ignored_bytes=ignored_bytes,
            inside_unit=bool(masks.inside[member]),
            unit=member in masks.unit_set,
            entry=member,
            same_data_entries=others,
        )

    def hard_links(self) -> list[HardLinks]:
        """The hard-linked copies of directories, and the hard links of files outside them."""
        tree, steps = self.tree, self.steps
        folded = bytearray(len(tree))
        for first, others in self.same_data.items():
            if tree.kind[first] == Kind.DIRECTORY:
                for other in others:
                    folded[other] = 1
        under_folded = bytearray(len(tree))
        steps.start(len(tree))
        for index in steps.range(0, len(tree)):
            parent = tree.parent[index]
            if parent >= 0 and (under_folded[parent] or folded[parent]):
                under_folded[index] = 1
        found = []
        steps.start(len(self.same_data))
        for first, others in steps.each(self.same_data.items()):
            entries = [first, *(other for other in others if not under_folded[other])]
            if len(entries) >= 2 and not under_folded[first] and not self._inside_units(entries):
                kind = "directory" if tree.kind[first] == Kind.DIRECTORY else "file"
                links = HardLinks(
                    kind,
                    self.classes.bytes[first],
                    tuple(map(tree.path, entries)),
                    entries=tuple(entries),
                )
                found.append((-links.size, first, links))
        found.sort(key=lambda item: item[:2])
        return [item[2] for item in found]


# CONTAINMENT ##################################################################


class ClassIndex:
    """The entries of every content class that has several, in preorder (low level).

    The entries of the class ``c`` are ``order[start[c] : start[c] + count[c]]`` when
    ``count[c] > 1``; the classes of one entry are not in ``order``.
    """

    def __init__(self, content: "array[int]", count: int, steps: Steps = NO_STEPS) -> None:
        self.count = _zeros("q", count)
        counts = self.count
        steps.start(len(content))
        for class_id in steps.each(content):
            counts[class_id] += 1
        steps.start(len(content))
        entries = [
            index for index, class_id in enumerate(steps.each(content)) if counts[class_id] > 1
        ]
        entries.sort(key=content.__getitem__)  # A stable sort: each class stays in preorder.
        self.order = array("q", entries)
        self.start = _zeros("q", count)
        self.several = array("q")
        """The classes that have several entries, in the order of ``order``."""
        start, several, previous = self.start, self.several, -1
        steps.start(len(entries))
        for position, index in enumerate(steps.each(entries)):
            if (class_id := content[index]) != previous:
                start[class_id] = position
                several.append(class_id)
                previous = class_id

    def entries(self, class_id: int) -> Sequence[int]:
        """The entries of the class ``class_id``, in preorder, when it has several (none
        otherwise)."""
        count = self.count[class_id]
        if count < 2:
            return ()
        start = self.start[class_id]
        return self.order[start : start + count]

    def first_in(self, class_id: int, first: int, end: int) -> int | None:
        """The first entry of the class ``class_id`` in the range of entries ``first`` to
        ``end`` (excluded), when the class has several entries."""
        count = self.count[class_id]
        if count < 2:
            return None
        start = self.start[class_id]
        position = bisect.bisect_left(self.order, first, start, start + count)
        if position < start + count and self.order[position] < end:
            return self.order[position]
        return None

    def count_in(self, class_id: int, first: int, end: int) -> int:
        """The number of entries of the class ``class_id`` in the range ``first`` to ``end``
        (excluded), when the class has several entries (0 otherwise)."""
        count = self.count[class_id]
        if count < 2:
            return 0
        start = self.start[class_id]
        order = self.order
        return bisect.bisect_left(order, end, start, start + count) - bisect.bisect_left(
            order, first, start, start + count
        )

    def outside(self, class_id: int, first: int, end: int) -> int | None:
        """An entry of the class ``class_id`` outside the range ``first`` to ``end``
        (excluded): the first one before it, else the first one after it."""
        count = self.count[class_id]
        if count < 2:
            return None
        start, order = self.start[class_id], self.order
        if (entry := order[start]) < first:
            return entry
        if order[start + count - 1] < end:
            return None
        return order[bisect.bisect_left(order, end, start, start + count)]


def _common_ancestor(tree: Tree, first: int, last: int) -> int:
    """The lowest common ancestor of the entries ``first <= last`` (-1: different roots)."""
    parent, end = tree.parent, tree.end
    ancestor = first
    while ancestor >= 0 and end[ancestor] <= last:
        ancestor = parent[ancestor]
    return ancestor


class Containment:  # pylint: disable=too-few-public-methods
    """What deleting each entry would lose (PLAN.md 2.3.5, low level).

    The *contents* are the classes of the leaves: regular files (empty ones included),
    symbolic links, special files and directories without entries; an entry that is not OK,
    and a file never hashed (unverified), is a content of its own. For every directory,
    ``lost`` counts the contents all of whose copies are in its subtree (``lost_bytes``: their
    bytes, one copy each), and ``freed`` the bytes of the files all of whose hard links are in
    its subtree. A hard link elsewhere keeps the data (it is a copy), but frees nothing. For
    the other entries (files, symbolic links, special files), what deleting each one alone
    would lose and free: ``lost`` is 1 and ``lost_bytes`` its bytes when it is a content of
    its own (no other entry has its contents), ``freed`` the bytes of a regular file that is
    OK and has no other hard link analyzed.

    Each content is counted at the lowest common ancestor of its copies (none when they are
    under different roots), then the counts are summed up the tree.

    With ``masks`` (PLAN.md 2.3.10), the ignored entries are no contents, and no copies (each
    has a class of its own), but their bytes are freed with their directories; a unit is one
    content (its class: the identical units), and the entries strictly inside it are no
    contents, but copies of the contents outside (a content is counted at its first copy
    outside units, at the common ancestor of all its copies).
    """

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals,too-many-branches,too-many-statements
        self,
        tree: Tree,
        classes: Classes,
        index: ClassIndex,
        masks: Masks | None = None,
        steps: Steps = NO_STEPS,
    ) -> None:
        # One loop over the entries, with local names: it runs for every entry of the tree.
        length = len(tree)
        self.lost = lost = _zeros("q", length)
        self.lost_bytes = lost_bytes = _zeros("q", length)
        self.freed = freed = _zeros("q", length)
        parent, end, kind, status, size = tree.parent, tree.end, tree.kind, tree.status, tree.size
        first_link, content, unverified = tree.first_link, classes.content, classes.unverified
        bytes_ = classes.bytes
        count, start, order = index.count, index.start, index.order
        directory, file, ok = int(Kind.DIRECTORY), int(Kind.FILE), int(Status.OK)
        counted_at: dict[int, int] = {}
        """Where the bytes of each file with several hard links are counted."""
        ranges = [(0, length, PLAIN)] if masks is None else masks.ranges(length)
        in_unit = masks.inside if masks is not None and masks.units else None
        emptied = masks.emptied if masks is not None else frozenset()
        counted = bytearray(classes.count) if in_unit is not None else bytearray()
        """The classes first met inside a unit, counted at their first copy outside."""
        directories = []
        steps.start(length)
        for first_entry, stop, what in ranges:
            silent = what in (INSIDE, IGNORED)  # Their bytes only: no content.
            plain = what == PLAIN  # Not a unit, which is one content.
            for entry in steps.range(first_entry, stop):
                entry_kind = kind[entry]
                if entry_kind == directory:
                    directories.append(entry)
                    if silent or (
                        plain
                        and status[entry] == ok
                        and end[entry] > entry + 1
                        and entry not in emptied
                    ):
                        continue  # Not a leaf, or not a content.
                elif entry_kind == file:
                    # Any link keeps the data (even one that changed during the scan): the
                    # bytes are freed only where all the links are.
                    first = first_link[entry]
                    if first == entry and status[entry] == ok:
                        freed[entry] = size[entry]  # Unless another link comes.
                        if (at := parent[entry]) >= 0:
                            freed[at] += size[entry]
                    elif first != entry:
                        freed[first] = 0
                        if status[first] == ok:
                            self._free_link(tree, first, entry, counted_at)
                    if silent:
                        continue
                elif silent:
                    continue
                class_id = content[entry]
                if count[class_id] > 1 and status[entry] == ok and not unverified[entry]:
                    first = order[start[class_id]]
                    if first != entry:
                        if in_unit is None or not in_unit[first] or counted[class_id]:
                            continue  # Counted at its first copy (outside units).
                        counted[class_id] = 1
                    at = _common_ancestor(tree, first, order[start[class_id] + count[class_id] - 1])
                elif entry_kind == directory:
                    at = entry
                else:  # A content of its own: deleting the entry alone loses it.
                    lost[entry] = 1
                    lost_bytes[entry] = bytes_[entry]
                    at = parent[entry]
                if at >= 0:
                    lost[at] += 1
                    lost_bytes[at] += bytes_[entry]
        steps.start(len(directories))
        for entry in steps.each(reversed(directories)):
            if (at := parent[entry]) >= 0:
                lost[at] += lost[entry]
                lost_bytes[at] += lost_bytes[entry]
                freed[at] += freed[entry]

    def _free_link(self, tree: Tree, first: int, link: int, counted_at: dict[int, int]) -> None:
        """Count the bytes of the file ``first`` at the common ancestor of its links met so far
        (``link`` the last one), none when they are under different roots."""
        if (at := counted_at.get(first, tree.parent[first])) < 0:
            return
        if (top := _common_ancestor(tree, at, link)) != at:
            self.freed[at] -= tree.size[first]
            if top >= 0:
                self.freed[top] += tree.size[first]
            counted_at[first] = top


def _redundant(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    tree: Tree,
    classes: Classes,
    index: ClassIndex,
    containment: Containment,
    duplicated: Mapping[int, object],
    masks: Masks,
    steps: Steps = NO_STEPS,
) -> list["Redundant"]:
    """The top-most directories whose contents all exist elsewhere, or almost all, that are
    not exact copies (``duplicated``: the classes with several distinct copies) and whose
    deletion would free something; fully redundant ones first, then by decreasing bytes freed.
    Neither the ignored directories nor the units and what they hold are ever redundant.
    """
    found = []
    skip_to = 0
    steps.start(len(tree))
    for entry in steps.range(0, len(tree)):
        if entry < skip_to or tree.kind[entry] != Kind.DIRECTORY:
            continue
        if masks.ignored[entry] or entry in masks.unit_set:
            skip_to = tree.end[entry]
            continue
        if (
            tree.status[entry] != Status.OK
            or classes.incomplete[entry]
            or classes.unverified[entry]
            or classes.empty[entry]
        ):
            continue
        lost, size = containment.lost[entry], classes.bytes[entry]
        if lost and size - containment.lost_bytes[entry] < ALMOST_REDUNDANT * size:
            continue  # Not redundant enough: what is inside may be.
        skip_to = tree.end[entry]  # What is inside is redundant too, or implied by a group.
        if (
            containment.freed[entry] == 0
            or size == 0  # Nothing compared but ignored entries.
            or (not lost and classes.content[entry] in duplicated)
        ):
            continue
        item = _redundant_item(tree, classes, index, containment, entry, masks)
        found.append(((not item.fully, -item.freed, entry), item))
    found.sort(key=lambda pair: pair[0])
    return [item for _, item in found]


def _redundant_item(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    tree: Tree,
    classes: Classes,
    index: ClassIndex,
    containment: Containment,
    top: int,
    masks: Masks,
) -> "Redundant":
    """The redundant directory ``top``: where its copies are, and what is found nowhere else."""
    content, end = classes.content, tree.end
    stop = end[top]
    credit: dict[int, int] = defaultdict(int)
    unique: list[tuple[int, int]] = []
    seen: set[int] = set()
    entry = top + 1
    while entry < stop:
        if masks.ignored[entry]:
            entry = end[entry]
            continue
        copy = index.outside(content[entry], top, stop)
        if copy is not None:
            if classes.bytes[entry]:
                where = tree.parent[copy]
                if where >= 0 and (unit := masks.unit_of(where)) is not None:
                    where = unit  # Shown as the unit holding it.
                credit[copy if where < 0 else where] += classes.bytes[entry]
            entry = end[entry]
        elif (
            tree.kind[entry] == Kind.DIRECTORY
            and end[entry] > entry + 1
            and entry not in masks.unit_set
        ):
            entry += 1
        else:
            if content[entry] not in seen:  # Its other copies, if any, are inside too.
                seen.add(content[entry])
                unique.append((-classes.bytes[entry], entry))
            entry = end[entry]
    unique.sort()
    unmounted = {root.node for root in tree.roots if root.mounted is False}
    ranked = sorted(credit.items(), key=lambda item: (-item[1], item[0]))
    ignored, ignored_bytes = masks.ignored_in(top, stop)
    return Redundant(
        path=tree.path(top),
        size=classes.bytes[top],
        files=classes.files[top],
        freed=containment.freed[top],
        unique=tuple(
            Unique(
                tree.path(entry),
                KIND_NAMES[Kind(tree.kind[entry])],
                -size,
                unit=entry in masks.unit_set,
                entry=entry,
            )
            for size, entry in unique
        ),
        witnesses=tuple(
            Witness(tree.path(where), size, _root_of(tree, where) not in unmounted, entry=where)
            for where, size in ranked[:WITNESSES]
        ),
        other_witnesses=max(0, len(ranked) - WITNESSES),
        ignored=ignored,
        ignored_bytes=ignored_bytes,
        entry=top,
    )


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
    entry: int = field(compare=False, kw_only=True)
    """Its index in :attr:`Analysis.tree`."""


@dataclass(frozen=True)
class Location:  # pylint: disable=too-many-instance-attributes
    """Every copy of the contents of one entry (:func:`locate`)."""

    path: str
    kind: str
    """``directory``, ``file``, ``symlink``, ``special`` or ``unknown``."""
    state: str
    """``ok`` (contents known), ``incomplete`` (not fully known: no copy can be claimed),
    ``unverified`` (some files never hashed: the copies are candidates with the same sizes
    and names), ``empty`` (only empty files and directories: never compared),
    ``not-compared`` (symbolic links and special files only count within their directories)
    or ``ignored`` (by the rules: never compared, never a copy)."""
    size: int
    """The bytes of its regular files (but the ignored ones, unless it is ignored itself)."""
    files: int
    copies: tuple[Copy, ...]
    """The other entries with the same contents, in scan order (``ok``), or the candidates
    (``unverified``)."""
    unverified: int = 0
    """Files elsewhere never hashed although they have the size of one of its files (a
    preview, a volume not mounted when compared): the copies listed may not be all."""
    ignored: int = 0
    """The ignored entries that it holds (see :attr:`Member.ignored`)."""
    ignored_bytes: int = 0

    @property
    def found(self) -> bool:
        """Whether an independent copy exists (not only the same data under another path)."""
        return self.state == "ok" and any(not copy.same_data for copy in self.copies)


KIND_NAMES = {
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


def state_of(analysis: Analysis, index: int) -> str:
    """What is known of the contents of the entry ``index`` (see :attr:`Location.state`)."""
    classes = analysis.classes
    if analysis.masks.ignored[index]:
        return "ignored"
    if classes.incomplete[index]:
        return "incomplete"
    if analysis.tree.kind[index] not in (Kind.DIRECTORY, Kind.FILE):
        return "not-compared"
    if classes.empty[index]:
        return "empty"
    return "unverified" if classes.unverified[index] else "ok"


def holds_same_data(analysis: Analysis, index: int, other: int) -> bool:
    """Whether the entry ``other``, of the contents of the entry ``index``, holds the same data
    (a hard link of the file, or a hard-linked copy of the directory)."""
    classes = analysis.classes
    # Without bytes, the physical class of a directory says nothing (see _GroupFinder).
    shares_data = analysis.tree.kind[index] == Kind.FILE or classes.bytes[index] > 0
    return shares_data and classes.physical[other] == classes.physical[index]


def _unmounted(analysis: Analysis) -> set[int]:
    """The entries of the roots that are not at their paths now."""
    return {root.node for root in analysis.roots if root.mounted is False and root.node is not None}


def copy_of(
    analysis: Analysis, index: int, other: int, unmounted: Collection[int] | None = None
) -> Copy:
    """The entry ``other``, of the contents of the entry ``index``, as one of its copies
    (``unmounted``: the entries of the roots not at their paths now, found if not given)."""
    tree = analysis.tree
    names = tree.name if tree.kind[index] == Kind.FILE else analysis.classes.layout
    if unmounted is None:
        unmounted = _unmounted(analysis)
    return Copy(
        path=tree.path(other),
        same_data=holds_same_data(analysis, index, other),
        names_differ=names[other] != names[index],
        mounted=_root_of(tree, other) not in unmounted,
        entry=other,
    )


def locate(analysis: Analysis, index: int) -> Location:
    """Every copy of the contents of the entry ``index`` of ``analysis.tree``."""
    tree, classes, masks = analysis.tree, analysis.classes, analysis.masks
    kind = Kind(tree.kind[index])
    end = tree.end[index]
    state = state_of(analysis, index)
    if state == "ignored":
        return Location(
            path=tree.path(index),
            kind=KIND_NAMES[kind],
            state="ignored",
            size=sum(tree.size[index:end]),
            files=tree.kind[index:end].count(Kind.FILE),
            copies=(),
        )
    copies: tuple[Copy, ...] = ()
    if state in ("ok", "unverified"):
        unmounted = _unmounted(analysis)
        copies = tuple(
            copy_of(analysis, index, other, unmounted)
            for other in analysis.index.entries(classes.content[index])
            if other != index
        )
    unverified = 0
    if classes.unresolved and state in ("ok", "unverified"):
        unverified = _unverified_elsewhere(analysis, index)
    ignored, ignored_bytes = masks.ignored_in(index, end)
    return Location(
        path=tree.path(index),
        kind=KIND_NAMES[kind],
        state=state,
        size=classes.bytes[index],
        files=classes.files[index],
        copies=copies,
        unverified=unverified,
        ignored=ignored,
        ignored_bytes=ignored_bytes,
    )


def _unverified_elsewhere(analysis: Analysis, index: int) -> int:
    """The files never hashed outside the entry ``index`` that have the size of one of its
    files (its ignored files aside)."""
    tree, classes, ignored = analysis.tree, analysis.classes, analysis.masks.ignored
    end = tree.end[index]
    sizes = {
        tree.size[entry]
        for entry in range(index, end)
        if tree.kind[entry] == Kind.FILE and tree.size[entry] > 0 and not ignored[entry]
    }
    return sum(
        1
        for entry in classes.unresolved
        if tree.size[entry] in sizes and not index <= classes.remap.get(entry, entry) < end
    )
