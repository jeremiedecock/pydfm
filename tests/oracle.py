"""Brute-force reference implementation (the "oracle") for small trees.

It reads a forest with ``lstat`` (roots are followed, nothing below them) and computes the
structural truth of PLAN.md, section 2.3: the content class of every entry under the relation
C (same contents, names ignored, 2.3.1), the collapsed size of each class (2.3.4), what
deleting a directory would lose (2.3.5) and the contents shared by two directories (2.3.6).
It holds every content in memory and compares whole trees: only for test trees of a few dozen
entries.
"""

import os
import stat
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

type Key = tuple[object, ...]
"""Content class: equal keys if and only if C-equal entries."""

LEAF_KINDS = frozenset({"file", "symlink", "fifo", "socket", "other"})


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

    def _scan(self, path: str, status: os.stat_result, parent: str | None) -> Node:
        full_path = self.base / path
        identity = (status.st_dev, status.st_ino)
        children: tuple[str, ...] = ()
        incomplete = False
        size = 0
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
            key = ("incomplete", path)  # Unique: equal to nothing.
        node = Node(path, kind, key, identity, parent, children, incomplete, size)
        self.nodes[path] = node
        return node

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
