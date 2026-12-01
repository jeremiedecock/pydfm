# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""Ignored entries and atomic units (PLAN.md 2.3.10): the rules, and the entries they mark.

The rules are shell patterns (:class:`~pydfm.scan.Patterns`, the syntax of the excludes):

- the *ignore* rules: an entry matching one (generated files, caches...) is analyzed as if it
  had been deleted beforehand, and so is everything below it, and every directory holding
  entries, all of them ignored (a package directory left with its ``__pycache__/`` alone).
  Besides the patterns, the rule :attr:`Rules.ignore_cache_tags` ignores the directories
  holding a valid ``CACHEDIR.TAG`` (:attr:`~pydfm.scan.Tree.tagged`, read by the scan).
  Nothing is ignored unless asked, and a root never is (its own name and tag do not count);
- the *atomic* rules, added to :data:`BUILTIN_ATOMIC` (version-control directories): an entry
  matching one, neither ignored nor inside another one, is an *atomic unit*: one content as a
  whole, compared by its layout (relation N). The ignore rules do not apply inside a unit. A
  root is a unit when its name matches.

:class:`Masks` marks them in a :class:`~pydfm.scan.Tree`. A subtree being a range of entries
(preorder), the ignored entries and the units are a few ranges, which the analysis walks
around. The names of the tree are matched together, whatever their number (the fragments of
:func:`~pydfm.scan.name_fragment`), and the paths only when some rules match paths.
"""

__all__ = [
    "BUILTIN_ATOMIC",
    "CACHE_TAGS_TEXT",
    "IGNORED",
    "INSIDE",
    "NO_RULES",
    "PLAIN",
    "UNIT",
    "IgnoredDirectory",
    "IgnoredTotal",
    "Masks",
    "Rules",
    "roots_of",
]

import bisect
import heapq
import itertools
import os
from array import array
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from pydfm.scan import NO_STEPS, Kind, Patterns, Steps, Tree

BUILTIN_ATOMIC = ("*.git", ".hg", ".svn", ".bzr")
"""The atomic rules always in effect: the directories of Git (``.git``, and the bare
repositories ``NAME.git``; also the ``.git`` file of a submodule or of a worktree), of
Mercurial, Subversion and Bazaar."""


CACHE_TAGS_TEXT = "cache directories (CACHEDIR.TAG)"
"""What the rule :attr:`Rules.ignore_cache_tags` ignores, as text."""


@dataclass(frozen=True)
class Rules:
    """The rules of an analysis (PLAN.md 2.3.10), each list without duplicates."""

    ignore: tuple[str, ...] = ()
    """The patterns of the ignored entries, in order (an entry matching several of them counts
    for the first one)."""
    atomic: tuple[str, ...] = ()
    """The patterns of the atomic units, added to :data:`BUILTIN_ATOMIC`."""
    ignore_cache_tags: bool = False
    """Whether the directories holding a valid ``CACHEDIR.TAG`` are ignored too (a rule after
    the patterns: an entry matching a pattern counts for it)."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "ignore", tuple(dict.fromkeys(self.ignore)))
        object.__setattr__(self, "atomic", tuple(dict.fromkeys(self.atomic)))

    @property
    def atomic_patterns(self) -> tuple[str, ...]:
        """The atomic rules in effect: the built-in ones, then :attr:`atomic`."""
        return tuple(dict.fromkeys((*BUILTIN_ATOMIC, *self.atomic)))

    @property
    def ignore_rules(self) -> tuple[str | None, ...]:
        """The ignore rules in effect, in order: the patterns, then ``None`` for the cache
        directories (with :attr:`ignore_cache_tags`)."""
        return (*self.ignore, *((None,) if self.ignore_cache_tags else ()))

    def ignoring(self) -> str:
        """What the ignore rules ignore, as text: the patterns (as Python strings), then the
        cache directories; ``nothing`` if none."""
        rules = (CACHE_TAGS_TEXT if rule is None else repr(rule) for rule in self.ignore_rules)
        return ", ".join(rules) or "nothing"

    def equivalent(self, other: "Rules") -> bool:
        """Whether ``other`` ignores the same entries and makes the same units: the same
        patterns, in any order (only the counts by rule depend on their order), and the same
        rule for the cache directories."""
        return (
            set(self.ignore) == set(other.ignore)
            and self.ignore_cache_tags == other.ignore_cache_tags
            and set(self.atomic_patterns) == set(other.atomic_patterns)
        )


NO_RULES = Rules()


@dataclass(frozen=True)
class IgnoredTotal:
    """What an ignore rule ignores."""

    pattern: str | None
    """The pattern of the rule, ``None`` for the cache directories
    (:attr:`Rules.ignore_cache_tags`)."""
    entries: int
    """The top-most entries matching it (none below another one counted, by any rule)."""
    bytes: int
    """The bytes of the regular files at or below them."""


@dataclass(frozen=True)
class IgnoredDirectory:
    """A directory holding ignored entries."""

    path: str
    entries: int
    """The entries that it holds (its children) among those counted by the rules (see
    :attr:`IgnoredTotal.entries`)."""
    bytes: int
    """The bytes of the regular files at or below them."""
    entry: int = field(compare=False, kw_only=True)
    """Its index in the tree analyzed."""


PLAIN, UNIT, INSIDE, IGNORED = range(4)
"""The kinds of the ranges of :meth:`Masks.ranges`."""

_CHUNK = 1 << 16
"""The number of names joined at a time to look for the fragments of the name patterns."""


def roots_of(tree: Tree) -> Iterator[int]:
    """The roots of ``tree`` (the entries without parent), in preorder."""
    entry, end = 0, tree.end
    while entry < len(end):
        yield entry
        entry = end[entry]


class Masks:  # pylint: disable=too-many-instance-attributes
    """The entries of ``tree`` that ``rules`` ignore or make atomic units (low level)."""

    def __init__(self, tree: Tree, rules: Rules = NO_RULES, steps: Steps = NO_STEPS) -> None:
        self.rules = rules
        self.end = end = tree.end
        length, parent = len(tree), tree.parent
        counted, numbers, units = _select(tree, rules, steps)
        self.ignored = bytearray(length)
        """1 for the ignored entries."""
        for entry in counted:
            self.ignored[entry : end[entry]] = b"\1" * (end[entry] - entry)
        tops = _top_most(sorted(counted + self._holding(tree, counted)), end)
        self.tops = array("q", tops)
        """The top-most ignored entries, in preorder: the ranges ``top`` to ``end[top]``."""
        self.counted = array("q", counted)
        """The top-most entries matching an ignore rule, in preorder (the directories holding
        only ignored entries are not, the entries they hold are)."""
        self.numbers = array("q", numbers)
        """The rule of each entry of :attr:`counted` (its position in ``rules.ignore_rules``)."""
        sizes = tree.size
        self._bytes_before = array(
            "q",
            itertools.accumulate((sum(sizes[entry : end[entry]]) for entry in counted), initial=0),
        )
        self.units = array("q", units)
        """The units, in preorder."""
        self.unit_set = frozenset(units)
        self.inside = bytearray(length)
        """1 for the entries strictly inside a unit."""
        for unit in units:
            self.inside[unit + 1 : end[unit]] = b"\1" * (end[unit] - unit - 1)
        self.parents = frozenset(parent[top] for top in tops if parent[top] >= 0)
        """The directories (not ignored) holding ignored entries."""
        self.emptied = frozenset(
            directory
            for directory in self.parents
            if all(self.ignored[child] for child in tree.children(directory))
        )
        """The roots holding only ignored entries: never ignored, they are compared as empty
        directories (no other directory holding only ignored entries is not ignored)."""

    def _holding(self, tree: Tree, counted: Sequence[int]) -> list[int]:
        """Mark the directories holding entries, all of them ignored (the roots aside), from
        the bottom up, and return them."""
        ignored, parent = self.ignored, tree.parent
        holding = []
        candidates = {parent[entry] for entry in counted} - {-1}
        heap = [-candidate for candidate in candidates]
        heapq.heapify(heap)
        while heap:  # The last one in preorder first: a directory after its subdirectories.
            directory = -heapq.heappop(heap)
            if parent[directory] < 0:
                continue  # A root is never ignored.
            if all(ignored[child] for child in tree.children(directory)):
                ignored[directory] = 1  # Its entries are.
                holding.append(directory)
                if (up := parent[directory]) not in candidates:
                    candidates.add(up)
                    heapq.heappush(heap, -up)
        return holding

    def ranges(self, length: int) -> list[tuple[int, int, int]]:
        """The entries ``0`` to ``length`` (excluded) as ranges ``(first, stop, kind)``, in
        preorder: plain entries (:data:`PLAIN`), a unit (:data:`UNIT`: one entry), the entries
        strictly inside it (:data:`INSIDE`), ignored entries (:data:`IGNORED`)."""
        end = self.end
        breaks = sorted(
            [(top, end[top], IGNORED) for top in self.tops]
            + [(unit, end[unit], UNIT) for unit in self.units]
        )
        ranges = []
        position = 0
        for first, stop, kind in breaks:
            if position < first:
                ranges.append((position, first, PLAIN))
            if kind == UNIT:
                ranges.append((first, first + 1, UNIT))
                if stop > first + 1:
                    ranges.append((first + 1, stop, INSIDE))
            else:
                ranges.append((first, stop, IGNORED))
            position = stop
        if position < length:
            ranges.append((position, length, PLAIN))
        return ranges

    def ignored_in(self, first: int, stop: int) -> tuple[int, int]:
        """The ignored entries in the range ``first`` to ``stop`` (a subtree): the number of
        the top-most ones matching an ignore rule, and the bytes of their regular files."""
        if not self.counted:
            return 0, 0
        low = bisect.bisect_left(self.counted, first)
        high = bisect.bisect_left(self.counted, stop)
        return high - low, self._bytes_before[high] - self._bytes_before[low]

    def totals(self) -> tuple[IgnoredTotal, ...]:
        """What each ignore rule ignores (every rule, even one ignoring nothing)."""
        patterns = self.rules.ignore_rules
        counts = [0] * len(patterns)
        sizes = [0] * len(patterns)
        before = self._bytes_before
        for position, number in enumerate(self.numbers):
            counts[number] += 1
            sizes[number] += before[position + 1] - before[position]
        return tuple(
            IgnoredTotal(pattern, count, size)
            for pattern, count, size in zip(patterns, counts, sizes)
        )

    def holders(self, tree: Tree) -> list[tuple[int, int, int]]:
        """The directories holding entries of :attr:`counted` (as children), with the number of
        these entries and their bytes, by decreasing bytes, then in preorder."""
        totals: dict[int, list[int]] = {}
        before = self._bytes_before
        for position, entry in enumerate(self.counted):
            total = totals.setdefault(tree.parent[entry], [0, 0])
            total[0] += 1
            total[1] += before[position + 1] - before[position]
        return sorted(
            ((directory, count, size) for directory, (count, size) in totals.items()),
            key=lambda item: (-item[2], item[0]),
        )

    def unit_of(self, entry: int) -> int | None:
        """The unit holding ``entry`` strictly, if any."""
        position = bisect.bisect_right(self.units, entry) - 1
        if position >= 0 and (unit := self.units[position]) < entry < self.end[unit]:
            return unit
        return None


def _select(tree: Tree, rules: Rules, steps: Steps) -> tuple[list[int], list[int], list[int]]:
    """The top-most entries matching an ignore rule (the rules do not apply inside a unit)
    with the number of their first rule, and the units (nothing below an ignored entry is a
    unit), in preorder (the work counted by ``steps``)."""
    ignore_hits, atomic_hits = _match(
        tree, [(Patterns(rules.ignore), False), (Patterns(rules.atomic_patterns), True)], steps
    )
    if rules.ignore_cache_tags:  # The last rule; a root is never ignored.
        for directory in tree.tagged:
            if tree.parent[directory] >= 0:
                ignore_hits.setdefault(directory, len(rules.ignore))
    counted: list[int] = []
    numbers: list[int] = []
    units: list[int] = []
    for entry in _top_most(sorted(ignore_hits.keys() | atomic_hits.keys()), tree.end):
        if (number := ignore_hits.get(entry)) is not None:
            counted.append(entry)
            numbers.append(number)
        else:
            units.append(entry)
    return counted, numbers, units


def _top_most(entries: Sequence[int], end: Sequence[int]) -> list[int]:
    """The entries of ``entries`` (sorted) that are below none of the others."""
    top_most = []
    stop = 0
    for entry in entries:
        if entry >= stop:
            top_most.append(entry)
            stop = end[entry]
    return top_most


def _match(tree: Tree, sets: Sequence[tuple[Patterns, bool]], steps: Steps) -> list[dict[int, int]]:
    """For each ``(patterns, roots)`` of ``sets``, the entries of ``tree`` that ``patterns``
    match, with the number of the first pattern matching each one; the roots only if
    ``roots`` (by their base name and real path). Each search is a pass of ``steps``."""
    found: list[dict[int, int]] = [{} for _ in sets]
    name, kind, parent = tree.name, tree.kind, tree.parent
    directory = int(Kind.DIRECTORY)
    candidates = _name_candidates(tree, [patterns for patterns, _ in sets], steps)
    for (patterns, roots), matches in zip(sets, found):
        if not patterns:
            continue
        if patterns.has_paths:
            steps.start(len(tree))
            for root in roots_of(tree):
                _match_paths(tree, root, patterns, matches, steps)
        steps.start(len(candidates))
        for entry in steps.each(candidates):
            if parent[entry] >= 0:
                number = patterns.match_name(name[entry], kind[entry] == directory)
                if number is not None:
                    matches.setdefault(entry, number)
        if roots:
            for entry in roots_of(tree):
                number = patterns.match(
                    name[entry], os.path.basename(name[entry]), kind[entry] == directory
                )
                if number is not None:
                    matches[entry] = number
    return found


def _name_candidates(tree: Tree, sets: Sequence[Patterns], steps: Steps) -> Sequence[int]:
    """The entries whose name the name patterns of ``sets`` may match: those holding the
    fragment of one of them (every entry when a pattern has no literal character)."""
    fragments: set[str] = set()
    for patterns in sets:
        for pattern in patterns.compiled:
            if pattern.fragment is not None:
                fragments.add(pattern.fragment)
            elif not pattern.path:
                return range(len(tree))
    return _candidates(tree.name, sorted(fragments), steps) if fragments else []


def _candidates(
    names: Sequence[str], fragments: Sequence[str], steps: Steps = NO_STEPS
) -> list[int]:
    """The indexes of the names ``NAME`` such that ``"\\0" + NAME + "\\0"`` holds one of
    ``fragments``, in order: the names are joined, by chunks, and searched in C (a pass of
    ``steps``)."""
    found: list[int] = []
    steps.start(len(names))
    for base in range(0, len(names), _CHUNK):
        steps.advance(min(_CHUNK, len(names) - base))
        joined = "\0" + "\0".join(names[base : base + _CHUNK]) + "\0"
        positions = []
        for fragment in fragments:
            position = joined.find(fragment)
            while position >= 0:
                positions.append(position)
                position = joined.find(fragment, position + 1)
        positions.sort()
        separators, last, previous = 0, 0, -1
        for position in positions:  # A name follows as many separators as its index plus one.
            separators += joined.count("\0", last, position + 1)
            last = position + 1
            if (number := base + separators - 1) != previous:
                found.append(number)
                previous = number
    return found


def _match_paths(
    tree: Tree, root: int, patterns: Patterns, matches: dict[int, int], steps: Steps
) -> None:
    """Match the entries below ``root`` that the path patterns of ``patterns`` may match:
    those of the directories whose path is compatible with the literal prefix of one of them
    (the paths built on the way, each entry counted by ``steps``)."""
    prefixes = [pattern.prefix for pattern in patterns.compiled if pattern.path]
    if not _compatible(tree.name[root], prefixes):
        return
    name, kind, parent, end = tree.name, tree.kind, tree.parent, tree.end
    paths = {root: name[root]}
    entry = root + 1
    while entry < end[root]:
        steps.advance()
        path = os.path.join(paths[parent[entry]], name[entry])
        is_dir = kind[entry] == Kind.DIRECTORY
        if (number := patterns.match(path, name[entry], is_dir)) is not None:
            matches[entry] = number
        if is_dir and end[entry] > entry + 1 and _compatible(path, prefixes):
            paths[entry] = path
            entry += 1
        else:
            entry = end[entry]


def _compatible(path: str, prefixes: Sequence[str]) -> bool:
    """Whether the entries below the directory ``path`` may have a path starting with one of
    ``prefixes``."""
    inner = path.rstrip("/") + "/"
    return any(inner.startswith(prefix) or prefix.startswith(inner) for prefix in prefixes)
