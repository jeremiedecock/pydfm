"""Brute-force reference implementation (the "oracle") for small trees.

It reads a forest with ``lstat`` (roots are followed, nothing below them) and computes the
structural truth of PLAN.md, section 2.3: the content class of every entry under the relation
C (same contents, names ignored, 2.3.1), the collapsed size of each class (2.3.4), what
deleting a directory would lose (2.3.5), the contents shared by two directories (2.3.6), and
the entries that the rules of 2.3.10 ignore or make atomic units. It holds every content in
memory and compares whole trees: only for test trees of a few dozen entries.
"""

import fnmatch
import os
import stat
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

type Key = tuple[object, ...]
"""Content class: equal keys if and only if C-equal entries."""

LEAF_KINDS = frozenset({"file", "symlink", "fifo", "socket", "other"})

BUILTIN_ATOMIC = ("*.git", ".hg", ".svn", ".bzr")
"""The atomic rules always in effect (PLAN.md 2.3.10)."""

CACHE_TAG_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"
"""What a valid ``CACHEDIR.TAG`` starts with (https://bford.info/cachedir/)."""


@dataclass(frozen=True)
class Node:  # pylint: disable=too-many-instance-attributes
    """An entry of the forest."""

    path: str
    """Path relative to the base directory."""
    kind: str
    """"dir", "file", "symlink", "fifo", "socket" or "other"."""
    key: Key
    identity: tuple[int, int]
    """``(st_dev, st_ino)``."""
    parent: str | None
    """Path of the parent, ``None`` for a root."""
    children: tuple[str, ...]
    incomplete: bool
    """Unreadable, or a directory with an incomplete entry in its subtree: equal to nothing."""
    size: int
    """Bytes of regular file content in the subtree."""
    layout: Key = ()
    """Layout class (relation N of 2.3.1: :attr:`key` with the names of the entries, recursively;
    not the entry's own name)."""

    @property
    def name(self) -> str:
        """The name of the entry."""
        return os.path.basename(self.path)

    @property
    def unreadable(self) -> bool:
        """Whether the entry itself could not be read (a directory: not listed)."""
        return self.incomplete and not self.children


class Forest:
    """The entries found under ``roots`` (paths relative to ``base``)."""

    def __init__(self, base: Path, roots: Sequence[str]) -> None:
        self.base = base
        self.nodes: dict[str, Node] = {}
        """Every entry by path, in preorder; an entry met twice (overlapping roots) once."""
        self.roots: list[str] = []
        for root in roots:
            path = os.path.normpath(root)
            if path not in self.nodes:
                self.roots.append(path)
                self._scan(path, os.stat(base / path), None)

    def _scan(  # pylint: disable=too-many-locals
        self, path: str, status: os.stat_result, parent: str | None
    ) -> Node:
        full_path = self.base / path
        identity = (status.st_dev, status.st_ino)
        children: tuple[str, ...] = ()
        incomplete = False
        size = 0
        layout: Key | None = None
        if stat.S_ISDIR(status.st_mode):
            kind = "dir"
            self.nodes[path] = Node(path, kind, (), identity, parent, (), False, 0)  # Preorder.
            try:
                names = sorted(os.listdir(full_path))
            except OSError:
                incomplete = True
                key: Key = ()
            else:
                children = tuple(os.path.join(path, name) for name in names)
                nodes = [self._scan(child, os.lstat(self.base / child), path) for child in children]
                incomplete = any(node.incomplete for node in nodes)
                size = sum(node.size for node in nodes)
                key = ("dir", tuple(sorted((node.key for node in nodes), key=repr)))
                layout = ("dir", tuple((node.name, node.layout) for node in nodes))
        elif stat.S_ISREG(status.st_mode):
            kind = "file"
            try:
                content = full_path.read_bytes()
            except OSError:
                incomplete = True
                key = ()
            else:
                size = len(content)
                key = ("file", content)
        elif stat.S_ISLNK(status.st_mode):
            kind = "symlink"
            key = ("symlink", os.readlink(os.fsencode(full_path)))
        elif stat.S_ISFIFO(status.st_mode):
            kind = "fifo"
            key = ("fifo",)
        elif stat.S_ISSOCK(status.st_mode):
            kind = "socket"
            key = ("socket",)
        else:
            kind = "other"
            key = ("other", stat.S_IFMT(status.st_mode), status.st_rdev)
        if incomplete:
            key = layout = ("incomplete", path)  # Unique: equal to nothing.
        node = Node(path, kind, key, identity, parent, children, incomplete, size, layout or key)
        self.nodes[path] = node
        return node

    def tagged(self) -> set[str]:
        """The directories holding a valid ``CACHEDIR.TAG``: a regular file of that name
        starting with :data:`CACHE_TAG_SIGNATURE`."""
        return {
            node.parent
            for node in self.nodes.values()
            if node.parent is not None
            and node.kind == "file"
            and node.name == "CACHEDIR.TAG"
            and isinstance(content := node.key[-1], bytes)
            and content.startswith(CACHE_TAG_SIGNATURE)
        }

    def rules(
        self, ignore: Sequence[str] = (), atomic: Sequence[str] = (), cache_tags: bool = False
    ) -> tuple[set[str], set[str]]:
        """The ignored entries and the atomic units under the rules ``ignore``, ``atomic`` (added
        to :data:`BUILTIN_ATOMIC`) and ``cache_tags``, by path (PLAN.md 2.3.10).

        An entry is ignored when it matches an ignore rule (a pattern, or, with ``cache_tags``,
        a directory of :meth:`tagged`) or is below an entry that does (never inside a unit,
        where the rules do not apply), or when it is a directory holding entries, all of them
        ignored (as listed: an unreadable directory is not). A unit is an entry matching an
        atomic rule, neither ignored nor inside another unit. A root is never ignored (its own
        name, path and tag do not count), but is a unit when its name matches.
        """
        ignored: set[str] = set()
        units: set[str] = set()
        in_units: set[str] = set()
        atomic = (*BUILTIN_ATOMIC, *atomic)
        tagged = self.tagged() if cache_tags else set()
        for node in self.nodes.values():  # Preorder: parents first.
            path, parent = node.path, node.parent
            full_path = os.path.join(self.base, path)
            is_dir = node.kind == "dir"
            if parent in units or parent in in_units:
                in_units.add(path)
            elif parent in ignored or (
                parent is not None
                and (
                    path in tagged
                    or any(rule_matches(rule, full_path, node.name, is_dir) for rule in ignore)
                )
            ):
                ignored.add(path)
            elif any(rule_matches(rule, full_path, node.name, is_dir) for rule in atomic):
                units.add(path)
        for node in reversed(self.nodes.values()):  # Children first.
            if node.parent is None or node.path in units or node.path in in_units:
                continue
            if node.children and all(child in ignored for child in node.children):
                ignored.add(node.path)  # A directory holding only ignored entries.
        return ignored, units

    def unique_nodes(self) -> list[Node]:
        """The nodes, one per identity (aliases removed, the first path in preorder kept)."""
        seen: set[tuple[int, int]] = set()
        nodes = []
        for node in self.nodes.values():
            if node.identity not in seen:
                seen.add(node.identity)
                nodes.append(node)
        return nodes

    def classes(self, kind: str) -> dict[Key, list[Node]]:
        """The content classes of the entries of ``kind`` ("dir" or "file"), without aliases."""
        classes: dict[Key, list[Node]] = defaultdict(list)
        for node in self.unique_nodes():
            if node.kind == kind:
                classes[node.key].append(node)
        return dict(classes)

    def collapsed(self, members: Sequence[Node]) -> int:
        """Number of distinct positions of the members of one class (PLAN.md 2.3.4).

        A root member has a position of its own; the other members count once per parent
        class: the class-c children of one directory of that class.
        """
        roots = sum(1 for member in members if member.parent is None)
        by_parent_class: dict[Key, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for member in members:
            if member.parent is not None:
                parent = self.nodes[member.parent]
                by_parent_class[parent.key][parent.path] += 1
        return roots + sum(max(counts.values()) for counts in by_parent_class.values())

    def lost_contents(self) -> dict[str, int]:
        """For every directory, the number of leaf classes all of whose copies it holds.

        Leaf classes: regular files (empty ones included), symlinks, special files, and
        directories without children: empty, or unreadable (PLAN.md 2.3.5).
        """
        leaves: dict[Key, list[str]] = defaultdict(list)
        for node in self.unique_nodes():
            if node.kind in LEAF_KINDS or not node.children:
                leaves[node.key].append(node.path)
        lost = {}
        for node in self.unique_nodes():
            if node.kind == "dir":
                prefix = node.path + os.sep
                lost[node.path] = sum(
                    1
                    for paths in leaves.values()
                    if all(path == node.path or path.startswith(prefix) for path in paths)
                )
        return lost

    def entry_containment(self) -> dict[str, tuple[int, int, int]]:
        """For every entry (by path), what deleting it alone would lose and free (PLAN.md
        2.3.5): the number of leaf classes all of whose copies are at or below it (see
        :meth:`lost_contents`), their bytes (one copy each), and the bytes of the regular files
        all of whose paths (hard links) are at or below it.

        Every path counts, so that a hard link is a copy (the same data, kept by the other
        link): for forests without aliases (each directory met once).
        """
        leaves: dict[Key, list[Node]] = defaultdict(list)
        inodes: dict[tuple[int, int], list[Node]] = defaultdict(list)
        for node in self.nodes.values():
            if node.kind in LEAF_KINDS or not node.children:
                leaves[node.key].append(node)
            if node.kind == "file":
                inodes[node.identity].append(node)
        found = {}
        for path in self.nodes:
            lost = [
                copies[0].size
                for copies in leaves.values()
                if all(inside(copy.path, path) for copy in copies)
            ]
            freed = sum(
                links[0].size
                for links in inodes.values()
                if all(inside(link.path, path) for link in links)
            )
            found[path] = (len(lost), sum(lost), freed)
        return found

    def leaves(self, path: str) -> list[Node]:
        """The leaf entries at or below ``path`` (see :meth:`lost_contents`)."""
        return [
            node
            for node in self.unique_nodes()
            if inside(node.path, path) and (node.kind in LEAF_KINDS or not node.children)
        ]

    def has_copy_outside(self, node: Node, path: str) -> bool:
        """Whether an entry with the contents of ``node`` exists outside ``path``."""
        return any(
            other.key == node.key and not inside(other.path, path) for other in self.unique_nodes()
        )

    def file_contents(self, path: str) -> Counter[bytes]:
        """The multiset of the contents of the non-empty regular files below ``path``."""
        contents: Counter[bytes] = Counter()
        for node in self.unique_nodes():
            if (
                node.kind == "file"
                and not node.incomplete
                and node.size
                and inside(node.path, path)
            ):
                content = node.key[1]
                assert isinstance(content, bytes)
                contents[content] += 1
        return contents

    def shared(self, path1: str, path2: str) -> int:
        """The bytes in common between two directories (multisets of file contents)."""
        contents1, contents2 = self.file_contents(path1), self.file_contents(path2)
        return sum(
            min(count, contents2[content]) * len(content) for content, count in contents1.items()
        )


def inside(path: str, directory: str) -> bool:
    """Whether ``path`` is ``directory`` or below it."""
    return path == directory or path.startswith(directory + os.sep)


def rule_matches(rule: str, path: str, name: str, is_dir: bool) -> bool:
    """Whether the entry ``name`` at the absolute ``path`` matches the pattern ``rule`` (PLAN.md
    2.3.10): shell wildcards (``*`` matches ``/`` too) against the name when ``rule`` has no
    ``/`` but a trailing one, against the absolute path otherwise (``~`` expanded); a trailing
    ``/`` restricts the rule to directories."""
    if rule.endswith("/"):
        if not is_dir:
            return False
        rule = rule.rstrip("/")
    if "/" in rule:
        return fnmatch.fnmatchcase(path, os.path.abspath(os.path.expanduser(rule)))
    return fnmatch.fnmatchcase(name, rule)
