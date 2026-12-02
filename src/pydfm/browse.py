# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""Browsing an analysis: the queries of the interactive front-ends (PLAN.md 2.7, phase 5a).

A :class:`Browser` answers, over one :class:`~pydfm.core.Analysis`, what the views of the TUI
(and of the web UI) show: the figures of any entry (:class:`Item`: its size, what deleting it
would lose and free, whether a copy of it exists, its group...), the children of a directory
sorted by any figure, the groups of each section of the report filtered by size, names and
directory, the redundant directories, every copy of an entry, the issues, the similar
directories and the differences between two directories. It imports no UI: its answers are
plain data (frozen dataclasses of numbers and strings), whose *entries* are the indices of the
entries in ``analysis.tree``, so that a view jumps from any row to the tree.

Every list is paged (:class:`Page`, :data:`PAGE` rows by default), so that no answer holds a
whole list of a large analysis: a page costs what it shows once its list is known, the orders
and filters of the last queries being kept. A browser is built once per analysis (after
:meth:`~pydfm.core.Analysis.with_min_size`), in a time linear in its entries, its progress
reported as the phase ``browse``; it changes nothing, and writes nothing. Its queries may be
called from several threads (a long computation in a worker, the tree browsed meanwhile).

The figures of an :class:`Item` (an entry and what it holds, for a directory):

- ``size`` and ``files``: its regular files as scanned, of every status, the ignored ones
  included (hard links counted once per path): those of a directory are the sums of those of
  its children;
- ``ignored`` and ``ignored_bytes``: the top-most entries matching an ignore rule at or below
  it, and the bytes of the ignored files (all of them for an ignored entry), part of ``size``;
- ``unknown``: the bytes of its regular files that are not OK (unreadable, changed during the
  scan...), the ignored ones aside: their contents are not known;
- ``unique`` and ``lost``: the bytes and the number of the contents found nowhere else in the
  analysis, which deleting it would lose (:class:`~pydfm.core.Containment`): none for an
  ignored entry, nor for an entry strictly inside an atomic unit (the unit is the content);
- ``freed``: the bytes that deleting it would free (the ignored ones included: less than its
  size when some of its files have hard links elsewhere);
- ``dup`` (computed): the share of its bytes compared (the ignored ones aside) whose contents
  have another copy, inside it or elsewhere.
"""

__all__ = [
    "CHANGES",
    "NAMES",
    "ORDERS",
    "PAGE",
    "SECTIONS",
    "Browser",
    "Item",
    "Listing",
    "Page",
    "Section",
    "Total",
    "Where",
]

import bisect
import heapq
import itertools
import operator
import os
import threading
from array import array
from collections import Counter, OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from pydfm.compare import Comparison, Difference, Similar, compare, similar
from pydfm.core import (
    KIND_NAMES,
    Analysis,
    Copy,
    Group,
    Member,
    copy_of,
    holds_same_data,
    state_of,
)
from pydfm.rules import roots_of
from pydfm.scan import ISSUE_KINDS, NO_HOOKS, PROGRESS_STEP, Hooks, Issue, Kind, Status, Steps

PAGE = 200
"""The rows of a page, by default."""

ORDERS = ("size", "unique", "freed", "dup", "name")
"""The orders of :meth:`Browser.children`: by decreasing figure (see :class:`Item`), or by name
(the order of the tree: the names as bytes)."""

SECTIONS = ("directories", "files", "inside", "unverified", "hard-links")
"""The sections of the groups, as in the report: the duplicated directories, the duplicated
files, the duplicates inside duplicated directories, the candidates not verified (each a part
of :attr:`~pydfm.core.Analysis.groups`), and the hard links
(:attr:`~pydfm.core.Analysis.hard_links`)."""

NAMES = ("any", "identical", "differ")
"""The filters of the groups by the names of their members (:attr:`~pydfm.core.Group.names_differ`)."""

CHANGES = ("renamed", "modified", "only-a", "only-b", "unknown")
"""The kinds of :class:`~pydfm.compare.Difference` (:meth:`Browser.differences`)."""

KEPT_LISTINGS = 8
"""The directories whose children and orders are kept."""

KEPT_RESULTS = 4
"""The results of :meth:`Browser.similar` and :meth:`Browser.compare` kept."""

WINDOW = 2_000
"""The first and the last rows of an order of children selected without sorting them all (with
a heap: the children of a directory are sorted for the pages between them only)."""

_FILE = bytes([Kind.FILE])


@dataclass(frozen=True)
class Page[T]:
    """A page of a list."""

    rows: tuple[T, ...]
    offset: int
    """The position of its first row in the list."""
    total: int
    """The rows of the whole list."""


@dataclass(frozen=True)
class Item:  # pylint: disable=too-many-instance-attributes
    """An entry and its figures (a row of the tree browser: see the module for the figures)."""

    entry: int
    """Its index in the tree analyzed."""
    name: str
    """Its name (a root: its real path)."""
    kind: str
    """``directory``, ``file``, ``symlink``, ``special`` or ``unknown``."""
    status: str
    """``ok``, or what happened to it (``unreadable``, ``vanished``, ``changed``, ``alias``,
    ``mount-point``, ``excluded``: see :attr:`detail`)."""
    detail: str
    """Why its status is not ``ok`` (empty otherwise)."""
    state: str
    """What is known of its contents (as :attr:`pydfm.core.Location.state`): ``ok``,
    ``incomplete``, ``unverified``, ``empty``, ``not-compared`` or ``ignored``."""
    size: int
    files: int
    unknown: int
    unique: int
    lost: int
    freed: int
    ignored: int
    ignored_bytes: int
    copied: bool
    """Whether an independent copy of the whole entry exists (:attr:`pydfm.core.Location.found`:
    not only the same data under another path)."""
    group: int | None
    """The group of its contents in :attr:`~pydfm.core.Analysis.groups`, when listed."""
    redundant: int | None
    """Its position in :attr:`~pydfm.core.Analysis.redundant`, when listed."""
    unit: bool
    """Whether it is an atomic unit."""
    inside_unit: bool
    """Whether it is strictly inside an atomic unit (no content of its own)."""
    mounted: bool
    """Whether its root is at its path now (see :attr:`pydfm.scan.Root.mounted`)."""
    target: str | None
    """The target of a symbolic link (decoded as :func:`os.fsdecode` does)."""

    @property
    def dup(self) -> float:
        """The share of its bytes compared whose contents have another copy (0 to 1)."""
        return _dup(self.size, self.ignored_bytes, self.unknown, self.unique)


@dataclass(frozen=True)
class Total:
    """The children of a directory out of a page (the "other" of a treemap): their number and
    the sums of their figures (see :class:`Item`)."""

    count: int
    size: int
    files: int
    unknown: int
    unique: int
    """The sum of their ``unique``: the directory can lose more (a content held by two of its
    children only is found nowhere else for it, not for each one)."""
    freed: int
    """The sum of their ``freed`` (the directory can free more: the hard links between its
    children)."""
    ignored_bytes: int

    @property
    def dup(self) -> float:
        """The share of their bytes compared whose contents have another copy (0 to 1)."""
        return _dup(self.size, self.ignored_bytes, self.unknown, self.unique)


def _dup(size: int, ignored_bytes: int, unknown: int, unique: int) -> float:
    compared = size - ignored_bytes
    return (compared - unknown - unique) / compared if compared > 0 else 0.0


@dataclass(frozen=True)
class Listing:
    """A page of the children of a directory (:meth:`Browser.children`)."""

    directory: Item
    page: Page[Item]
    rest: Total
    """The children out of the page."""


@dataclass(frozen=True)
class Section:
    """A section of the groups (:data:`SECTIONS`), as the headers of the report."""

    name: str
    count: int
    bytes: int
    """The bytes recoverable by keeping one copy of each group (up to: each group is judged
    alone); for the hard links, the sum of their sizes (nothing to recover)."""


@dataclass(frozen=True)
class Where:
    """Every copy of the contents of an entry (:func:`pydfm.core.locate`, its copies paged)."""

    item: Item
    """The entry (its state is :attr:`pydfm.core.Location.state`)."""
    unverified: int
    """Files elsewhere never hashed although they have the size of one of its files (see
    :attr:`pydfm.core.Location.unverified`)."""
    copies: Page[Copy]
    """The other entries with the same contents, in scan order."""


class _Kept[K, V]:
    """The results of the last queries, by key, the least recently used dropped beyond
    ``size`` (safe for several threads)."""

    def __init__(self, size: int) -> None:
        self._size = size
        self._items: OrderedDict[K, V] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: K) -> V | None:
        """The result kept for ``key``, if any."""
        with self._lock:
            value = self._items.get(key)
            if value is not None:
                self._items.move_to_end(key)
            return value

    def put(self, key: K, value: V) -> V:
        """Keep ``value`` for ``key`` and return it."""
        with self._lock:
            self._items[key] = value
            self._items.move_to_end(key)
            while len(self._items) > self._size:
                self._items.popitem(last=False)
        return value


class _Children:  # pylint: disable=too-few-public-methods
    """The children of a directory, with the figures and the orders of the pages asked so far
    (see :meth:`Browser.children`)."""

    def __init__(self, tree_end: Sequence[int], directory: int) -> None:
        kids = array("q")
        child, stop = directory + 1, tree_end[directory]
        while child < stop:
            kids.append(child)
            child = tree_end[child]
        self.directory = directory
        self.kids = kids
        self.figures: dict[str, "array[int]"] = {}
        """The ``size``, ``unique`` and ``freed`` of each child, when computed."""
        self.dup: "array[float] | None" = None
        self.orders: dict[str, "array[int]"] = {}
        """The positions of the children sorted in each order, when sorted."""


def _section_of(group: Group) -> int:
    """The position of the section of ``group`` in :data:`SECTIONS` (as in the report)."""
    if not group.verified:
        return 3
    if group.inside_duplicate:
        return 2
    return 0 if group.kind == "directory" else 1


def _by_entry(keys: list[list[int]], steps: Steps) -> tuple[list["array[int]"], list["array[int]"]]:
    """The members of each section sorted by entry, and their groups, from ``keys`` (each
    member as ``entry << 32 | group``: sorted as is)."""
    steps.start(sum(map(len, keys)))
    by_entry: tuple[list["array[int]"], list["array[int]"]] = ([], [])
    for section_keys in keys:
        section_keys.sort()
        entries, groups = array("q"), array("i")
        for first in range(0, len(section_keys), PROGRESS_STEP):
            chunk = section_keys[first : first + PROGRESS_STEP]
            entries.extend(key >> 32 for key in chunk)
            groups.extend(key & 0xFFFF_FFFF for key in chunk)
            steps.advance(len(chunk))
        by_entry[0].append(entries)
        by_entry[1].append(groups)
    return by_entry


def _check_page(offset: int, limit: int) -> None:
    if offset < 0 or limit < 0:
        raise ValueError(f"a page needs an offset and a limit of 0 or more: {offset}, {limit}")


def _check_order(order: str) -> None:
    if order not in ORDERS:
        raise ValueError(f"unknown order: {order!r} (one of {', '.join(ORDERS)})")


_ITEM_KEYS: dict[str, Callable[[Item], float]] = {
    "size": lambda item: item.size,
    "unique": lambda item: item.unique,
    "freed": lambda item: item.freed,
    "dup": lambda item: item.dup,
}
"""The figures of the orders by decreasing figure (:data:`ORDERS`), from an :class:`Item`."""


class Browser:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """The queries of the views over ``analysis`` (see the module), built with the progress
    reported to ``hooks`` (phase ``browse``: its callback may raise to cancel)."""

    def __init__(self, analysis: Analysis, *, hooks: Hooks = NO_HOOKS) -> None:
        self.analysis = analysis
        tree, masks = analysis.tree, analysis.masks
        steps = Steps(hooks, "browse")
        # The sizes of the subtrees: the subtree of e is e to end[e], whose size is
        # prefix[end[e]] - prefix[e] (8 bytes per entry, exact whatever the entries are).
        steps.start(len(tree))
        self.prefix = array("q", [0])
        """The sums of the sizes of the entries before each entry (and of all of them)."""
        for first in range(0, len(tree), PROGRESS_STEP):
            sizes = tree.size[first : first + PROGRESS_STEP]
            self.prefix.extend(
                itertools.islice(itertools.accumulate(sizes, initial=self.prefix[-1]), 1, None)
            )
            steps.advance(len(sizes))
        self._kinds = tree.kind.tobytes()
        self._roots = array("q", roots_of(tree))
        self._unmounted = frozenset(
            root.node for root in analysis.roots if root.mounted is False and root.node is not None
        )
        # The regular files whose contents are not known (not OK), the ignored ones aside.
        unknown = sorted(
            entry
            for entry in tree.detail
            if tree.kind[entry] == Kind.FILE and not masks.ignored[entry]
        )
        self._unknown = array("q", unknown)
        self._unknown_before = array(
            "q", itertools.accumulate((tree.size[entry] for entry in unknown), initial=0)
        )
        self._index_groups(steps)
        self._redundant_of = {item.entry: number for number, item in enumerate(analysis.redundant)}
        self._redundant_entries = array("q", sorted(self._redundant_of))
        self._listings: _Kept[int, _Children] = _Kept(KEPT_LISTINGS)
        self._last_groups: tuple[tuple[object, ...], Sequence[int]] | None = None
        self._last_redundant: tuple[int, Sequence[int]] | None = None
        self._last_differences: tuple[Comparison, str, tuple[Difference, ...]] | None = None
        self._similar: _Kept[tuple[float, int], tuple[Similar, ...]] = _Kept(KEPT_RESULTS)
        self._comparisons: _Kept[tuple[int, int], Comparison] = _Kept(KEPT_RESULTS)
        self._unresolved: tuple[Counter[int], Sequence[int]] | None = None
        self._issues: tuple[Issue, ...] | None = None

    def _index_groups(self, steps: Steps) -> None:
        """The group of every content class, the groups and hard links of each section, their
        sizes and names, and the members of each section sorted by entry, with their groups."""
        analysis = self.analysis
        content = analysis.classes.content
        self._class_group = array("i", [-1]) * analysis.classes.count
        self._group_sizes = array("q")
        self._names_differ = bytearray()
        self._section_groups = [array("i") for _ in SECTIONS]
        recoverable = [0] * len(SECTIONS)
        keys: list[list[int]] = [[] for _ in SECTIONS]
        steps.start(len(analysis.groups))
        for number, group in enumerate(steps.each(analysis.groups)):
            section = _section_of(group)
            self._class_group[content[group.members[0].entry]] = number
            self._group_sizes.append(group.size)
            self._names_differ.append(group.names_differ)
            self._section_groups[section].append(number)
            recoverable[section] += group.recoverable
            keys[section].extend(member.entry << 32 | number for member in group.members)
        self._link_sizes = array("q")
        links_section = SECTIONS.index("hard-links")
        steps.start(len(analysis.hard_links))
        for number, links in enumerate(steps.each(analysis.hard_links)):
            self._link_sizes.append(links.size)
            self._section_groups[links_section].append(number)
            recoverable[links_section] += links.size
            keys[links_section].extend(entry << 32 | number for entry in links.entries)
        self._names_same = bytes(not differ for differ in self._names_differ)
        self._sections = tuple(
            Section(name, len(groups), size)
            for name, groups, size in zip(SECTIONS, self._section_groups, recoverable)
        )
        self._member_entries, self._member_groups = _by_entry(keys, steps)

    # ENTRIES ##################################################################

    def _check(self, entry: int) -> None:
        if not 0 <= entry < len(self.analysis.tree):
            raise ValueError(f"no entry {entry} in the analysis")

    def roots(self, *, order: str = "name") -> tuple[Item, ...]:
        """The roots scanned (all of them: the list above the roots), by decreasing ``order``
        (:data:`ORDERS`), ties in the order of the tree (``name``: in that order)."""
        _check_order(order)
        items = tuple(map(self.item, self._roots))
        if order == "name":
            return items
        return tuple(sorted(items, key=_ITEM_KEYS[order], reverse=True))  # Stable.

    def item(self, entry: int) -> Item:
        """The entry ``entry`` and its figures."""
        self._check(entry)
        analysis = self.analysis
        tree, classes, masks = analysis.tree, analysis.classes, analysis.masks
        end = tree.end[entry]
        size = self.prefix[end] - self.prefix[entry]
        ignored, ignored_bytes = masks.ignored_in(entry, end)
        if masks.ignored[entry]:
            ignored_bytes = size
        if classes.incomplete[entry] or masks.ignored[entry] or ignored:
            files = self._kinds.count(_FILE, entry, end)
        else:  # Every file of its subtree classified.
            files = classes.files[entry]
        status = Status(tree.status[entry])
        state = state_of(analysis, entry)
        group = self._class_group[classes.content[entry]]
        target = tree.target.get(entry)
        return Item(
            entry=entry,
            name=tree.name[entry],
            kind=KIND_NAMES[Kind(tree.kind[entry])],
            status="ok" if status == Status.OK else ISSUE_KINDS[status],
            detail=tree.detail.get(entry, ""),
            state=state,
            size=size,
            files=files,
            unknown=self._unknown_in(entry, end),
            unique=analysis.containment.lost_bytes[entry],
            lost=analysis.containment.lost[entry],
            freed=analysis.containment.freed[entry],
            ignored=ignored,
            ignored_bytes=ignored_bytes,
            copied=state == "ok" and self._copied(entry),
            group=group if group >= 0 else None,
            redundant=self._redundant_of.get(entry),
            unit=entry in masks.unit_set,
            inside_unit=bool(masks.inside[entry]),
            mounted=self.mounted(entry),
            target=None if target is None else os.fsdecode(target),
        )

    def _unknown_in(self, first: int, stop: int) -> int:
        """The bytes of the files not OK (and not ignored) of the entries ``first`` to
        ``stop``."""
        if not self._unknown:
            return 0
        low = bisect.bisect_left(self._unknown, first)
        high = bisect.bisect_left(self._unknown, stop)
        return self._unknown_before[high] - self._unknown_before[low]

    def _copied(self, entry: int) -> bool:
        """Whether an independent copy of the contents of ``entry`` exists (its state ok)."""
        index = self.analysis.index
        class_id = self.analysis.classes.content[entry]
        start, count = index.start[class_id], index.count[class_id]
        if count < 2:
            return False
        order = index.order
        return any(
            not holds_same_data(self.analysis, entry, order[position])
            for position in range(start, start + count)
            if order[position] != entry
        )

    def mounted(self, entry: int) -> bool:
        """Whether the root of the entry ``entry`` is at its path now (see
        :attr:`pydfm.scan.Root.mounted`)."""
        self._check(entry)
        root = self._roots[bisect.bisect_right(self._roots, entry) - 1]
        return root not in self._unmounted

    def _figures(self, children: _Children, figure: str) -> "array[int]":
        """The ``size``, ``unique`` or ``freed`` of each child of ``children``."""
        if (known := children.figures.get(figure)) is not None:
            return known
        analysis, kids = self.analysis, children.kids
        if figure == "size":
            starts = [self.prefix[kid] for kid in kids]
            # The subtrees of the children follow each other, up to the end of the directory.
            starts.append(self.prefix[analysis.tree.end[children.directory]])
            values = array("q", map(int.__sub__, starts[1:], starts[:-1]))
        elif figure == "unique":
            values = array("q", map(analysis.containment.lost_bytes.__getitem__, kids))
        else:
            values = array("q", map(analysis.containment.freed.__getitem__, kids))
        children.figures[figure] = values
        return values

    def _keys(self, children: _Children, order: str) -> "Sequence[int] | Sequence[float]":
        """The keys of the order ``order`` (not ``name``) of each child of ``children``."""
        if order != "dup":
            return self._figures(children, order)
        if children.dup is None:
            kids, sizes = children.kids, self._figures(children, "size")
            masks, end = self.analysis.masks, self.analysis.tree.end
            ignored: Sequence[int] = [0] * len(kids)
            if masks.counted:
                ignored = [
                    size if masks.ignored[kid] else masks.ignored_in(kid, end[kid])[1]
                    for kid, size in zip(kids, sizes)
                ]
            unknown: Sequence[int] = [0] * len(kids)
            if self._unknown:
                unknown = [self._unknown_in(kid, end[kid]) for kid in kids]
            unique = self._figures(children, "unique")
            children.dup = array("d", map(_dup, sizes, ignored, unknown, unique))
        return children.dup

    def _page(self, children: _Children, order: str, offset: int, limit: int) -> Sequence[int]:
        """The positions in ``children`` of a page of children in the order ``order``
        (decreasing figures, ties in the order of the tree): the first and the last
        :data:`WINDOW` rows selected (a heap of the rows up to the page), the others from all
        the children sorted."""
        count = len(children.kids)
        stop = min(offset + limit, count)
        if order == "name" or offset >= stop:
            return range(min(offset, count), stop)
        if (positions := children.orders.get(order)) is not None:
            return positions[offset:stop]
        keys = self._keys(children, order)
        if stop <= WINDOW:  # As sorted(..., reverse=True)[:stop]: stable.
            return heapq.nlargest(stop, range(count), key=keys.__getitem__)[offset:]
        if count - offset <= WINDOW:
            # The smallest figures, the last ones in the order of the tree of equal ones (a
            # stable selection from the end), in the reverse order.
            tail = heapq.nsmallest(count - offset, reversed(range(count)), key=keys.__getitem__)
            tail.reverse()
            return tail[: stop - offset]
        positions = array("q", sorted(range(count), key=keys.__getitem__, reverse=True))
        children.orders[order] = positions
        return positions[offset:stop]

    def path(self, entry: int) -> str:
        """The path of the entry ``entry``."""
        self._check(entry)
        return self.analysis.tree.path(entry)

    def parents(self, entry: int) -> tuple[int, ...]:
        """The directories holding the entry ``entry``, its root first."""
        self._check(entry)
        parent, found = self.analysis.tree.parent, []
        while (entry := parent[entry]) >= 0:
            found.append(entry)
        return tuple(reversed(found))

    def entry_of(self, path: str) -> int | None:
        """The entry at ``path`` (a path of the tree, as :meth:`path` gives), if any."""
        tree = self.analysis.tree
        for root in self._roots:
            name = tree.name[root]
            if path == name:
                return root
            prefix = name if name.endswith("/") else name + "/"
            if path.startswith(prefix):  # The roots are disjoint.
                return tree.find(root, path[len(prefix) :].split("/"))
        return None

    def children(
        self, entry: int, *, order: str = "size", offset: int = 0, limit: int = PAGE
    ) -> Listing:
        """A page of the children of the entry ``entry`` (none for a file), by decreasing
        ``order`` (:data:`ORDERS`), ties in the order of the tree, and the totals of the others.

        A page costs the children of the directory once per order: the first and the last
        pages select their rows (:data:`WINDOW`), the others sort the children once, then cost
        what they show; the children and their orders are kept for the last
        :data:`KEPT_LISTINGS` directories."""
        _check_order(order)
        self._check(entry)
        _check_page(offset, limit)
        children = self._children(entry)
        rows = tuple(
            self.item(children.kids[position])
            for position in self._page(children, order, offset, limit)
        )
        directory = self.item(entry)
        if not children.kids:
            rest = Total(0, 0, 0, 0, 0, 0, 0)
        else:
            unique = sum(self._figures(children, "unique"))
            freed = sum(self._figures(children, "freed"))
            rest = Total(
                count=len(children.kids) - len(rows),
                size=directory.size - sum(row.size for row in rows),
                files=directory.files - sum(row.files for row in rows),
                unknown=directory.unknown - sum(row.unknown for row in rows),
                unique=unique - sum(row.unique for row in rows),
                freed=freed - sum(row.freed for row in rows),
                ignored_bytes=directory.ignored_bytes - sum(row.ignored_bytes for row in rows),
            )
        return Listing(directory, Page(rows, offset, len(children.kids)), rest)

    def _children(self, entry: int) -> _Children:
        """The children of the entry ``entry``, kept for the last :data:`KEPT_LISTINGS`
        directories."""
        return self._listings.get(entry) or self._listings.put(
            entry, _Children(self.analysis.tree.end, entry)
        )

    def position(self, entry: int, *, order: str = "size") -> int:
        """The position of the entry ``entry`` in the list holding it, in the order ``order``:
        among the children of its directory (the offset of its row in the pages of
        :meth:`children`), or among the roots (:meth:`roots`) for a root.

        It costs the children of its directory and their figures in that order (once, as the
        first page of :meth:`children` does), then one pass over these figures in C (a view
        lands on the entry: a jump, a change of order, going up)."""
        _check_order(order)
        self._check(entry)
        parent = self.analysis.tree.parent[entry]
        if parent < 0:
            roots = self.roots(order=order)
            return next(number for number, item in enumerate(roots) if item.entry == entry)
        children = self._children(parent)
        at = bisect.bisect_left(children.kids, entry)  # Its position in the order of the tree.
        if order == "name":
            return at
        if (positions := children.orders.get(order)) is not None:
            return positions.index(at)
        keys = self._keys(children, order)
        key = keys[at]
        # The larger figures come first, then the equal ones in the order of the tree.
        larger: int = sum(map(operator.lt, itertools.repeat(key), keys))
        return larger + keys[:at].count(key)

    # GROUPS ###################################################################

    def sections(self) -> tuple[Section, ...]:
        """The sections of the groups (:data:`SECTIONS`), in that order."""
        return self._sections

    def groups(  # pylint: disable=too-many-arguments
        self,
        section: str,
        *,
        min_size: int = 0,
        names: str = "any",
        under: int | None = None,
        offset: int = 0,
        limit: int = PAGE,
    ) -> Page[int]:
        """A page of the groups of ``section`` (:data:`SECTIONS`), in the order of the report:
        their positions in :attr:`~pydfm.core.Analysis.groups` (in
        :attr:`~pydfm.core.Analysis.hard_links` for ``hard-links``), those of at least
        ``min_size`` bytes per copy, whose names are ``names`` (:data:`NAMES`; every set of
        hard links is listed whatever its names), and with a member at or below the directory
        ``under``. The last list filtered is kept."""
        if section not in SECTIONS:
            raise ValueError(f"unknown section: {section!r} (one of {', '.join(SECTIONS)})")
        if names not in NAMES:
            raise ValueError(f"unknown names: {names!r} (one of {', '.join(NAMES)})")
        if under is not None:
            self._check(under)
        _check_page(offset, limit)
        listed = self._groups_listed(SECTIONS.index(section), min_size, names, under)
        return Page(tuple(listed[offset : offset + limit]), offset, len(listed))

    def _groups_listed(
        self, section: int, min_size: int, names: str, under: int | None
    ) -> Sequence[int]:
        """The groups of a section filtered (one pass over the groups of the section, or of
        those with a member at or below ``under``)."""
        links = SECTIONS[section] == "hard-links"
        if links:
            names = "any"
        listed: Sequence[int] = self._section_groups[section]
        if min_size <= 0 and names == "any" and under is None:
            return listed
        key = (section, min_size, names, under)
        if (last := self._last_groups) is not None and last[0] == key:
            return last[1]
        if under is not None:
            listed = self._groups_under(section, under)
        sizes = self._link_sizes if links else self._group_sizes
        if names == "any":
            if min_size > 0:
                listed = array("i", [number for number in listed if sizes[number] >= min_size])
        else:
            flags = self._names_differ if names == "differ" else self._names_same
            listed = array(
                "i", [number for number in listed if sizes[number] >= min_size and flags[number]]
            )
        self._last_groups = (key, listed)
        return listed

    def _groups_under(self, section: int, under: int) -> Sequence[int]:
        """The groups of the section ``section`` with a member at or below ``under``, sorted."""
        entries, every = self._member_entries[section], self._section_groups[section]
        low = bisect.bisect_left(entries, under)
        high = bisect.bisect_left(entries, self.analysis.tree.end[under])
        if low == 0 and high == len(entries):
            return every  # Each one has members.
        found = set(self._member_groups[section][low:high])
        if len(found) * 16 < len(every):
            return sorted(found)
        return array("i", itertools.compress(every, map(found.__contains__, every)))

    def members(self, group: int, *, offset: int = 0, limit: int = PAGE) -> Page[Member]:
        """A page of the members of the group ``group`` of :attr:`~pydfm.core.Analysis.groups`
        (a set of hard links lists its own paths)."""
        _check_page(offset, limit)
        members = self.analysis.groups[group].members
        return Page(members[offset : offset + limit], offset, len(members))

    def group_of(self, entry: int) -> tuple[int, int] | None:
        """The group listed for the contents of the entry ``entry``, else for those of its
        nearest ancestor that has one (the entry is then an implied copy, inside a duplicated
        directory), with the entry whose group it is; none for an ignored entry (never a
        copy)."""
        self._check(entry)
        analysis = self.analysis
        if analysis.masks.ignored[entry]:
            return None
        content, parent = analysis.classes.content, analysis.tree.parent
        while entry >= 0:
            if (group := self._class_group[content[entry]]) >= 0:
                return group, entry
            entry = parent[entry]
        return None

    def redundant(
        self, *, under: int | None = None, offset: int = 0, limit: int = PAGE
    ) -> Page[int]:
        """A page of the redundant directories (their positions in
        :attr:`~pydfm.core.Analysis.redundant`, in its order), at or below the directory
        ``under`` if given (the last list filtered is kept)."""
        _check_page(offset, limit)
        listed: Sequence[int] = range(len(self.analysis.redundant))
        if under is not None:
            self._check(under)
            if (last := self._last_redundant) is not None and last[0] == under:
                listed = last[1]
            else:
                entries, stop = self._redundant_entries, self.analysis.tree.end[under]
                low = bisect.bisect_left(entries, under)
                high = bisect.bisect_left(entries, stop)
                listed = sorted(self._redundant_of[entry] for entry in entries[low:high])
                self._last_redundant = (under, listed)
        return Page(tuple(listed[offset : offset + limit]), offset, len(listed))

    # COPIES AND ISSUES ########################################################

    def where(
        self, entry: int, *, offset: int = 0, limit: int = PAGE, hooks: Hooks = NO_HOOKS
    ) -> Where:
        """Every copy of the contents of the entry ``entry`` (:func:`pydfm.core.locate`), its
        copies paged: a page costs what it shows, plus the subtree of the entry when some
        files of the analysis were never hashed (to count those of its sizes: its progress
        reported to ``hooks``, phase ``where``, whose callback may raise to cancel). The next
        pages of copies are those of :meth:`copies`."""
        _check_page(offset, limit)
        item = self.item(entry)
        if item.state not in ("ok", "unverified"):
            return Where(item, 0, Page((), offset, 0))
        unverified = 0
        if self.analysis.classes.unresolved:
            unverified = self._unverified(entry, Steps(hooks, "where"))
        return Where(item, unverified, self._copies(entry, offset, limit))

    def copies(self, entry: int, *, offset: int = 0, limit: int = PAGE) -> Page[Copy]:
        """A page of the copies of the contents of the entry ``entry`` (those of
        :meth:`where`, without counting the files never hashed): it costs what it shows."""
        _check_page(offset, limit)
        self._check(entry)
        if state_of(self.analysis, entry) not in ("ok", "unverified"):
            return Page((), offset, 0)
        return self._copies(entry, offset, limit)

    def _copies(self, entry: int, offset: int, limit: int) -> Page[Copy]:
        """A page of the other entries of the class of ``entry``, in preorder."""
        analysis = self.analysis
        index = analysis.index
        class_id = analysis.classes.content[entry]
        start, count = index.start[class_id], index.count[class_id]
        if count < 2:
            return Page((), offset, 0)
        itself = bisect.bisect_left(index.order, entry, start, start + count)
        rows = []
        for number in range(offset, min(offset + limit, count - 1)):
            position = start + number
            other = index.order[position if position < itself else position + 1]
            rows.append(copy_of(analysis, entry, other, self._unmounted))
        return Page(tuple(rows), offset, count - 1)

    def _unverified(self, entry: int, steps: Steps) -> int:
        """The files never hashed outside the entry ``entry`` that have the size of one of
        its files (its ignored files aside), as :func:`pydfm.core.locate` counts them (one
        pass over its subtree, reported to ``steps``)."""
        tree, ignored = self.analysis.tree, self.analysis.masks.ignored
        if self._unresolved is None:
            unresolved, remap = self.analysis.classes.unresolved, self.analysis.classes.remap
            self._unresolved = (
                Counter(tree.size[file] for file in unresolved),
                array("q", sorted(remap.get(file, file) for file in unresolved)),
            )
        sizes, links = self._unresolved
        stop = tree.end[entry]
        kind, size = tree.kind, tree.size
        file = int(Kind.FILE)
        steps.start(stop - entry)
        held = {
            size[other]
            for other in steps.range(entry, stop)
            if kind[other] == file and size[other] > 0 and not ignored[other]
        }
        # The files never hashed compared through a link inside the entry have one of its
        # sizes: they are not elsewhere.
        inside = bisect.bisect_left(links, stop) - bisect.bisect_left(links, entry)
        return sum(sizes[held_size] for held_size in held) - inside

    def issues(self, *, offset: int = 0, limit: int = PAGE) -> Page[Issue]:
        """A page of the issues of the analysis, in the order of the report: the errors, the
        mount points not entered, then the entries excluded, each by path."""
        _check_page(offset, limit)
        if (issues := self._issues) is None:
            order = {"mount-point": 1, "excluded": 2}
            issues = self._issues = tuple(
                sorted(
                    self.analysis.issues,
                    key=lambda issue: (order.get(issue.kind, 0), issue.path),
                )
            )
        return Page(issues[offset : offset + limit], offset, len(issues))

    def issue_kinds(self) -> tuple[tuple[str, int], ...]:
        """The kinds of the issues and their numbers: the errors first, by kind, then the mount
        points not entered and the entries excluded."""
        counts = Counter(issue.kind for issue in self.analysis.issues)
        order = {"mount-point": 1, "excluded": 2}
        return tuple(sorted(counts.items(), key=lambda item: (order.get(item[0], 0), item[0])))

    # SIMILAR DIRECTORIES AND DIFFERENCES ######################################

    def similar(
        self, *, min_similarity: float, min_size: int, hooks: Hooks = NO_HOOKS
    ) -> tuple[Similar, ...]:
        """The pairs of similar directories (:func:`pydfm.compare.similar`, all of them: a
        view shows the first ones), kept for the last :data:`KEPT_RESULTS` thresholds and
        minimum sizes; the progress of a search is reported to ``hooks``."""
        key = (min_similarity, min_size)
        if (found := self._similar.get(key)) is not None:
            return found
        pairs = similar(
            self.analysis, min_similarity=min_similarity, min_size=min_size, hooks=hooks
        )
        return self._similar.put(key, tuple(pairs))

    def compare(self, first: int, second: int, *, hooks: Hooks = NO_HOOKS) -> Comparison:
        """What differs between the directories ``first`` and ``second``, neither inside the
        other (:func:`pydfm.compare.compare`), kept for the last :data:`KEPT_RESULTS` pairs; the
        progress of a comparison is reported to ``hooks``."""
        self._check(first)
        self._check(second)
        if (found := self._comparisons.get((first, second))) is not None:
            return found
        return self._comparisons.put(
            (first, second), compare(self.analysis, first, second, hooks=hooks)
        )

    def differences(
        self,
        comparison: Comparison,
        *,
        change: str | None = None,
        offset: int = 0,
        limit: int = PAGE,
    ) -> Page[Difference]:
        """A page of the differences of ``comparison``, of the kind ``change``
        (:data:`CHANGES`) or of every kind (the last list filtered is kept)."""
        _check_page(offset, limit)
        listed = comparison.differences
        if change is not None:
            if change not in CHANGES:
                raise ValueError(f"unknown change: {change!r} (one of {', '.join(CHANGES)})")
            last = self._last_differences
            if last is not None and last[0] is comparison and last[1] == change:
                listed = last[2]
            else:
                listed = tuple(item for item in comparison.differences if item.change == change)
                self._last_differences = (comparison, change, listed)
        return Page(listed[offset : offset + limit], offset, len(listed))
