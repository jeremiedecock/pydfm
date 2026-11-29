# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""Format an :class:`~pydfm.core.Analysis` as a text report or as JSON.

In the text report, every path takes one line and reads unambiguously: backslashes, control
characters (newlines...), invisible characters and the bytes that are not valid in the
file-system encoding are escaped (:func:`quote`). In JSON, paths are the file-system paths
decoded as Python does (:func:`os.fsdecode`): undecodable bytes are lone surrogates
``\\udc80``-``\\udcff``, escaped by the ASCII-only output.
"""

__all__ = ["format_size", "format_text", "quote", "to_json"]

from collections.abc import Callable
from typing import Any

from pydfm import __version__
from pydfm.core import Analysis, Group

_ESCAPES = {"\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t"}

_SECTIONS: list[tuple[str, str, Callable[[Group], bool]]] = [
    (
        "DUPLICATED DIRECTORIES",
        "OF DUPLICATED DIRECTORIES",
        lambda group: group.kind == "directory" and not group.inside_duplicate,
    ),
    (
        "DUPLICATED FILES",
        "OF DUPLICATED FILES",
        lambda group: group.kind == "file" and not group.inside_duplicate,
    ),
    (
        "",
        "OF DUPLICATES INSIDE DUPLICATED DIRECTORIES",
        lambda group: group.inside_duplicate,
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


def _roots_lines(analysis: Analysis) -> list[str]:
    lines = ["Roots:"]
    for root in analysis.roots:
        line = f"  {quote(root.real_path)}"
        if root.status == "same-directory":
            line += f": the same directory as {quote(root.other or '')}, scanned once"
        elif root.status == "inside":
            line += f": inside {quote(root.other or '')}, scanned once"
        elif root.status == "error":
            line += ": not scanned (see the errors)"
        lines.append(line)
    stats = analysis.stats
    scanned = ", ".join(
        [
            _count(stats.directories, "directory", "directories"),
            f"{_count(stats.files, 'file')} ({format_size(stats.bytes)})",
            _count(stats.symlinks, "symbolic link"),
            _count(stats.special_files, "special file"),
        ]
    )
    lines.append(f"Scanned: {scanned}.")
    hash_name = analysis.hash_name.upper().replace("SHA", "SHA-")
    read = f"{_count(stats.read_files, 'file')} ({format_size(stats.read_bytes)})"
    lines.append(f"Read and hashed with {hash_name}: {read}.")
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
        header = f"*** {_count(len(groups), 'GROUP', 'GROUPS')} {title}"
        lines += ["", f"{header}, UP TO {recoverable} RECOVERABLE ***"]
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
    lines += _issues_lines(analysis)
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


def _issues_lines(analysis: Analysis) -> list[str]:
    lines = []
    errors = sorted((issue for issue in analysis.issues if issue.is_error), key=lambda i: i.path)
    if errors:
        lines += ["", f"*** {_count(len(errors), 'ERROR')}: PARTIAL ANALYSIS ***", ""]
        lines.append("The directories holding these entries are never reported as duplicates.")
        lines.append("")
        lines.extend(f"{issue.kind}: {quote(issue.path)}: {issue.detail}" for issue in errors)
    mounts = sorted(issue.path for issue in analysis.issues if issue.kind == "mount-point")
    if mounts:
        lines += ["", f"*** {_count(len(mounts), 'MOUNT POINT')} NOT ENTERED ***", ""]
        lines.append("The directories holding them are never reported as duplicates.")
        lines.append("")
        lines.extend(quote(path) for path in mounts)
    return lines


def to_json(analysis: Analysis) -> dict[str, Any]:
    """Return ``analysis`` as plain data for :func:`json.dumps` (``ensure_ascii``: paths may
    hold lone surrogates)."""
    stats = analysis.stats
    return {
        "pydfm": __version__,
        "format": 1,
        "hash": analysis.hash_name,
        "partial": analysis.partial,
        "roots": [
            {
                "path": root.path,
                "real_path": root.real_path,
                "status": root.status,
                "other": root.other,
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
