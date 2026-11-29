# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""Format an :class:`~pydfm.core.Analysis` as a text report or as JSON.

In the text report, every path takes one line and reads unambiguously: backslashes, control
characters (newlines...), invisible characters and the bytes that are not valid in the
file-system encoding are escaped (:func:`quote`). In JSON, paths are the file-system paths
decoded as Python does (:func:`os.fsdecode`): undecodable bytes are lone surrogates
``\\udc80``-``\\udcff``, escaped by the ASCII-only output.
"""

__all__ = [
    "format_locations",
    "format_scan",
    "format_size",
    "format_text",
    "locations_to_json",
    "quote",
    "to_json",
]

import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from pydfm import __version__
from pydfm.core import Analysis, Group, Location
from pydfm.scan import Issue, Kind, Root, Tree, files_to_hash

if TYPE_CHECKING:
    from pydfm.catalog import ScanResult

_ESCAPES = {"\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t"}

_SECTIONS: list[tuple[str, str, Callable[[Group], bool]]] = [
    (
        "DUPLICATED DIRECTORIES",
        "OF DUPLICATED DIRECTORIES, UP TO {} RECOVERABLE",
        lambda group: group.verified and group.kind == "directory" and not group.inside_duplicate,
    ),
    (
        "DUPLICATED FILES",
        "OF DUPLICATED FILES, UP TO {} RECOVERABLE",
        lambda group: group.verified and group.kind == "file" and not group.inside_duplicate,
    ),
    (
        "",
        "OF DUPLICATES INSIDE DUPLICATED DIRECTORIES, UP TO {} RECOVERABLE",
        lambda group: group.verified and group.inside_duplicate,
    ),
    (
        "",
        "OF CANDIDATES, NOT VERIFIED (SAME SIZES AND NAMES, NEVER HASHED: SEE THE ERRORS), UP"
        " TO {} RECOVERABLE IF THEY ARE COPIES",
        lambda group: not group.verified,
    ),
]


def quote(text: str) -> str:
    """Return ``text`` with backslashes and non-printable characters escaped.

    Undecodable bytes (surrogate escapes) become ``\\xNN``, other non-printable characters
    ``\\n``, ``\\xNN``, ``\\uNNNN`` or ``\\UNNNNNNNN``.
    """
    if text.isprintable() and "\\" not in text:
        return text
    escaped = []
    for char in text:
        code = ord(char)
        if char in _ESCAPES:
            escaped.append(_ESCAPES[char])
        elif char.isprintable():
            escaped.append(char)
        elif 0xDC80 <= code <= 0xDCFF:
            escaped.append(f"\\x{code - 0xDC00:02x}")
        elif code < 0x100:
            escaped.append(f"\\x{code:02x}")
        elif code < 0x10000:
            escaped.append(f"\\u{code:04x}")
        else:
            escaped.append(f"\\U{code:08x}")
    return "".join(escaped)


def format_size(size: int) -> str:
    """Return ``size`` (bytes) in a human-readable form (binary units)."""
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024
        if value < 1024:
            break
    return f"{value:.1f} {unit}"


def _count(number: int, singular: str, plural: str | None = None) -> str:
    return f"{number} {singular if number == 1 else plural or singular + 's'}"


def _group_lines(group: Group) -> list[str]:
    copies = _count(len(group.members), "copy", "copies")
    files = f" ({_count(group.files, 'file')} each)" if group.kind == "directory" else ""
    names = "names differ" if group.names_differ else "names identical"
    lines = [f"{copies} of {format_size(group.size)}{files}, {names}:"]
    link = "hard-linked copy" if group.kind == "directory" else "hard link"
    for member in group.members:
        lines.append(f"  {quote(member.path)}")
        lines.extend(f"    same data ({link}): {quote(path)}" for path in member.same_data)
    if group.implied_copies:
        implied = _count(group.implied_copies, "more copy", "more copies")
        lines.append(f"  + {implied} inside the copies of duplicated parent directories")
    return lines


_NOT_MOUNTED = "not mounted at this path now"


def _time(ns: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ns / 1e9))


_MODE_NOTES = {"preview": "preview: contents not read", "inventory": "inventory"}


def _root_lines(roots: Sequence[Root]) -> list[str]:
    lines = ["Roots:"]
    for root in roots:
        line = f"  {quote(root.real_path)}"
        notes = []
        if root.status == "same-directory":
            line += f": the same directory as {quote(root.other or '')}, scanned once"
        elif root.status == "inside":
            line += f": inside {quote(root.other or '')}, scanned once"
        elif root.status == "error":
            line += ": not scanned (see the errors)"
        else:
            if root.scanned_ns is not None:
                notes.append(f"scanned {_time(root.scanned_ns)}")
            if root.updated_ns is not None:
                notes.append(f"partly rescanned {_time(root.updated_ns)}")
            if root.mode in _MODE_NOTES:
                notes.append(_MODE_NOTES[root.mode])
            if root.mounted is False:
                notes.append(_NOT_MOUNTED)
        if notes:
            line += f" ({', '.join(notes)})"
        lines.append(line)
    return lines


def _scanned_line(directories: int, files: int, size: int, symlinks: int, special: int) -> str:
    scanned = ", ".join(
        [
            _count(directories, "directory", "directories"),
            f"{_count(files, 'file')} ({format_size(size)})",
            _count(symlinks, "symbolic link"),
            _count(special, "special file"),
        ]
    )
    return f"Scanned: {scanned}."


def _hash_title(hash_name: str) -> str:
    return hash_name.upper().replace("SHA", "SHA-")


def _roots_lines(analysis: Analysis) -> list[str]:
    lines = _root_lines(analysis.roots)
    stats = analysis.stats
    lines.append(
        _scanned_line(
            stats.directories, stats.files, stats.bytes, stats.symlinks, stats.special_files
        )
    )
    read = f"{_count(stats.read_files, 'file')} ({format_size(stats.read_bytes)})"
    lines.append(f"Read and hashed with {_hash_title(analysis.hash_name)}: {read}.")
    if stats.unique_files:
        unique = f"{_count(stats.unique_files, 'file')} ({format_size(stats.unique_bytes)})"
        lines.append(f"Unique by their size (or their head and tail), not hashed: {unique}.")
    if stats.unverified_files:
        files = f"{_count(stats.unverified_files, 'file')} ({format_size(stats.unverified_bytes)})"
        lines.append(f"Never hashed, of a size that other files have (unverified): {files}.")
    if analysis.min_size:
        lines.append(f"Groups of less than {format_size(analysis.min_size)} per copy not shown.")
    return lines


def format_text(analysis: Analysis) -> str:
    """Return the text report of ``analysis``."""
    lines = _roots_lines(analysis)
    for empty_title, title, selected in _SECTIONS:
        groups = [group for group in analysis.groups if selected(group)]
        if not groups:
            if empty_title:
                lines += ["", f"*** NO {empty_title} ***"]
            continue
        recoverable = format_size(sum(group.recoverable for group in groups))
        header = f"*** {_count(len(groups), 'GROUP', 'GROUPS')} {title.format(recoverable)}"
        lines += ["", f"{header} ***"]
        for group in groups:
            lines += ["", *_group_lines(group)]
    lines += _hard_links_lines(analysis)
    stats = analysis.stats
    if stats.empty_files or stats.empty_directories:
        empty_files = _count(stats.empty_files, "empty file")
        empty_dirs = _count(stats.empty_directories, "empty directory", "empty directories")
        lines += [
            "",
            "*** EMPTY ITEMS ***",
            "",
            f"{empty_files} and {empty_dirs} (or holding only empty items), not reported as "
            "duplicates.",
        ]
    lines += _issues_lines(analysis.issues)
    return "\n".join(lines) + "\n"


def _hard_links_lines(analysis: Analysis) -> list[str]:
    if not analysis.hard_links:
        return []
    lines = ["", "*** HARD LINKS: THE SAME DATA, NOTHING TO RECOVER ***"]
    for links in analysis.hard_links:
        what = "hard-linked copies of a directory" if links.kind == "directory" else "hard links"
        lines += ["", f"{len(links.paths)} {what} of {format_size(links.size)}:"]
        lines.extend(f"  {quote(path)}" for path in links.paths)
    return lines


def _issues_lines(issues: Sequence[Issue], what: str = "ANALYSIS") -> list[str]:
    lines = []
    errors = sorted((issue for issue in issues if issue.is_error), key=lambda i: i.path)
    if errors:
        lines += ["", f"*** {_count(len(errors), 'ERROR')}: PARTIAL {what} ***", ""]
        lines.append("The directories holding these entries are never reported as duplicates.")
        lines.append("")
        lines.extend(f"{issue.kind}: {quote(issue.path)}: {issue.detail}" for issue in errors)
    mounts = sorted(issue.path for issue in issues if issue.kind == "mount-point")
    if mounts:
        lines += ["", f"*** {_count(len(mounts), 'MOUNT POINT')} NOT ENTERED ***", ""]
        lines.append("The directories holding them are never reported as duplicates.")
        lines.append("")
        lines.extend(quote(path) for path in mounts)
    excluded = sorted((issue for issue in issues if issue.kind == "excluded"), key=lambda i: i.path)
    if excluded:
        title = _count(len(excluded), "EXCLUDED ENTRY", "EXCLUDED ENTRIES")
        lines += ["", f"*** {title}, NOT SCANNED ***", ""]
        lines.append("The directories holding them are never reported as duplicates.")
        lines.append("")
        lines.extend(f"{quote(issue.path)}: {issue.detail}" for issue in excluded)
    return lines


def format_scan(result: "ScanResult") -> str:
    """Return the summary of a scan into a catalog."""
    tree: Tree = result.tree
    lines = [f"Catalog: {quote(result.catalog)}", *_root_lines(tree.roots)]
    files = [index for index in range(len(tree)) if tree.kind[index] == Kind.FILE]
    lines.append(
        _scanned_line(
            tree.kind.count(Kind.DIRECTORY),
            len(files),
            sum(tree.size[index] for index in files),
            tree.kind.count(Kind.SYMLINK),
            tree.kind.count(Kind.SPECIAL),
        )
    )
    read = f"{_count(tree.read_files, 'file')} ({format_size(tree.read_bytes)})"
    reused = _count(result.reused_files, "file")
    lines.append(
        f"Read and hashed with {_hash_title(tree.hash_name)}: {read}; unchanged since a "
        f"previous scan, not read again: {reused} ({format_size(result.reused_bytes)})."
    )
    if tree.partial_files:
        partial = f"{_count(tree.partial_files, 'file')} ({format_size(tree.partial_bytes)})"
        lines.append(f"Heads and tails read, to compare files of the same size: {partial}.")
    for reason, (count, size) in _not_read(tree).items():
        lines.append(f"Not read, {reason}: {_count(count, 'file')} ({format_size(size)}).")
    if result.other_files:
        others = _count(result.other_files, "file")
        lines.append(f"Read in other snapshots of the catalog, to compare them: {others}.")
    lines += _issues_lines(tree.issues, "SCAN")
    return "\n".join(lines) + "\n"


def _not_read(tree: Tree) -> dict[str, tuple[int, int]]:
    """The files of a scan that have no digest at all, by reason."""
    preview = bytearray(len(tree))
    for root in tree.roots:
        if root.node is not None and root.mode == "preview":
            preview[root.node : tree.end[root.node]] = b"\1" * (tree.end[root.node] - root.node)
    counts: dict[str, tuple[int, int]] = {}
    for index in files_to_hash(tree):
        if index not in tree.digest and index not in tree.partial:
            reason = "preview" if preview[index] else "no other file of the same size"
            files, size = counts.get(reason, (0, 0))
            counts[reason] = (files + 1, size + tree.size[index])
    return dict(sorted(counts.items()))


_LOCATION_STATES = {
    "incomplete": "contents not fully known (see the errors of pydfm report): no copy can be "
    "claimed",
    "empty": "only empty files and directories: never compared",
    "unverified": "some files never hashed (see the errors of pydfm report): only candidates with "
    "the same sizes and names",
    "not-compared": "symbolic links and special files are only compared within their directory",
}


def format_locations(locations: Sequence[Location]) -> str:
    """Return the copies of the located entries as text (:func:`pydfm.core.locate`)."""
    lines: list[str] = []
    for location in locations:
        if lines:
            lines.append("")
        what = f"{location.kind}"
        if location.state == "ok":
            files = f" ({_count(location.files, 'file')})" if location.kind == "directory" else ""
            what += f" of {format_size(location.size)}{files}"
            copies = sum(not copy.same_data for copy in location.copies)
            what += f", {_count(copies, 'other copy', 'other copies')}" if copies else ", no copy"
        else:
            what += f": {_LOCATION_STATES[location.state]}"
        lines.append(f"{quote(location.path)}: {what}")
        link = "hard-linked copy" if location.kind == "directory" else "hard link"
        for copy in location.copies:
            notes = [f"same data ({link})"] if copy.same_data else []
            notes += ["names differ"] if copy.names_differ else []
            notes += [_NOT_MOUNTED] if not copy.mounted else []
            lines.append(f"  {quote(copy.path)}" + (f" ({', '.join(notes)})" if notes else ""))
        if location.unverified:
            files = _count(location.unverified, "file")
            lines.append(
                f"  + {files} elsewhere of the same size, never hashed (see the errors of pydfm "
                "report): more copies are possible"
            )
    return "\n".join(lines) + "\n"


def locations_to_json(locations: Sequence[Location]) -> dict[str, Any]:
    """Return the located entries as plain data for :func:`json.dumps`."""
    return {
        "pydfm": __version__,
        "format": 1,
        "locations": [
            {
                "path": location.path,
                "kind": location.kind,
                "state": location.state,
                "size": location.size,
                "files": location.files,
                "found": location.found,
                "unverified": location.unverified,
                "copies": [
                    {
                        "path": copy.path,
                        "same_data": copy.same_data,
                        "names_differ": copy.names_differ,
                        "mounted": copy.mounted,
                    }
                    for copy in location.copies
                ],
            }
            for location in locations
        ],
    }


def to_json(analysis: Analysis) -> dict[str, Any]:
    """Return ``analysis`` as plain data for :func:`json.dumps` (``ensure_ascii``: paths may
    hold lone surrogates)."""
    stats = analysis.stats
    return {
        "pydfm": __version__,
        "format": 1,
        "hash": analysis.hash_name,
        "partial": analysis.partial,
        "min_size": analysis.min_size,
        "roots": [
            {
                "path": root.path,
                "real_path": root.real_path,
                "status": root.status,
                "other": root.other,
                "scanned_ns": root.scanned_ns,
                "updated_ns": root.updated_ns,
                "mounted": root.mounted,
                "mode": root.mode,
            }
            for root in analysis.roots
        ],
        "stats": {
            "directories": stats.directories,
            "files": stats.files,
            "symlinks": stats.symlinks,
            "special_files": stats.special_files,
            "bytes": stats.bytes,
            "read_files": stats.read_files,
            "read_bytes": stats.read_bytes,
            "empty_files": stats.empty_files,
            "empty_directories": stats.empty_directories,
            "unique_files": stats.unique_files,
            "unique_bytes": stats.unique_bytes,
            "unverified_files": stats.unverified_files,
            "unverified_bytes": stats.unverified_bytes,
        },
        "groups": [
            {
                "kind": group.kind,
                "size": group.size,
                "files": group.files,
                "copies": len(group.members),
                "implied_copies": group.implied_copies,
                "recoverable": group.recoverable,
                "names_differ": group.names_differ,
                "inside_duplicate": group.inside_duplicate,
                "verified": group.verified,
                "members": [
                    {"path": member.path, "same_data": list(member.same_data)}
                    for member in group.members
                ],
            }
            for group in analysis.groups
        ],
        "hard_links": [
            {"kind": links.kind, "size": links.size, "paths": list(links.paths)}
            for links in analysis.hard_links
        ],
        "issues": [
            {
                "path": issue.path,
                "kind": issue.kind,
                "detail": issue.detail,
                "error": issue.is_error,
            }
            for issue in analysis.issues
        ],
    }
