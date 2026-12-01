# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""Similar directories, and the differences between two directories (PLAN.md, 2.3.6).

Both work on an :class:`~pydfm.core.Analysis` and compare *contents*: the multisets of the
non-empty regular files of two subtrees, by content class (names and organization ignored),
weighted by bytes. Two directories are *similar* when their byte-weighted Jaccard index
(bytes in common / bytes of either) reaches a threshold; the *containment* of one in the other
is the share of its bytes found in the other.

:func:`similar` finds the pairs without comparing every directory with every other one: an
inverted index of the entries of each directory (files by content class, subdirectories by
directory class) gives the candidate pairs, the entries held by many directories being left
out (:data:`MAX_SHARING`); each candidate whose smaller side is mostly held by the other is
measured exactly (recursively), then its pairs of ancestors, as long as they stay similar or
get closer, so that directories holding the same files organized differently are found (B4).
Pairs of directories with the same contents (groups), of a directory and one of its
descendants, and pairs whose parents are a similar pair are left out.

:func:`compare` lists what differs between two directories: entries renamed or moved (the
same contents at another path), modified (the same path, other contents), only in one of
them (contents found nowhere in the other), or whose contents are not known.
"""

__all__ = [
    "MAX_SHARING",
    "MIN_SIMILARITY",
    "Comparison",
    "DiffEntry",
    "Difference",
    "Side",
    "Similar",
    "compare",
    "similar",
]

import itertools
import os
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pydfm.core import KIND_NAMES, Analysis
from pydfm.scan import NO_HOOKS, NO_STEPS, Hooks, Kind, Status, Steps

if TYPE_CHECKING:
    from array import array

MIN_SIMILARITY = 0.5
"""The default threshold of :func:`similar`."""

MAX_SHARING = 64
"""An entry held by more directories than this gives no candidate pair (icons, licenses...):
at most ``MAX_SHARING * (MAX_SHARING - 1) / 2`` pairs per content."""

MAX_CANDIDATES = 2_000_000
"""The number of candidate pairs kept at most (memory): the contents are indexed by decreasing
size, so that the pairs sharing large files come first."""


@dataclass(frozen=True)
class Side:  # pylint: disable=too-many-instance-attributes
    """One of two directories compared."""

    path: str
    size: int
    """Bytes of its regular files (those whose contents are not known included, the ignored
    ones aside: :attr:`ignored_bytes`)."""
    files: int
    complete: bool
    """Whether all its entries are known (see the issues otherwise): what is said of it only
    holds for its known part."""
    mounted: bool = True
    """Whether its root is at its path now (see :attr:`pydfm.scan.Root.mounted`)."""
    ignored: int = 0
    """The ignored entries that it holds, never compared (see
    :attr:`pydfm.core.Member.ignored`)."""
    ignored_bytes: int = 0
    entry: int = field(compare=False, kw_only=True)
    """Its index in the tree analyzed (the sides compare by their paths)."""


def _ratio(part: int, whole: int) -> float:
    return part / whole if whole else 0.0


@dataclass(frozen=True)
class Similar:
    """Two similar directories (:func:`similar`)."""

    a: Side
    b: Side
    shared: int
    """Bytes in common: the multiset of the contents of their files, one copy matching one
    copy."""
    shared_files: int

    @property
    def similarity(self) -> float:
        """Bytes in common / bytes of either (byte-weighted Jaccard index)."""
        return _ratio(self.shared, self.a.size + self.b.size - self.shared)

    @property
    def containment(self) -> tuple[float, float]:
        """The share of the bytes of each directory found in the other one."""
        return _ratio(self.shared, self.a.size), _ratio(self.shared, self.b.size)


class _Measure:  # pylint: disable=too-few-public-methods
    """The contents shared by two subtrees of an analysis."""

    def __init__(self, analysis: Analysis, steps: Steps = NO_STEPS) -> None:
        self.analysis = analysis
        tree, classes = analysis.tree, analysis.classes
        self.size: "array[int]" = classes.bytes[:]
        self.files: "array[int]" = classes.files[:]
        # The incomplete directories have no bytes in the classes: sum their known parts.
        incomplete = []
        entry = classes.incomplete.find(1)
        while entry >= 0:
            if tree.kind[entry] == Kind.DIRECTORY:
                incomplete.append(entry)
            entry = classes.incomplete.find(1, entry + 1)
        steps.start(len(incomplete))
        for entry in steps.each(reversed(incomplete)):  # Children before their parent.
            children = list(tree.children(entry))
            self.size[entry] = sum(self.size[child] for child in children)
            self.files[entry] = sum(self.files[child] for child in children)

    def shared(  # pylint: disable=too-many-locals
        self, first: int, second: int, steps: Steps = NO_STEPS
    ) -> tuple[int, int]:
        """The bytes and files in common between the subtrees of two disjoint entries: the
        regular files whose contents are known, by content class (the entries of the smaller
        subtree counted by ``steps``)."""
        tree, classes, index = self.analysis.tree, self.analysis.classes, self.analysis.index
        end, kind, status, size = tree.end, tree.kind, tree.status, tree.size
        content, unverified = classes.content, classes.unverified
        small, large = (first, second)
        if end[first] - first > end[second] - second:
            small, large = large, small
        file, ok = int(Kind.FILE), int(Status.OK)
        counts = Counter(
            content[entry]
            for entry in steps.range(small, end[small])
            if kind[entry] == file and status[entry] == ok and size[entry] and not unverified[entry]
        )
        shared = files = 0
        for class_id, count in counts.items():
            if found := index.count_in(class_id, large, end[large]):
                matched = min(count, found)
                files += matched
                shared += matched * tree.size[index.order[index.start[class_id]]]
        return shared, files

    def side(self, entry: int) -> Side:
        """The description of a directory."""
        tree = self.analysis.tree
        ignored, ignored_bytes = self.analysis.masks.ignored_in(entry, tree.end[entry])
        return Side(
            path=tree.path(entry),
            size=self.size[entry],
            files=self.files[entry],
            complete=not self.analysis.classes.incomplete[entry],
            mounted=_mounted(self.analysis, entry),
            ignored=ignored,
            ignored_bytes=ignored_bytes,
            entry=entry,
        )


def _mounted(analysis: Analysis, entry: int) -> bool:
    tree = analysis.tree
    while (parent := tree.parent[entry]) >= 0:
        entry = parent
    return all(root.node != entry or root.mounted is not False for root in analysis.roots)


# SIMILAR DIRECTORIES ##########################################################


def similar(
    analysis: Analysis,
    *,
    min_similarity: float = MIN_SIMILARITY,
    min_size: int = 0,
    limit: int | None = None,
    hooks: Hooks = NO_HOOKS,
) -> list[Similar]:
    """The pairs of similar directories of ``analysis``, by decreasing bytes in common.

    A pair is kept when its similarity is at least ``min_similarity`` (0 to 1) and both
    directories hold at least ``min_size`` bytes; ``limit`` keeps the first ones only. The
    progress is reported to ``hooks`` (phase ``similar``, by passes over the classes and the
    pairs), whose callback may raise to cancel the search.
    """
    finder = _SimilarFinder(analysis, min_similarity, Steps(hooks, "similar"))
    found = finder.find()
    selected = []
    shown: set[tuple[int, int]] = set()
    content = analysis.classes.content
    for first, second in found:
        if min(finder.measure.size[first], finder.measure.size[second]) < min_size:
            continue
        classes = _ordered(content[first], content[second])
        if classes in shown:  # The same pair inside copies of duplicated directories.
            continue
        shown.add(classes)
        selected.append((first, second))
        if limit is not None and len(selected) >= limit:
            break
    measure = finder.measure
    return [
        Similar(measure.side(first), measure.side(second), *finder.measured[(first, second)])
        for first, second in selected
    ]


class _SimilarFinder:
    """Candidate pairs from an inverted index, measured exactly, then their ancestors."""

    def __init__(self, analysis: Analysis, min_similarity: float, steps: Steps) -> None:
        self.analysis = analysis
        self.threshold = min_similarity
        self.steps = steps
        self.measure = _Measure(analysis, steps)
        self.measured: dict[tuple[int, int], tuple[int, int]] = {}
        """The bytes and files in common of every pair measured."""

    def similarity(self, pair: tuple[int, int]) -> float:
        """The similarity of a pair measured."""
        shared = self.measured[pair][0]
        size = self.measure.size
        return _ratio(shared, size[pair[0]] + size[pair[1]] - shared)

    def find(self) -> list[tuple[int, int]]:
        """The similar pairs (not under a similar pair of parents), sorted."""
        size, steps = self.measure.size, self.steps
        queue = []
        candidates = self._candidates()
        steps.start(len(candidates))
        for pair, shared in steps.each(candidates.items()):
            # A pair whose smaller side is mostly in the other at the first level: the pair or
            # its ancestors may be similar.
            if shared >= self.threshold * min(size[pair[0]], size[pair[1]]):
                self.measured[pair] = self.measure.shared(*pair)
                queue.append(pair)
        queue.sort(reverse=True)  # Pop the first pairs first: deterministic.
        steps.start()
        while queue:
            steps.advance()
            queue.extend(self._climb(queue.pop()))
        steps.start(len(self.measured))
        alike = {
            pair: similarity
            for pair in steps.each(self.measured)
            if (similarity := self.similarity(pair)) >= self.threshold
        }
        hidden = self._hidden(alike)
        found = [
            (-self.measured[pair][0], -similarity, pair)
            for pair, similarity in alike.items()
            if pair not in hidden
        ]
        found.sort()
        return [pair for _, _, pair in found]

    def _hidden(self, alike: dict[tuple[int, int], float]) -> set[tuple[int, int]]:
        """The similar pairs shown by another one: when their parents are similar; when the
        parent of one of them is at least as similar to the other one; and when one of them
        holds all the bytes in common in a subdirectory more similar to the other one."""
        parent = self.analysis.tree.parent
        hidden = set()
        for pair, similarity in alike.items():
            first, second = pair
            if _ordered(parent[first], parent[second]) in alike:
                hidden.add(pair)
            for upper in (_ordered(parent[first], second), _ordered(first, parent[second])):
                if upper not in alike:
                    continue
                if alike[upper] >= similarity:
                    hidden.add(pair)
                elif self.measured[upper][0] == self.measured[pair][0]:
                    hidden.add(upper)  # Nothing more in common, and less alike.
        return hidden

    def _usable(self, entry: int) -> bool:
        """Whether a directory can be in a pair."""
        return self.analysis.tree.kind[entry] == Kind.DIRECTORY and self.measure.size[entry] > 0

    def _disjoint(self, pair: tuple[int, int]) -> bool:
        """Whether a pair is two distinct directories, neither inside the other, with other
        contents, neither holding a copy of the other (the groups show those)."""
        first, second = pair
        if first < 0 or first == second:
            return False
        classes, end, index = self.analysis.classes, self.analysis.tree.end, self.analysis.index
        content = classes.content
        if second < end[first]:
            return False
        if content[first] == content[second]:
            return bool(classes.incomplete[first] or classes.unverified[first])
        return (
            index.first_in(content[second], first, end[first]) is None
            and index.first_in(content[first], second, end[second]) is None
        )

    def _candidates(self) -> dict[tuple[int, int], int]:  # pylint: disable=too-many-locals
        """The pairs of directories holding the same entries, with their bytes."""
        tree, classes, index = self.analysis.tree, self.analysis.classes, self.analysis.index
        parent, order, start, count = tree.parent, index.order, index.start, index.count
        bytes_, kind = classes.bytes, tree.kind
        keys = []
        self.steps.start(len(index.several))
        for class_id in self.steps.each(index.several):
            entry = order[start[class_id]]
            if (
                bytes_[entry] == 0
                or classes.unverified[entry]
                or classes.incomplete[entry]
                or kind[entry] not in (Kind.FILE, Kind.DIRECTORY)
            ):
                continue
            keys.append((-bytes_[entry], class_id))
        keys.sort()
        pairs: dict[tuple[int, int], int] = {}
        rejected: set[tuple[int, int]] = set()
        inside = self.analysis.masks.inside  # No pair strictly inside a unit.
        self.steps.start(len(keys))
        for negative_size, class_id in self.steps.each(keys):
            first = start[class_id]
            holders = Counter(
                holder
                for entry in order[first : first + count[class_id]]
                if (holder := parent[entry]) >= 0 and not inside[holder]
            )
            if not 2 <= len(holders) <= MAX_SHARING:
                continue
            for pair in itertools.combinations(sorted(holders), 2):
                shared = -negative_size * min(holders[pair[0]], holders[pair[1]])
                if (known := pairs.get(pair)) is not None:
                    pairs[pair] = known + shared
                elif pair not in rejected and len(pairs) < MAX_CANDIDATES:
                    if self._disjoint(pair):
                        pairs[pair] = shared
                    else:
                        rejected.add(pair)
        return pairs

    def _climb(self, pair: tuple[int, int]) -> Iterator[tuple[int, int]]:
        """The pairs of ancestors of a pair to climb to next."""
        parent, size = self.analysis.tree.parent, self.measure.size
        similarity = self.similarity(pair)
        first, second = pair
        for upper in (
            _ordered(parent[first], parent[second]),
            _ordered(parent[first], second),
            _ordered(first, parent[second]),
        ):
            if upper in self.measured or not self._disjoint(upper):
                continue
            if not (self._usable(upper[0]) and self._usable(upper[1])):
                continue
            small, large = sorted((size[upper[0]], size[upper[1]]))
            bound = small / large  # The similarity can be at most that.
            if bound < self.threshold and bound <= similarity:
                continue
            self.measured[upper] = self.measure.shared(*upper)
            if (upper_similarity := self.similarity(upper)) >= self.threshold or (
                upper_similarity > similarity
            ):
                yield upper


def _ordered(first: int, second: int) -> tuple[int, int]:
    return (first, second) if first <= second else (second, first)


# DIFFERENCES ##################################################################


@dataclass(frozen=True)
class DiffEntry:
    """An entry of one of the directories compared."""

    path: str
    """Relative to its directory."""
    kind: str
    """``directory``, ``file``, ``symlink``, ``special`` or ``unknown``."""
    size: int
    files: int
    entry: int = field(compare=False, kw_only=True)
    """Its index in the tree analyzed."""


@dataclass(frozen=True)
class Difference:
    """Something that differs between two directories (:func:`compare`)."""

    change: str
    """``renamed`` (the same contents at another path: renamed or moved, or another copy),
    ``modified`` (the same path, other contents found nowhere in the other directory),
    ``only-a`` and ``only-b`` (contents found nowhere in the other directory), ``unknown``
    (contents not known: see :attr:`detail`)."""
    a: DiffEntry | None
    b: DiffEntry | None
    names_differ: bool = False
    """For a directory renamed: whether the names of its entries differ too."""
    detail: str = ""
    """For an unknown entry: why."""

    @property
    def path(self) -> str:
        """The relative path of the difference (in the first directory when it has one)."""
        entry = self.a or self.b
        assert entry is not None
        return entry.path


@dataclass(frozen=True)
class Comparison:  # pylint: disable=too-many-instance-attributes
    """What differs between two directories (:func:`compare`)."""

    a: Side
    b: Side
    shared: int
    """Bytes in common (see :attr:`Similar.shared`)."""
    shared_files: int
    identical: int
    """Bytes of the files identical at the same paths."""
    identical_files: int
    differences: tuple[Difference, ...]
    """By path (of the first directory when it has one)."""

    @property
    def similarity(self) -> float:
        """Bytes in common / bytes of either (byte-weighted Jaccard index)."""
        return _ratio(self.shared, self.a.size + self.b.size - self.shared)

    @property
    def containment(self) -> tuple[float, float]:
        """The share of the bytes of each directory found in the other one."""
        return _ratio(self.shared, self.a.size), _ratio(self.shared, self.b.size)

    @property
    def partial(self) -> bool:
        """Whether some contents are not known."""
        return any(difference.change == "unknown" for difference in self.differences)


def compare(analysis: Analysis, first: int, second: int, *, hooks: Hooks = NO_HOOKS) -> Comparison:
    """What differs between the directories ``first`` and ``second`` of ``analysis.tree``
    (neither inside the other). The progress is reported to ``hooks`` (phase ``compare``: the
    entries of both directories walked, then the incomplete directories, then the entries of
    the smaller one), whose callback may raise to cancel the comparison."""
    tree = analysis.tree
    if first == second or tree.end[first] > second >= first or tree.end[second] > first >= second:
        raise ValueError("the directories compared overlap")
    steps = Steps(hooks, "compare")
    steps.start(tree.end[first] - first + tree.end[second] - second)
    differ = _Differ(analysis, first, second, steps)
    differ.run()
    measure = _Measure(analysis, steps)
    steps.start(min(tree.end[first] - first, tree.end[second] - second))
    shared, shared_files = measure.shared(first, second, steps)
    return Comparison(
        a=measure.side(first),
        b=measure.side(second),
        shared=shared,
        shared_files=shared_files,
        identical=differ.identical,
        identical_files=differ.identical_files,
        differences=tuple(sorted(differ.differences, key=_difference_order)),
    )


def _difference_order(difference: Difference) -> tuple[bytes, bytes, str]:
    other = difference.b.path if difference.b is not None else ""
    return os.fsencode(difference.path), os.fsencode(other), difference.change


class _Differ:  # pylint: disable=too-many-instance-attributes,too-few-public-methods
    """The walk of two directories by name, then the matching of what differs by contents."""

    def __init__(self, analysis: Analysis, first: int, second: int, steps: Steps) -> None:
        self.analysis = analysis
        self.tree = analysis.tree
        self.classes = analysis.classes
        self.steps = steps
        self.roots = (first, second)
        self.identical = self.identical_files = 0
        self.differences: list[Difference] = []
        self.reported: set[tuple[int, int]] = set()
        """The pairs of entries already shown as renamed."""

    def run(self) -> None:
        """Compare the two directories."""
        first, second = self.roots
        if self._identical(first, second):
            self.identical, self.identical_files = (
                self.classes.bytes[first],
                self.classes.files[first],
            )
            return
        # The entries without the same entry at the same path: (side, entry, path), and those
        # at the same path with other contents: (entry of A, entry of B, path).
        alone: list[tuple[int, int, str]] = []
        paired: list[tuple[int, int, str]] = []
        if self._walkable(first) and self._walkable(second):
            self._walk(first, second, "", alone, paired)
        else:
            alone += [(0, first, ""), (1, second, "")]
        for side, entry, path in alone:
            self.differences += self._resolve(side, entry, path)
        for entry_a, entry_b, path in paired:
            found_a = self._resolve(0, entry_a, path)
            found_b = self._resolve(1, entry_b, path)
            only_a = [(item.change, item.path) for item in found_a] == [("only-a", path)]
            only_b = [(item.change, item.path) for item in found_b] == [("only-b", path)]
            leaves = self.tree.kind[entry_a] != Kind.DIRECTORY != self.tree.kind[entry_b]
            if only_a and only_b and leaves:
                self.differences.append(Difference("modified", found_a[0].a, found_b[0].b))
            else:
                self.differences += found_a + found_b

    def _walkable(self, entry: int) -> bool:
        return self.tree.kind[entry] == Kind.DIRECTORY and self.tree.status[entry] == Status.OK

    def _children(self, entry: int) -> list[int]:
        """The entries of a directory, as if its ignored entries had been deleted."""
        ignored = self.analysis.masks.ignored
        return [child for child in self.tree.children(entry) if not ignored[child]]

    def _identical(self, entry_a: int, entry_b: int) -> bool:
        """Whether two entries have the same contents and names (relation N)."""
        classes = self.classes
        return (
            self.tree.status[entry_a] == Status.OK == self.tree.status[entry_b]
            and not (classes.incomplete[entry_a] or classes.unverified[entry_a])
            and not (classes.incomplete[entry_b] or classes.unverified[entry_b])
            and self.tree.kind[entry_a] == self.tree.kind[entry_b]
            and classes.layout[entry_a] == classes.layout[entry_b]
        )

    def _walk(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        entry_a: int,
        entry_b: int,
        path: str,
        alone: list[tuple[int, int, str]],
        paired: list[tuple[int, int, str]],
    ) -> None:
        tree = self.tree
        names_a = {tree.name[child]: child for child in self._children(entry_a)}
        names_b = {tree.name[child]: child for child in self._children(entry_b)}
        for name in sorted(names_a.keys() | names_b.keys(), key=os.fsencode):
            child_a, child_b = names_a.get(name), names_b.get(name)
            self.steps.advance((child_a is not None) + (child_b is not None))
            child_path = os.path.join(path, name)
            if child_a is None or child_b is None:
                side, entry = (1, child_b) if child_a is None else (0, child_a)
                assert entry is not None
                alone.append((side, entry, child_path))
            elif self._identical(child_a, child_b):
                self.identical += self.classes.bytes[child_a]
                self.identical_files += self.classes.files[child_a]
            elif self._walkable(child_a) and self._walkable(child_b):
                self._walk(child_a, child_b, child_path, alone, paired)
            else:
                paired.append((child_a, child_b, child_path))

    def _entry(self, entry: int, path: str) -> DiffEntry:
        tree, classes = self.tree, self.classes
        size = classes.bytes[entry] if tree.status[entry] == Status.OK else 0
        return DiffEntry(
            path, KIND_NAMES[Kind(tree.kind[entry])], size, classes.files[entry], entry=entry
        )

    def _relative(self, side: int, entry: int) -> str:
        """The path of ``entry`` relative to the directory of ``side``."""
        names = []
        root = self.roots[side]
        while entry != root:
            names.append(self.tree.name[entry])
            entry = self.tree.parent[entry]
        return os.path.join(*reversed(names)) if names else ""

    def _resolve(  # pylint: disable=too-many-locals
        self, side: int, entry: int, path: str
    ) -> list[Difference]:
        """What an entry without the same entry at the same path on the other side is (its
        entries counted by the steps of the comparison, the entry itself being counted by its
        caller)."""
        tree, classes = self.tree, self.classes
        status = tree.status[entry]
        if status != Status.OK or (tree.kind[entry] == Kind.FILE and classes.unverified[entry]):
            detail = tree.detail.get(entry, "") if status != Status.OK else "never hashed"
            described = self._entry(entry, path)
            return [
                Difference(
                    "unknown",
                    described if side == 0 else None,
                    described if side == 1 else None,
                    detail=detail or "not known",
                )
            ]
        if not (classes.incomplete[entry] or classes.unverified[entry] or classes.empty[entry]):
            other = self.roots[1 - side]
            copy = self.analysis.index.first_in(classes.content[entry], other, tree.end[other])
            if copy is not None:
                return self._renamed(side, entry, path, copy)
        if tree.kind[entry] == Kind.DIRECTORY and tree.end[entry] > entry + 1:
            found = []
            change = "only-a" if side == 0 else "only-b"
            only = True
            children = sorted(
                self._children(entry), key=lambda child: os.fsencode(tree.name[child])
            )
            for child in children:
                self.steps.advance()
                child_path = os.path.join(path, tree.name[child])
                child_found = self._resolve(side, child, child_path)
                # Only in this side as a whole: one difference, for the child itself.
                only = only and [(item.change, item.path) for item in child_found] == [
                    (change, child_path)
                ]
                found += child_found
            if only:  # Nothing of it is in the other directory: shown as a whole.
                return [self._only(side, entry, path)]
            return found  # Possibly nothing: its entries were all shown as renamed.
        return [self._only(side, entry, path)]

    def _renamed(self, side: int, entry: int, path: str, copy: int) -> list[Difference]:
        pair = (entry, copy) if side == 0 else (copy, entry)
        if pair in self.reported:
            return []
        self.reported.add(pair)
        found = (self._entry(entry, path), self._entry(copy, self._relative(1 - side, copy)))
        names_differ = (
            self.tree.kind[entry] == Kind.DIRECTORY
            and self.classes.layout[entry] != self.classes.layout[copy]
        )
        described_a, described_b = found if side == 0 else found[::-1]
        return [Difference("renamed", described_a, described_b, names_differ=names_differ)]

    def _only(self, side: int, entry: int, path: str) -> Difference:
        described = self._entry(entry, path)
        if side == 0:
            return Difference("only-a", described, None)
        return Difference("only-b", None, described)
