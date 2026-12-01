# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""Format an :class:`~pydfm.core.Analysis` as a text report or as JSON.

In the text report, every path takes one line and reads unambiguously: backslashes, control
characters (newlines...), invisible characters and the bytes that are not valid in the
file-system encoding are escaped (:func:`quote`); the patterns of the rules are shown as
Python strings. In JSON, paths are the file-system paths decoded as Python does
(:func:`os.fsdecode`): undecodable bytes are lone surrogates ``\\udc80``-``\\udcff``, escaped
by the ASCII-only output. Every report states the rules in effect (PLAN.md 2.3.10).
"""

__all__ = [
    "comparison_to_json",
    "format_comparison",
    "format_locations",
    "format_scan",
    "format_similar",
    "format_size",
    "format_text",
    "locations_to_json",
    "quote",
    "root_notes",
    "similar_to_json",
    "summary_lines",
    "to_json",
]

import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from pydfm import __version__
from pydfm.compare import Comparison, DiffEntry, Difference, Side, Similar
from pydfm.core import (
    ALMOST_REDUNDANT,
    Analysis,
    Group,
    Location,
    Member,
    Redundant,
    compared_files,
)
from pydfm.rules import CACHE_TAGS_TEXT, Rules
from pydfm.scan import CACHE_TAG, Issue, Kind, Root, Tree, files_to_hash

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


def _ignored(count: int, size: int) -> str:
    """``count`` ignored entries holding ``size`` bytes, as text."""
    return f"{_count(count, 'ignored entry', 'ignored entries')} of {format_size(size)}"


def _plus_ignored(count: int, size: int) -> str:
    """The ignored entries that an entry holds, to follow its size (nothing if none)."""
    return f" + {_ignored(count, size)}" if count else ""


def _patterns(patterns: Sequence[str]) -> str:
    return ", ".join(map(repr, patterns))


def _rules_line(rules: Rules) -> str:
    """The rules in effect (PLAN.md 2.3.10)."""
    return f"Rules: ignoring {rules.ignoring()}; atomic units: {_patterns(rules.atomic_patterns)}."


def _scan_rules(rules: Rules, analysis_rules: Rules) -> str:
    """The rules of the scan of a root, when they are not ``analysis_rules`` (those of the
    analysis): its cache directories are not known if its scans did not read the tags."""
    text = f"scanned with other rules: ignoring {rules.ignoring()}"
    text += f", atomic units {_patterns(rules.atomic)} too" if rules.atomic else ""
    if analysis_rules.ignore_cache_tags and not rules.ignore_cache_tags:
        text += f"; {CACHE_TAG} not read, its cache directories are compared"
    return text


def _member_notes(member: Member) -> str:
    notes = [f"+ {_ignored(member.ignored, member.ignored_bytes)}"] if member.ignored else []
    notes += ["atomic unit"] if member.unit else []
    notes += ["inside an atomic unit"] if member.inside_unit else []
    return f" ({', '.join(notes)})" if notes else ""


def _group_lines(group: Group) -> list[str]:
    copies = _count(len(group.members), "copy", "copies")
    files = f" ({_count(group.files, 'file')} each)" if group.kind == "directory" else ""
    names = "names differ" if group.names_differ else "names identical"
    if any(member.ignored for member in group.members):
        names = f"identical except ignored entries, {names}"
    lines = [f"{copies} of {format_size(group.size)}{files}, {names}:"]
    link = "hard-linked copy" if group.kind == "directory" else "hard link"
    for member in group.members:
        lines.append(f"  {quote(member.path)}{_member_notes(member)}")
        lines.extend(f"    same data ({link}): {quote(path)}" for path in member.same_data)
    if group.implied_copies:
        implied = _count(group.implied_copies, "more copy", "more copies")
        lines.append(f"  + {implied} inside the copies of duplicated parent directories")
    return lines


_NOT_MOUNTED = "not mounted at this path now"


def _time(ns: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ns / 1e9))


_MODE_NOTES = {"preview": "preview: contents not read", "inventory": "inventory"}


_NOT_SCANNED_BY_ITSELF = ("same-directory", "inside", "error")


def root_notes(root: Root, rules: Rules | None = None) -> list[str]:
    """What the reports say of ``root`` after its path: why it was not scanned by itself (its
    status), or its scan times, its mode, whether it is mounted at its path now and the rules
    of its scans when they are not ``rules`` (paths escaped by :func:`quote`)."""
    if root.status == "same-directory":
        return [f"the same directory as {quote(root.other or '')}, scanned once"]
    if root.status == "inside":
        return [f"inside {quote(root.other or '')}, scanned once"]
    if root.status == "error":
        return ["not scanned (see the errors)"]
    notes = []
    if root.scanned_ns is not None:
        notes.append(f"scanned {_time(root.scanned_ns)}")
    if root.updated_ns is not None:
        notes.append(f"partly rescanned {_time(root.updated_ns)}")
    if root.mode in _MODE_NOTES:
        notes.append(_MODE_NOTES[root.mode])
    if root.mounted is False:
        notes.append(_NOT_MOUNTED)
    if rules is not None and root.rules is not None and not root.rules.equivalent(rules):
        notes.append(_scan_rules(root.rules, rules))
    return notes


def _root_lines(roots: Sequence[Root], rules: Rules | None = None) -> list[str]:
    """The roots, with the rules of their scans when they are not ``rules``."""
    lines = ["Roots:"]
    for root in roots:
        line = f"  {quote(root.real_path)}"
        notes = root_notes(root, rules)
        if root.status in _NOT_SCANNED_BY_ITSELF:
            line += f": {notes[0]}"
        elif notes:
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


def summary_lines(analysis: Analysis) -> list[str]:
    """The head of the text report after its roots: the entries scanned, the files read and
    hashed or not, the rules in effect, the duplicates only inside atomic units, and the
    minimum size of the groups shown."""
    stats = analysis.stats
    lines = [
        _scanned_line(
            stats.directories, stats.files, stats.bytes, stats.symlinks, stats.special_files
        )
    ]
    read = f"{_count(stats.read_files, 'file')} ({format_size(stats.read_bytes)})"
    lines.append(f"Read and hashed with {_hash_title(analysis.hash_name)}: {read}.")
    if stats.unique_files:
        unique = f"{_count(stats.unique_files, 'file')} ({format_size(stats.unique_bytes)})"
        lines.append(f"Unique by their size (or their head and tail), not hashed: {unique}.")
    if stats.unverified_files:
        files = f"{_count(stats.unverified_files, 'file')} ({format_size(stats.unverified_bytes)})"
        lines.append(f"Never hashed, of a size that other files have (unverified): {files}.")
    lines.append(_rules_line(analysis.rules))
    if analysis.groups_inside_units:
        groups = _count(analysis.groups_inside_units, "group")
        lines.append(f"Duplicates only inside atomic units, not listed: {groups}.")
    if analysis.min_size:
        lines.append(f"Groups of less than {format_size(analysis.min_size)} per copy not shown.")
    return lines


def format_text(analysis: Analysis) -> str:
    """Return the text report of ``analysis``."""
    lines = [*_root_lines(analysis.roots, analysis.rules), *summary_lines(analysis)]
    for position, (empty_title, title, selected) in enumerate(_SECTIONS):
        if position == 1:  # After the duplicated directories.
            lines += _redundant_lines(analysis.redundant)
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
    lines += _ignored_lines(analysis)
    lines += _issues_lines(analysis.issues)
    return "\n".join(lines) + "\n"


def _ignored_lines(analysis: Analysis) -> list[str]:
    """What the ignore rules ignore: the entries matching each one, the directories holding
    the most."""
    totals = analysis.ignored_totals
    if not totals:
        return []
    entries = sum(total.entries for total in totals)
    if not entries:
        return ["", "*** NO IGNORED ENTRIES ***"]
    size = format_size(sum(total.bytes for total in totals))
    title = _count(entries, "IGNORED ENTRY", "IGNORED ENTRIES")
    lines = ["", f"*** {title} OF {size}, ANALYZED AS IF DELETED ***", ""]
    lines.append("By rule (the top-most entries matching it, with what they hold):")
    for total in totals:
        what = _count(total.entries, "entry", "entries") + f" of {format_size(total.bytes)}"
        rule = CACHE_TAGS_TEXT if total.pattern is None else repr(total.pattern)
        lines.append(f"  {rule}: {what if total.entries else 'nothing'}")
    lines += ["", "The directories holding the most of them:"]
    for directory in analysis.ignored_directories:
        entries_text = _count(directory.entries, "entry", "entries")
        lines.append(f"  {quote(directory.path)}: {entries_text} of {format_size(directory.bytes)}")
    return lines


UNIQUE_SHOWN = 10
"""The number of contents found nowhere else listed for a directory in the text report."""


def _percent(part: int, whole: int) -> str:
    """``part / whole`` as a percentage rounded down (never 100% unless equal)."""
    return f"{part * 100 // whole}%" if whole else "0%"


def _redundant_lines(items: Sequence[Redundant]) -> list[str]:
    lines = []
    fully = [item for item in items if item.fully]
    almost = [item for item in items if not item.fully]
    if fully:
        title = _count(len(fully), "DIRECTORY", "DIRECTORIES")
        lines += [
            "",
            f"*** {title} WHOSE CONTENTS ALL EXIST ELSEWHERE (NOT EXACT COPIES) ***",
            "",
            "Each one is judged alone: deleting several of them can lose data, as their copies "
            "may be in each other.",
        ]
    for item in fully:
        files = f"({_count(item.files, 'file')}){_plus_ignored(item.ignored, item.ignored_bytes)}"
        lines += ["", f"{quote(item.path)}: {format_size(item.size)} {files}, all elsewhere:"]
        lines += _witness_lines(item)
    if almost:
        title = _count(len(almost), "DIRECTORY", "DIRECTORIES")
        share = int(ALMOST_REDUNDANT * 100)
        lines += [
            "",
            f"*** {title} WHOSE CONTENTS ALMOST ALL EXIST ELSEWHERE (AT LEAST {share}% OF THEIR "
            "BYTES) ***",
        ]
    for item in almost:
        files = f"({_count(item.files, 'file')}){_plus_ignored(item.ignored, item.ignored_bytes)}"
        unique = f"{_count(len(item.unique), 'content')} ({format_size(item.unique_bytes)})"
        lines += [
            "",
            f"{quote(item.path)}: {format_size(item.size)} {files}, {unique} found nowhere else:",
        ]
        for unique_item in item.unique[:UNIQUE_SHOWN]:
            what = format_size(unique_item.size)
            if not unique_item.unit:
                what = _KIND_NOTES.get(unique_item.kind, what)
            lines.append(f"  only here: {quote(unique_item.path)} ({what})")
        if len(item.unique) > UNIQUE_SHOWN:
            lines.append(f"  + {len(item.unique) - UNIQUE_SHOWN} more found nowhere else")
        lines += _witness_lines(item)
    return lines


_KIND_NOTES = {
    "directory": "empty directory",
    "symlink": "symbolic link",
    "special": "special file",
}


def _witness_lines(item: Redundant) -> list[str]:
    lines = []
    for witness in item.witnesses:
        note = f" ({_NOT_MOUNTED})" if not witness.mounted else ""
        share = _percent(witness.bytes, item.size)
        lines.append(f"  copies in {quote(witness.path)}{note}: {share} of its bytes")
    if item.other_witnesses:
        lines.append(
            f"  + copies in {_count(item.other_witnesses, 'more directory', 'more directories')}"
        )
    if item.freed < item.size + item.ignored_bytes:
        lines.append(
            f"  deleting it frees {format_size(item.freed)} only (some of its files have hard "
            "links elsewhere)"
        )
    return lines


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
    for reason, (count, size) in _not_read(result).items():
        lines.append(f"Not read, {reason}: {_count(count, 'file')} ({format_size(size)}).")
    if result.other_files:
        others = _count(result.other_files, "file")
        lines.append(f"Read in other snapshots of the catalog, to compare them: {others}.")
    lines.append(_rules_line(result.rules))
    lines += _issues_lines(result.issues, "SCAN")
    return "\n".join(lines) + "\n"


def _not_read(result: "ScanResult") -> dict[str, tuple[int, int]]:
    """The files of a scan that have no digest at all, by reason."""
    tree, masks = result.tree, result.masks
    preview = bytearray(len(tree))
    for root in tree.roots:
        if root.node is not None and root.mode == "preview":
            preview[root.node : tree.end[root.node]] = b"\1" * (tree.end[root.node] - root.node)
    compared = None  # The files compared under the rules of the scan, if some are ignored.
    if masks is not None and masks.tops:
        compared = bytearray(len(tree))
        for index in compared_files(tree, masks)[0]:
            compared[index] = 1
    counts: dict[str, tuple[int, int]] = {}
    for index in files_to_hash(tree):
        if index not in tree.digest and index not in tree.partial:
            if preview[index]:
                reason = "preview"
            elif compared is not None and not compared[index]:
                reason = "ignored by the rules"
            else:
                reason = "no other file of the same size"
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
    "ignored": "ignored by the rules: never compared, never a copy",
}


def format_locations(locations: Sequence[Location], rules: Rules | None = None) -> str:
    """Return the copies of the located entries as text (:func:`pydfm.core.locate`), under
    ``rules`` (stated first, if given)."""
    lines: list[str] = [] if rules is None else [_rules_line(rules)]
    for location in locations:
        if lines:
            lines.append("")
        what = f"{location.kind}"
        if location.state == "ok":
            files = f" ({_count(location.files, 'file')})" if location.kind == "directory" else ""
            files += _plus_ignored(location.ignored, location.ignored_bytes)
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


def locations_to_json(locations: Sequence[Location], rules: Rules | None = None) -> dict[str, Any]:
    """Return the located entries (under ``rules``, if known) as plain data for
    :func:`json.dumps`."""
    return {
        "pydfm": __version__,
        "format": 1,
        "rules": _rules_json(rules),
        "locations": [
            {
                "path": location.path,
                "kind": location.kind,
                "state": location.state,
                "size": location.size,
                "files": location.files,
                "ignored": location.ignored,
                "ignored_bytes": location.ignored_bytes,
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


def _rules_json(rules: Rules | None) -> dict[str, Any] | None:
    """The rules in effect (the built-in atomic rules included), ``None`` if not known."""
    if rules is None:
        return None
    return {
        "ignore": list(rules.ignore),
        "ignore_cache_tags": rules.ignore_cache_tags,
        "atomic": list(rules.atomic_patterns),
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
        "rules": _rules_json(analysis.rules),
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
                "rules": _rules_json(root.rules),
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
                    {
                        "path": member.path,
                        "same_data": list(member.same_data),
                        "ignored": member.ignored,
                        "ignored_bytes": member.ignored_bytes,
                        "inside_unit": member.inside_unit,
                        "unit": member.unit,
                    }
                    for member in group.members
                ],
            }
            for group in analysis.groups
        ],
        "groups_inside_units": analysis.groups_inside_units,
        "redundant": [
            {
                "path": item.path,
                "size": item.size,
                "files": item.files,
                "freed": item.freed,
                "ignored": item.ignored,
                "ignored_bytes": item.ignored_bytes,
                "fully": item.fully,
                "unique": [
                    {
                        "path": unique.path,
                        "kind": unique.kind,
                        "size": unique.size,
                        "unit": unique.unit,
                    }
                    for unique in item.unique
                ],
                "unique_bytes": item.unique_bytes,
                "witnesses": [
                    {"path": witness.path, "bytes": witness.bytes, "mounted": witness.mounted}
                    for witness in item.witnesses
                ],
                "other_witnesses": item.other_witnesses,
            }
            for item in analysis.redundant
        ],
        "hard_links": [
            {"kind": links.kind, "size": links.size, "paths": list(links.paths)}
            for links in analysis.hard_links
        ],
        "ignored_totals": [
            {"pattern": total.pattern, "entries": total.entries, "bytes": total.bytes}
            for total in analysis.ignored_totals
        ],
        "ignored_directories": [
            {"path": directory.path, "entries": directory.entries, "bytes": directory.bytes}
            for directory in analysis.ignored_directories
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


# SIMILAR DIRECTORIES AND DIFFERENCES ##########################################


def _side_line(side: Side) -> str:
    notes = []
    if not side.complete:
        notes.append("incomplete: only its known part is compared (see the errors)")
    if not side.mounted:
        notes.append(_NOT_MOUNTED)
    files = f"({_count(side.files, 'file')}){_plus_ignored(side.ignored, side.ignored_bytes)}"
    return f"{quote(side.path)}: {format_size(side.size)} {files}" + "".join(
        f", {note}" for note in notes
    )


def format_similar(
    analysis: Analysis, pairs: Sequence[Similar], *, min_similarity: float, total: int
) -> str:
    """Return the similar directories of ``analysis`` as text (:func:`pydfm.compare.similar`):
    ``pairs``, the first of ``total`` pairs found with at least ``min_similarity``."""
    lines = [*_root_lines(analysis.roots, analysis.rules), _rules_line(analysis.rules)]
    threshold = round(min_similarity * 100)
    if not pairs:
        lines += ["", f"*** NO SIMILAR DIRECTORIES (AT LEAST {threshold}% ALIKE) ***"]
    else:
        title = _count(total, "PAIR", "PAIRS")
        lines += [
            "",
            f"*** {title} OF SIMILAR DIRECTORIES (AT LEAST {threshold}% ALIKE), BY BYTES IN "
            "COMMON ***",
            "",
            "Alike: the bytes of the files in common over the bytes of either directory (names "
            "and organization ignored). See what differs with: pydfm diff DIR_A DIR_B.",
        ]
        if len(pairs) < total:
            lines.append(f"Only the first {len(pairs)} are shown (--limit).")
    for pair in pairs:
        files = _count(pair.shared_files, "file")
        alike = _percent(pair.shared, pair.a.size + pair.b.size - pair.shared)
        lines += ["", f"{alike} alike, {format_size(pair.shared)} in common ({files}):"]
        for side in (pair.a, pair.b):
            lines.append(f"  {_side_line(side)}, {_percent(pair.shared, side.size)} in the other")
    lines += _issues_lines(analysis.issues)
    return "\n".join(lines) + "\n"


def _side_json(side: Side) -> dict[str, Any]:
    return {
        "path": side.path,
        "size": side.size,
        "files": side.files,
        "ignored": side.ignored,
        "ignored_bytes": side.ignored_bytes,
        "complete": side.complete,
        "mounted": side.mounted,
    }


def similar_to_json(
    analysis: Analysis, pairs: Sequence[Similar], *, min_similarity: float, total: int
) -> dict[str, Any]:
    """Return the similar directories as plain data for :func:`json.dumps`."""
    return {
        "pydfm": __version__,
        "format": 1,
        "partial": analysis.partial,
        "min_similarity": min_similarity,
        "min_size": analysis.min_size,
        "rules": _rules_json(analysis.rules),
        "total": total,
        "pairs": [
            {
                "a": _side_json(pair.a),
                "b": _side_json(pair.b),
                "shared": pair.shared,
                "shared_files": pair.shared_files,
                "similarity": pair.similarity,
                "containment": list(pair.containment),
            }
            for pair in pairs
        ],
        "issues": _issues_json(analysis.issues),
    }


def _issues_json(issues: Sequence[Issue]) -> list[dict[str, Any]]:
    return [
        {"path": issue.path, "kind": issue.kind, "detail": issue.detail, "error": issue.is_error}
        for issue in issues
    ]


_DIFF_MARKS = {"renamed": "R", "modified": "M", "only-a": "-", "only-b": "+", "unknown": "?"}

_DIFF_LEGEND = (
    "R: the same contents at another path (renamed, moved or another copy), M: the same path "
    "with other contents, -: only in A, +: only in B, ?: contents not known."
)


def _entry_text(entry: DiffEntry) -> str:
    if entry.kind == "directory":
        return f"{quote(entry.path)}/ (directory: {format_size(entry.size)}, {_count(entry.files, 'file')})"
    what = _KIND_NOTES.get(entry.kind, entry.kind if entry.kind == "unknown" else "")
    return f"{quote(entry.path)} ({what or format_size(entry.size)})"


def _difference_line(difference: Difference) -> str:
    mark = _DIFF_MARKS[difference.change]
    first, second = difference.a, difference.b
    if difference.change == "renamed" and first is not None and second is not None:
        names = ", names inside differ" if difference.names_differ else ""
        return f"{mark}  {quote(first.path)} -> {_entry_text(second)}{names}"
    if difference.change == "modified" and first is not None and second is not None:
        sizes = f"{format_size(first.size)} in A, {format_size(second.size)} in B"
        return f"{mark}  {quote(first.path)} ({sizes})"
    if difference.change == "unknown":
        side, entry = ("A", first) if first is not None else ("B", second)
        assert entry is not None
        return f"{mark}  {quote(entry.path) or '.'} (in {side}: {difference.detail})"
    entry = first or second
    assert entry is not None
    return f"{mark}  {_entry_text(entry)}"


def format_comparison(comparison: Comparison, rules: Rules | None = None) -> str:
    """Return what differs between two directories as text (:func:`pydfm.compare.compare`),
    under ``rules`` (stated, if given)."""
    shared = comparison.shared
    lines = [f"A: {_side_line(comparison.a)}", f"B: {_side_line(comparison.b)}"]
    if rules is not None:
        lines.append(_rules_line(rules))
    in_a = _percent(shared, comparison.a.size)
    in_b = _percent(shared, comparison.b.size)
    alike = _percent(shared, comparison.a.size + comparison.b.size - shared)
    identical = (
        f"{format_size(comparison.identical)} ({_count(comparison.identical_files, 'file')})"
    )
    lines.append(
        f"In common: {format_size(shared)} ({_count(comparison.shared_files, 'file')}), {in_a} "
        f"of A and {in_b} of B ({alike} alike); identical at the same paths: {identical}."
    )
    if not comparison.differences:
        lines += ["", "No difference: the same contents and names."]
        return "\n".join(lines) + "\n"
    lines.append("")
    lines.extend(_difference_line(difference) for difference in comparison.differences)
    lines += ["", _DIFF_LEGEND]
    return "\n".join(lines) + "\n"


def _diff_entry_json(entry: DiffEntry | None) -> dict[str, Any] | None:
    if entry is None:
        return None
    return {"path": entry.path, "kind": entry.kind, "size": entry.size, "files": entry.files}


def comparison_to_json(comparison: Comparison, rules: Rules | None = None) -> dict[str, Any]:
    """Return what differs between two directories (under ``rules``, if known) as plain data
    for :func:`json.dumps`."""
    return {
        "pydfm": __version__,
        "format": 1,
        "rules": _rules_json(rules),
        "a": _side_json(comparison.a),
        "b": _side_json(comparison.b),
        "shared": comparison.shared,
        "shared_files": comparison.shared_files,
        "similarity": comparison.similarity,
        "containment": list(comparison.containment),
        "identical": comparison.identical,
        "identical_files": comparison.identical_files,
        "partial": comparison.partial,
        "differences": [
            {
                "change": difference.change,
                "a": _diff_entry_json(difference.a),
                "b": _diff_entry_json(difference.b),
                "names_differ": difference.names_differ,
                "detail": difference.detail,
            }
            for difference in comparison.differences
        ],
    }
