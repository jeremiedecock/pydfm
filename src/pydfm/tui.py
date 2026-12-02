# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock
# pylint: disable=too-many-lines

"""The TUI: ``pydfm tui``, a read-only front-end in the terminal (PLAN.md 2.7 and 2.10, phase
5a), built with Textual.

The application loads one analysis from the catalog (:meth:`~pydfm.catalog.Catalog.analyze`,
then a :class:`~pydfm.browse.Browser` over it) in a thread worker, behind a screen showing its
progress, then shows its views (the overview, the tree, the duplicate groups, the redundant
directories, the similar directories), and the screens pushed on them ("where else is this?",
a group, a redundant directory, the differences between two directories), whose data all come
from the browser; the computations whose cost grows with what they compare (the similar
directories, the differences) run in thread workers, cancellable. Every list is a
:class:`PagedTable`, which holds one page of a query at a time: no widget holds a whole list.

Nothing is written: the catalog is opened read-only (``PRAGMA query_only``) and closed once the
analysis is loaded. Every path is shown escaped by :func:`~pydfm.report.quote`, in a
:class:`rich.text.Text`: never parsed as markup. The only outside interactions are explicit
keys: copying the path of an entry (OSC 52: :meth:`TuiApp.copy_path`) and opening its directory
in the file manager (``xdg-open``: :meth:`TuiApp.open_directory`), each refused when unsafe.

Only the ``tui`` subcommand imports this module, and Textual with it: the rest of pydfm does not
need Textual.
"""

__all__ = [
    "MIN_HEIGHT",
    "MIN_WIDTH",
    "SIMILAR_LIMIT",
    "Column",
    "DifferencesScreen",
    "GroupScreen",
    "GroupsScreen",
    "LoadingScreen",
    "OverviewScreen",
    "PagedTable",
    "PathLine",
    "RedundantDirectoryScreen",
    "RedundantScreen",
    "SimilarScreen",
    "TreeScreen",
    "TuiApp",
    "WhereScreen",
    "run",
]

import bisect
import dataclasses
import functools
import gc
import itertools
import os
import stat
import subprocess
import sys
import threading
import time
import traceback
from array import array
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from rich.cells import get_character_cell_size
from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.message import Message
from textual.screen import Screen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import (
    Checkbox,
    DataTable,
    Footer,
    Input,
    ProgressBar,
    Select,
    Static,
)
from textual.worker import Worker, WorkerState

from pydfm import __version__
from pydfm.browse import CHANGES, NAMES, ORDERS, PAGE, SECTIONS, Browser, Item, Page, Where
from pydfm.catalog import Catalog, CatalogError
from pydfm.compare import MIN_SIMILARITY, Comparison, DiffEntry, Difference, Side, Similar
from pydfm.config import parse_size
from pydfm.core import (
    ALMOST_REDUNDANT,
    Analysis,
    Copy,
    Group,
    HardLinks,
    Member,
    Redundant,
    Unique,
    Witness,
)
from pydfm.report import format_size, quote, root_notes, summary_lines
from pydfm.rules import CACHE_TAGS_TEXT, NO_RULES, IgnoredDirectory, IgnoredTotal, Rules
from pydfm.scan import Hooks, Issue, Progress, Root

MIN_WIDTH = 80
"""The columns of the smallest terminal shown (below, a notice replaces the views)."""
MIN_HEIGHT = 24
"""The lines of the smallest terminal shown."""

TOO_SMALL = f"The terminal is too small: pydfm needs {MIN_WIDTH} × {MIN_HEIGHT} at least."

_PHASES = {
    "load": "Loading the snapshots of the catalog",
    "analyze": "Analyzing",
    "browse": "Preparing the views",
}

SIMILAR_LIMIT = 50
"""The pairs of similar directories shown at most, by default (as ``pydfm similar``)."""

_LOAD = "load"
"""The name of the worker loading the analysis."""
_WHERE = "where"
"""The name of the worker counting the files never hashed of "where else is this?"."""
_SIMILAR = "similar"
"""The name of the worker searching the similar directories."""
_DIFF = "diff"
"""The name of the worker comparing two directories."""

_NO_ENTRY = "This row names no entry of the analysis."

_COPIED = "Path copied (OSC 52: some terminals ignore it, and then nothing was copied)."
_NOT_COPIED = (
    "Path not copied: it holds characters that are not printable (control or invisible "
    "characters, or bytes that are not valid UTF-8), and a copied path must be the exact path "
    "(pasted into a shell, a newline would run a command)."
)
_NOT_OPENED = "Directory not opened: "


class _Cancelled(Exception):
    """Raised by the progress hook of a computation in a worker once it is cancelled (the
    application quits, or the screen waiting for it is closed)."""


def _count(number: int, singular: str, plural: str | None = None) -> str:
    return f"{number:,} {singular if number == 1 else plural or singular + 's'}"


def _duration(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 3600}:{whole // 60 % 60:02}:{whole % 60:02}"


def _passes(progress: Progress) -> str:
    """The pass of a computation reported by ``progress`` and the work done in it."""
    text = f"pass {progress.step}: {progress.entries:,}"
    return text + f" of {progress.total:,}" if progress.total else text


def _crop_start(text: Text, width: int) -> Text:
    """``text`` cropped to ``width`` cells by its beginning, ``…`` in its place (a path keeps
    its end: ``…/end/of/it``)."""
    if text.cell_len <= width:
        return text
    plain, used, start = text.plain, 0, len(text.plain)
    while start > 0 and used + get_character_cell_size(plain[start - 1]) <= width - 1:
        start -= 1
        used += get_character_cell_size(plain[start])
    return Text.assemble("…", text[start:])


def _crop_lines(text: Text, width: int) -> Text:
    """Each line of ``text`` cropped to ``width`` cells by its beginning (see
    :func:`_crop_start`)."""
    if "\n" not in text.plain:
        return _crop_start(text, width)
    lines = text.split("\n", allow_blank=True)
    return Text("\n").join(_crop_start(line, width) for line in lines)


def _slices[T](items: Sequence[T]) -> Callable[[int, int], Page[T]]:
    """The pages of ``items`` (a list small enough to be held: the roots, the findings)."""

    def fetch(offset: int, limit: int) -> Page[T]:
        return Page(tuple(items[offset : offset + limit]), offset, len(items))

    return fetch


# LISTS ########################################################################


@dataclass(frozen=True)
class Column:
    """A column of a :class:`PagedTable`."""

    label: str
    width: int | None = None
    """Its width (cells); ``None``: the width that the other columns leave (shared equally by
    such columns), its texts cropped by their beginning when too long (the paths), line by
    line."""
    right: bool = False
    """Whether its texts are aligned on the right (the figures)."""


type Cell = str | Text
"""A cell of a :class:`PagedTable`: a string, shown escaped by :func:`~pydfm.report.quote` (a
path), or a :class:`~rich.text.Text` shown as it is (already escaped where needed; its lines
are the lines of the row, when its rows have several)."""

_SCROLLBAR = 2
"""The cells of a vertical scrollbar, always left to it by the flexible column."""
_MIN_FLEXIBLE = 12
"""The narrowest flexible column."""


class PagedTable[T](DataTable[Text]):  # pylint: disable=too-many-instance-attributes
    """A list shown one page at a time (:data:`~pydfm.browse.PAGE` rows): the rows of a query
    ``fetch(offset, limit)``, each shown as the ``cells`` of the ``columns`` (on ``row_height``
    lines), ``describe`` giving the line under the list (the whole path of the row, its kind,
    its state), ``entry`` the entry of the analysis that a row names, if the rows name entries
    (the keys of an entry then apply to them), the row ``position`` highlighted first.

    Moving past the end or the beginning of the page loads the next or the previous one;
    Ctrl-Home and Ctrl-End load the first and the last page. The bottom border says which rows
    are shown ("rows 201–400 of 804,798")."""

    DEFAULT_CSS = """
    PagedTable {
        width: 1fr;
        border-bottom: solid $panel-lighten-2;
        border-subtitle-align: right;
        border-subtitle-color: $text-muted;
    }
    """

    class Moved(Message):
        """The highlighted row changed (the cursor moved, or a page was loaded)."""

        def __init__(self, table: "PagedTable[Any]") -> None:
            super().__init__()
            self.table = table

    def __init__(  # pylint: disable=too-many-arguments
        self,
        fetch: Callable[[int, int], Page[T]],
        columns: Sequence[Column],
        cells: Callable[[T], Sequence[Cell]],
        describe: Callable[[T], Text],
        *,
        entry: Callable[[T], int | None] | None = None,
        position: int = 0,
        page_size: int = PAGE,
        row_height: int = 1,
        id: str | None = None,  # pylint: disable=redefined-builtin
    ) -> None:
        super().__init__(cursor_type="row", id=id)
        self._fetch = fetch
        self._columns = tuple(columns)
        self._cells = cells
        self._describe = describe
        self._entry = entry
        self._start = position
        self.page_size = page_size
        self.row_height = row_height
        """The lines of each row."""
        self.page: Page[T] = Page((), 0, 0)
        """The page shown."""
        self._flexible = 0
        """The width of each flexible column of the rows shown."""

    def on_mount(self) -> None:
        """Show the page of the row highlighted first."""
        self.reload(self._start)

    @property
    def position(self) -> int:
        """The position of the highlighted row in the whole list."""
        return self.page.offset + self.cursor_row

    @property
    def names_entries(self) -> bool:
        """Whether its rows name entries of the analysis (see :meth:`entry`)."""
        return self._entry is not None

    def current(self) -> T | None:
        """The highlighted row (``None`` in an empty list)."""
        rows = self.page.rows
        return rows[self.cursor_row] if 0 <= self.cursor_row < len(rows) else None

    def entry(self) -> int | None:
        """The entry of the analysis that the highlighted row names, if any."""
        row = self.current()
        return None if row is None or self._entry is None else self._entry(row)

    def detail(self) -> Text:
        """The line under the list: the description of the highlighted row."""
        row = self.current()
        return Text() if row is None else self._describe(row)

    def set_columns(self, columns: Sequence[Column]) -> None:
        """Show the next pages with ``columns`` (other labels, other widths, or other columns:
        the ``cells`` of the rows must then match them)."""
        self._columns = tuple(columns)

    def reload(self, position: int = 0) -> None:
        """Show the list again from its query (after a change of it), from the page of the row
        ``position`` (kept within the list), highlighted."""
        size = self.page_size
        page = self._fetch(max(position, 0) // size * size, size)
        if not page.rows and page.offset and page.total:  # Past the end: its last row.
            position = page.total - 1
            page = self._fetch(position // size * size, size)
        self._show(page)
        self.move_cursor(row=min(max(position, 0), max(page.total - 1, 0)) - page.offset)
        self.post_message(self.Moved(self))

    def go(self, position: int) -> None:
        """Highlight the row ``position`` of the list (kept within it), loading its page when
        it is another one."""
        total = self.page.total
        if not total:
            return
        position = min(max(position, 0), total - 1)
        offset = position - position % self.page_size
        if offset != self.page.offset:
            self._show(self._fetch(offset, self.page_size))
        self.move_cursor(row=position - self.page.offset)
        self.post_message(self.Moved(self))

    def _show(self, page: Page[T]) -> None:
        self.page = page
        self._flexible = self._flexible_width()
        self.clear(columns=True)
        for column in self._columns:
            label = Text(column.label, justify="right" if column.right else "left")
            self.add_column(label, width=self._flexible if column.width is None else column.width)
        for row in page.rows:
            self.add_row(*self._row(row), height=self.row_height)
        if page.total:
            last = page.offset + len(page.rows)
            self.border_subtitle = Text(f"rows {page.offset + 1:,}–{last:,} of {page.total:,}")
        else:
            self.border_subtitle = Text("no rows")

    def _row(self, row: T) -> list[Text]:
        texts = []
        for column, cell in zip(self._columns, self._cells(row), strict=True):
            text = cell.copy() if isinstance(cell, Text) else Text(quote(cell))
            if column.width is None:
                text = _crop_lines(text, self._flexible)
            text.no_wrap, text.overflow = True, "ellipsis"
            text.justify = "right" if column.right else "left"
            texts.append(text)
        return texts

    def _flexible_width(self) -> int:
        """The width that the fixed columns leave to each flexible one (cells, padding of every
        column and a scrollbar aside)."""
        padding = 2 * self.cell_padding
        widths = [column.width for column in self._columns]
        flexible = widths.count(None)
        taken = sum(width + padding for width in widths if width is not None)
        left = self.size.width - _SCROLLBAR - taken - padding * flexible
        return max(left // max(flexible, 1), _MIN_FLEXIBLE)

    def on_resize(self, _: events.Resize) -> None:
        """Crop the flexible column again to its new width."""
        flexible = any(column.width is None for column in self._columns)
        if flexible and self._flexible_width() != self._flexible:
            row = self.cursor_row
            self._show(self.page)
            self.move_cursor(row=row)

    def watch_cursor_coordinate(
        self, old_coordinate: Coordinate, new_coordinate: Coordinate
    ) -> None:
        """Tell the screen that the highlighted row changed."""
        super().watch_cursor_coordinate(old_coordinate, new_coordinate)
        self.post_message(self.Moved(self))

    def _rows_shown(self) -> int:
        header = self.header_height if self.show_header else 0
        return max((self.scrollable_content_region.height - header) // self.row_height, 1)

    def action_cursor_down(self) -> None:
        self.go(self.position + 1)

    def action_cursor_up(self) -> None:
        self.go(self.position - 1)

    def action_page_down(self) -> None:
        self.go(self.position + self._rows_shown())

    def action_page_up(self) -> None:
        self.go(self.position - self._rows_shown())

    def action_scroll_top(self) -> None:
        """Ctrl-Home: the first page."""
        self.go(0)

    def action_scroll_bottom(self) -> None:
        """Ctrl-End: the last page."""
        self.go(self.page.total - 1)


class PathLine(Widget):
    """A path on one line, cropped by its beginning to the width of the line."""

    DEFAULT_CSS = """
    PathLine {
        height: 1;
    }
    """

    def __init__(self, *, id: str | None = None) -> None:  # pylint: disable=redefined-builtin
        super().__init__(id=id)
        self.path_text = Text()
        """The whole path."""

    def show(self, text: Text) -> None:
        """Show the path ``text``."""
        self.path_text = text
        self.refresh()

    def render(self) -> Text:
        return _crop_start(self.path_text, max(self.content_size.width, 1))


# ENTRIES ######################################################################

_STATE_FLAGS = {"incomplete": "!", "unverified": "?", "empty": "e", "ignored": "i"}

_FLAG_STYLES = {
    "=": "green",
    "*": "green",
    "R": "yellow",
    "!": "red",
    "?": "yellow",
    "e": "dim",
    "i": "dim",
    "U": "cyan",
    "u": "cyan",
}

_STATE_WORDS = {
    "incomplete": "contents not fully known (see the issues): the figures are those of the known "
    "part, and no copy can be claimed",
    "unverified": "some files never hashed (see the issues): its copies are only candidates with "
    "the same sizes and names",
    "empty": "only empty files and directories: never compared",
    "not-compared": "symbolic links and special files are only compared within their directory",
    "ignored": "ignored by the rules: analyzed as if deleted, never a copy",
}

_NOT_MOUNTED = "not mounted: the path of its scan"


def _loses_nothing(item: Item) -> bool:
    """Whether every content of ``item`` exists elsewhere (complete, verified, not empty, and
    not inside an atomic unit, whose entries have no content of their own)."""
    return item.state == "ok" and item.lost == 0 and not item.inside_unit


def _flags(item: Item) -> Text:
    """The flags of ``item``, each at its position (see ``_TREE_HELP``), colors repeating
    them."""
    flags = (
        "=" if item.copied else " ",
        "*" if _loses_nothing(item) else " ",
        "R" if item.redundant is not None else " ",
        _STATE_FLAGS.get(item.state, " "),
        "U" if item.unit else "u" if item.inside_unit else " ",
    )
    return Text.assemble(*((flag, _FLAG_STYLES.get(flag, "")) for flag in flags))


def _dup(item: Item) -> str:
    """The share of the bytes compared of ``item`` that have a copy, as a percentage rounded
    down (100% only when all of them have one); nothing without bytes compared."""
    compared = item.size - item.ignored_bytes
    if compared <= 0:
        return ""
    return f"{max(compared - item.unknown - item.unique, 0) * 100 // compared}%"


def _name(item: Item) -> Text:
    """The name of ``item``: ``/`` after a directory, `` -> target`` after a symbolic link, its
    status when it is not OK."""
    name = quote(item.name)
    if item.kind == "directory" and not name.endswith("/"):
        name += "/"
    text = Text(name)
    if item.target is not None:
        text.append(f" -> {quote(item.target)}")
    if item.status != "ok":
        text.append(f" ({item.status})", style="red")
    return text


def _item_cells(item: Item) -> tuple[Cell, ...]:
    return (
        format_size(item.size),
        format_size(item.unique),
        format_size(item.freed),
        _dup(item),
        _flags(item),
        _name(item),
    )


def _path(browser: Browser, entry: int, kind: str) -> str:
    """The path of the entry ``entry``, escaped, ``/`` after a directory."""
    path = quote(browser.path(entry))
    return path + "/" if kind == "directory" and not path.endswith("/") else path


def _state_words(item: Item) -> str:
    """What is known of the contents of ``item``, in words."""
    if item.state != "ok":
        words = _STATE_WORDS[item.state]
    elif item.inside_unit:
        words = "inside an atomic unit: no content of its own (the unit is one)"
    elif item.copied:
        words = "an exact copy exists elsewhere"
    elif item.lost == 0 and item.kind == "file":  # Only other links of its inode.
        words = "the same data elsewhere (a hard link): deleting it loses nothing"
    elif item.lost == 0:
        words = "every content exists elsewhere: deleting it loses nothing as of the scans"
    elif item.kind == "file":
        words = "found nowhere else"
    else:
        words = f"{_count(item.lost, 'content')} found nowhere else, {format_size(item.unique)}"
    return words


def _item_words(item: Item) -> list[str]:
    """The kind, status, size, state and flags of ``item``, in words."""
    words = [item.kind if item.target is None else f"symlink -> {quote(item.target)}"]
    if item.status != "ok":
        words.append(f"{item.status}: {quote(item.detail)}" if item.detail else item.status)
    if item.kind == "directory":
        words.append(f"{format_size(item.size)} in {_count(item.files, 'file')}")
    elif item.kind == "file":
        words.append(format_size(item.size))
    words.append(_state_words(item))
    if item.redundant is not None:
        words.append("a redundant directory of the report (each judged alone)")
    if item.unit:
        words.append("an atomic unit (one content, compared whole)")
    if item.ignored and item.state != "ignored":
        ignored = _count(item.ignored, "ignored entry", "ignored entries")
        words.append(f"holds {ignored} of {format_size(item.ignored_bytes)}")
    if not item.mounted:
        words.append(_NOT_MOUNTED)
    return words


def _item_detail(browser: Browser, item: Item) -> Text:
    """The line describing ``item``: its whole path and its words."""
    return Text(f"{_path(browser, item.entry, item.kind)}: {'; '.join(_item_words(item))}")


def _figures(item: Item) -> str:
    """The figures of the directory ``item`` (the header of the tree)."""
    text = f"Size {format_size(item.size)} in {_count(item.files, 'file')}"
    text += f" · Unique {format_size(item.unique)} ({_count(item.lost, 'content')})"
    text += f" · Freed {format_size(item.freed)}"
    text += f" · Dup {dup}" if (dup := _dup(item)) else ""
    text += f" · {format_size(item.unknown)} not known" if item.unknown else ""
    if item.ignored:
        ignored = _count(item.ignored, "ignored entry", "ignored entries")
        text += f" · {ignored} of {format_size(item.ignored_bytes)}"
    return text


def _copy_cells(copy: Copy) -> tuple[Cell, ...]:
    return (
        copy.path,
        "linked" if copy.same_data else "copy",
        "differ" if copy.names_differ else "same",
        "yes" if copy.mounted else "no",
    )


def _copy_detail(copy: Copy, kind: str) -> Text:
    """The line describing ``copy``, a copy of an entry of the kind ``kind``."""
    if copy.same_data:
        link = "a hard-linked copy" if kind == "directory" else "a hard link"
        words = [f"the same data ({link}): deleting one of them frees nothing"]
    else:
        words = ["an independent copy"]
    words.append("names differ" if copy.names_differ else "names identical")
    if not copy.mounted:
        words.append(_NOT_MOUNTED)
    return Text(f"{quote(copy.path)}: {', '.join(words)}")


# THE APPLICATION ##############################################################


def _app(node: Widget) -> "TuiApp":
    app = node.app
    assert isinstance(app, TuiApp)
    return app


class _TitleLine(Widget):
    """The title of a view: pydfm, its version and the name of the view ``name``, then the
    directory marked for a diff, if any (cropped by its beginning)."""

    def __init__(self, name: str) -> None:
        super().__init__(id="title")
        self.view_name = name

    def render(self) -> Text:
        app = _app(self)
        text = Text(f"pydfm {__version__} · {self.view_name}")
        if app.mark is not None and app.browser is not None:
            text.append(" · marked: ")
            path = Text(_path(app.browser, app.mark, "directory"))
            text.append_text(_crop_start(path, max(self.content_size.width - text.cell_len, 1)))
        return text


class LoadingScreen(Screen[None]):
    """The progress of the load: its phase, the work done (a bar when its total is known) and
    the time elapsed."""

    def compose(self) -> ComposeResult:
        app = _app(self)
        selection = "the whole catalog"
        if app.paths is not None:
            selection = ", ".join(quote(path) for path in app.paths)
        yield Static(Text(f"pydfm {__version__} · loading the analysis"), id="title")
        with Vertical(id="loading"):
            yield Static(Text(f"Catalog: {quote(app.catalog)}"))
            yield Static(Text(f"Selection: {selection}"))
            yield Static(id="phase")
            yield ProgressBar(id="bar", show_eta=False)
            yield Static(id="elapsed")
        yield Footer()

    def on_mount(self) -> None:
        """Show the progress ten times a second."""
        self.show_progress()
        self.set_interval(0.1, self.show_progress)

    def show_progress(self) -> None:
        """Show the last report of the load."""
        app = _app(self)
        progress = app.progress
        progress_bar = self.query_one("#bar", ProgressBar)
        if progress is None:
            phase = "Opening the catalog"
        else:
            phase = _PHASES.get(progress.phase, progress.phase)
            if progress.phase == "load":
                phase += f": {_count(progress.entries, 'entry', 'entries')}"
            else:
                phase += f", {_passes(progress)}"
        progress_bar.display = progress is not None and progress.total > 0
        if progress is not None and progress.total:
            progress_bar.update(total=progress.total, progress=progress.entries)
        self.query_one("#phase", Static).update(Text(phase))
        elapsed = _duration(time.monotonic() - app.started)
        self.query_one("#elapsed", Static).update(Text(f"Elapsed: {elapsed}"))


_ENTRY_ACTIONS = frozenset(
    {"show_in_tree", "where", "group", "copy_path", "open_directory", "mark", "diff"}
)
"""The actions of the keys of an entry (on a row naming one)."""

_DIFF_KEYS = (
    "m marks this directory for a diff, d shows what differs between the marked directory and "
    "this one, M clears the mark"
)


class _View(Screen[None]):
    """A view, or a screen pushed on one: its title (with the directory marked for a diff),
    its body (replaced by a notice while the terminal is too small), the line describing the
    highlighted row of the list focused (or the field focused), and the keys; on a row naming
    an entry, Enter opens it (a directory in the tree, anything else in "where else is
    this?"), and the keys of an entry apply to it."""

    NAME: ClassVar[str] = ""
    SCROLLS: ClassVar[bool] = True
    """Whether its body scrolls (several lists), or its lists fill it (one list, of ``height:
    1fr``)."""
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("t", "show_in_tree", "Tree"),
        Binding("w", "where", "Where"),
        Binding("g", "group", "Group"),
        Binding("c", "copy_path", "Copy"),
        Binding("o", "open_directory", "Open", show=False),
        Binding("m", "mark", "Diff", key_display="m d", tooltip=_DIFF_KEYS),
        Binding("d", "diff", "Diff with the mark", show=False, system=True),
        Binding("M", "clear_mark", "Clear the mark", show=False, system=True),
    ]

    @property
    def browser(self) -> Browser:
        """The browser of the analysis shown."""
        browser = _app(self).browser
        assert browser is not None
        return browser

    def compose(self) -> ComposeResult:
        yield _TitleLine(self.NAME)
        view = VerticalScroll(id="view", can_focus=False) if self.SCROLLS else Vertical(id="view")
        with view:
            yield from self.compose_view()
        yield Static(Text(TOO_SMALL), id="too-small")
        yield Static(id="detail")
        footer = Footer()
        footer.compact = True
        yield footer

    def compose_view(self) -> ComposeResult:
        """The widgets of the view."""
        raise NotImplementedError

    def on_screen_resume(self, _: events.ScreenResume) -> None:
        """Show the directory marked for a diff (it may have changed meanwhile)."""
        self.query_one("#title", _TitleLine).refresh()

    @on(PagedTable.Moved)
    def _moved(self, event: PagedTable.Moved) -> None:
        if event.table is self.focused:
            self._show_detail()

    def on_descendant_focus(self, _: events.DescendantFocus) -> None:
        """Describe the highlighted row of the list focused."""
        self._show_detail()

    def _show_detail(self) -> None:
        focused = self.focused
        detail = focused.detail() if isinstance(focused, PagedTable) else self.field_detail()
        self.query_one("#detail", Static).update(detail)

    def field_detail(self) -> Text:
        """The line describing the field focused (none here)."""
        return Text()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """The keys of an entry on a list naming entries only."""
        if action in _ENTRY_ACTIONS:
            focused = self.focused
            return isinstance(focused, PagedTable) and focused.names_entries
        return True

    def _named(self, table: PagedTable[Any] | None = None) -> int | None:
        """The entry named by the highlighted row of ``table`` (else of the list focused), if
        any (else a notice)."""
        if table is None:
            focused = self.focused
            table = focused if isinstance(focused, PagedTable) else None
        entry = None if table is None else table.entry()
        if entry is None:
            self.notify(_NO_ENTRY, severity="warning")
        return entry

    async def action_show_in_tree(self) -> None:
        """``t``: show the entry of the row in the tree."""
        if (entry := self._named()) is not None:
            await _app(self).show_in_tree(entry)

    def action_where(self) -> None:
        """``w``: where else is the entry of the row?"""
        if (entry := self._named()) is not None:
            _app(self).push_screen(WhereScreen(entry))

    def action_group(self) -> None:
        """``g``: the group of the entry of the row (or of the duplicated directory holding
        it)."""
        if (entry := self._named()) is not None:
            _app(self).show_group(entry)

    def action_copy_path(self) -> None:
        """``c``: copy the path of the entry of the row."""
        if (entry := self._named()) is not None:
            _app(self).copy_path(entry)

    def action_open_directory(self) -> None:
        """``o``: open the directory of the entry of the row in the file manager."""
        if (entry := self._named()) is not None:
            _app(self).open_directory(entry)

    def action_mark(self) -> None:
        """``m``: mark the directory of the row for a diff."""
        if (entry := self._named()) is not None:
            _app(self).mark_directory(entry)

    def action_diff(self) -> None:
        """``d``: what differs between the marked directory and the directory of the row."""
        if (entry := self._named()) is not None:
            _app(self).diff_with_mark(entry)

    def action_clear_mark(self) -> None:
        """``M``: clear the mark."""
        _app(self).clear_mark()

    @on(DataTable.RowSelected)
    async def _selected(self, event: DataTable.RowSelected) -> None:
        table = event.data_table
        if isinstance(table, PagedTable):
            await self.open_row(table)

    async def open_row(self, table: PagedTable[Any]) -> None:
        """Enter on a row of ``table``: open the entry that it names, if any (see
        :meth:`TuiApp.open_entry`)."""
        if table.names_entries and (entry := self._named(table)) is not None:
            await _app(self).open_entry(entry)


@dataclass(frozen=True)
class _Finding:
    """A row of the findings of the overview."""

    name: Text
    count: int
    bytes: int | None
    note: str
    detail: str
    view: str | None = None
    """The view that Enter opens: a section of the groups (:data:`~pydfm.browse.SECTIONS`),
    ``redundant``, or none (then ``notice`` says where to look)."""
    notice: str = ""


_SECTIONS = {
    "directories": ("Duplicated directories", "recoverable, up to"),
    "files": ("Duplicated files", "recoverable, up to"),
    "inside": ("Duplicates inside duplicates", "recoverable, up to"),
    "unverified": ("Candidates, not verified", "if copies, up to"),
    "hard-links": ("Hard links", "nothing to recover"),
}

_SECTION_DETAILS = {
    "directories": "{} of duplicated directories, up to {} recoverable by keeping one copy of "
    "each.",
    "files": "{} of duplicated files, up to {} recoverable by keeping one copy of each.",
    "inside": "{} of duplicates inside duplicated directories, up to {} recoverable.",
    "unverified": "{} of candidates, not verified (the same sizes and names, never hashed: see "
    "the issues), up to {} recoverable if they are copies.",
    "hard-links": "{} of hard links: the same data under several paths, nothing to recover "
    "({} in all).",
}


def _findings(browser: Browser) -> list[_Finding]:
    """The findings of the overview: the sections of the groups, the redundant directories,
    the empty items and the entries ignored by each rule."""
    analysis = browser.analysis
    findings = []
    for section in browser.sections():
        name, note = _SECTIONS[section.name]
        noun = ("set", "sets") if section.name == "hard-links" else ("group", "groups")
        detail = _SECTION_DETAILS[section.name].format(
            _count(section.count, *noun), format_size(section.bytes)
        )
        findings.append(
            _Finding(Text(name), section.count, section.bytes, note, detail, section.name)
        )
    findings.append(_redundant_finding(analysis))
    stats = analysis.stats
    empty_files = _count(stats.empty_files, "empty file")
    empty_dirs = _count(stats.empty_directories, "empty directory", "empty directories")
    detail = f"{empty_files} and {empty_dirs} (or holding only empty items), not reported as "
    detail += "duplicates."
    empty = stats.empty_files + stats.empty_directories
    findings.append(
        _Finding(Text("Empty items"), empty, None, "not duplicates", detail, notice=_EMPTY_ITEMS)
    )
    findings.extend(map(_ignored_finding, analysis.ignored_totals))
    return findings


_EMPTY_ITEMS = "Empty items are only counted, never compared: the tree flags them with e."
_IGNORED_ENTRIES = (
    "Ignored entries are analyzed as if deleted: the tree flags them with i, and the overview "
    "lists the directories holding the most."
)


def _ignored_finding(total: IgnoredTotal) -> _Finding:
    rule = CACHE_TAGS_TEXT if total.pattern is None else repr(total.pattern)
    what = f"{_count(total.entries, 'entry', 'entries')} of {format_size(total.bytes)}"
    detail = f"Ignored by {rule}: {what} (the top-most entries matching it, with what they "
    detail += "hold), analyzed as if deleted: never compared, never a copy."
    label = Text(f"Ignored: {rule}")
    return _Finding(
        label, total.entries, total.bytes, "as if deleted", detail, notice=_IGNORED_ENTRIES
    )


def _redundant_finding(analysis: Analysis) -> _Finding:
    redundant = analysis.redundant
    fully = sum(item.fully for item in redundant)
    freed = sum(item.freed for item in redundant)
    detail = (
        f"{_count(len(redundant), 'directory', 'directories')} whose contents all ({fully:,}) "
        f"or almost all ({len(redundant) - fully:,}, at least {int(ALMOST_REDUNDANT * 100)}% of "
        f"their bytes) exist elsewhere, without being exact copies: {format_size(freed)} freed "
        "in all, each one judged alone (deleting several of them can lose data, as their copies "
        "may be in each other)."
    )
    name = Text("Redundant directories")
    return _Finding(name, len(redundant), freed, "freed, each alone", detail, "redundant")


def _issue_kinds(browser: Browser) -> str:
    """The issues by kind, as text."""
    kinds = browser.issue_kinds()
    if not kinds:
        return "Issues: none."
    text = "Issues: " + ", ".join(f"{count:,} {kind}" for kind, count in kinds) + "."
    if browser.analysis.partial:
        text += " Partial analysis: the directories holding errors are never duplicates."
    return text


class OverviewScreen(_View):
    """The overview: the roots, the head of the report, the findings, the directories holding
    the most ignored entries, the issues by kind, then all of them. Enter opens a root, or a
    directory holding ignored entries, in the tree, a finding in its view (a section of the
    groups, the redundant directories), and shows the entry of an issue in the tree."""

    NAME = "overview"

    def compose_view(self) -> ComposeResult:
        browser = self.browser
        analysis = browser.analysis
        yield Static(Text("Roots"), classes="heading")
        yield PagedTable(
            _slices(analysis.roots),
            [Column("Path"), Column("Notes", 40)],
            self._root_cells,
            self._root_detail,
            entry=self._root_entry,
            id="roots",
        )
        yield Static(Text("\n".join(summary_lines(analysis))), id="summary")
        yield Static(Text("Findings"), classes="heading")
        yield PagedTable(
            _slices(_findings(browser)),
            [
                Column("Finding"),
                Column("Count", 9, right=True),
                Column("Bytes", 10, right=True),
                Column("", 18),
            ],
            _finding_cells,
            lambda finding: Text(finding.detail),
            id="findings",
        )
        if analysis.ignored_directories:
            yield Static(Text("Directories holding the most ignored entries"), classes="heading")
            yield PagedTable(
                _slices(analysis.ignored_directories),
                [Column("Path"), Column("Entries", 9, right=True), Column("Bytes", 10, right=True)],
                lambda item: (item.path, f"{item.entries:,}", format_size(item.bytes)),
                _ignored_detail,
                entry=lambda item: item.entry,
                id="ignored",
            )
        yield Static(Text(_issue_kinds(browser)), classes="heading", id="issue-kinds")
        yield PagedTable(
            lambda offset, limit: browser.issues(offset=offset, limit=limit),
            [Column("Kind", 14), Column("Path"), Column("Detail", 24)],
            lambda issue: (issue.kind, issue.path, issue.detail),
            _issue_detail,
            entry=lambda issue: browser.entry_of(issue.path),
            id="issues",
        )

    def _root_cells(self, root: Root) -> tuple[Cell, ...]:
        notes = root_notes(root, self.browser.analysis.rules)
        return (root.real_path, Text(", ".join(notes)))

    def _root_detail(self, root: Root) -> Text:
        notes = root_notes(root, self.browser.analysis.rules)
        return Text(f"{quote(root.real_path)}: root, {', '.join(notes) or 'scanned'}")

    def _root_entry(self, root: Root) -> int | None:
        """The entry of ``root``: its own, that of the root it is inside of, or that of the
        same directory scanned (none when it was not scanned)."""
        if root.node is not None:
            return root.node
        if root.status == "inside":
            return self.browser.entry_of(root.real_path)
        if root.status == "same-directory" and root.other is not None:
            return self.browser.entry_of(root.other)
        return None

    async def open_row(self, table: PagedTable[Any]) -> None:
        """Enter: a finding opened in its view, the entry of an issue shown in the tree, the
        other entries opened."""
        if table.id == "findings":
            finding = table.current()
            if not isinstance(finding, _Finding):
                return
            if finding.view == "redundant":
                await _app(self).show_redundant()
            elif finding.view is not None:
                await _app(self).show_groups(finding.view)
            else:
                self.notify(finding.notice)
        elif table.id != "issues":
            await super().open_row(table)
        elif (entry := self._named(table)) is not None:
            await _app(self).show_in_tree(entry)


def _finding_cells(finding: _Finding) -> tuple[Cell, ...]:
    size = "" if finding.bytes is None else format_size(finding.bytes)
    return (finding.name, f"{finding.count:,}", size, finding.note)


def _ignored_detail(item: IgnoredDirectory) -> Text:
    entries = _count(item.entries, "ignored entry", "ignored entries")
    return Text(f"{quote(item.path)}: holds {entries} of {format_size(item.bytes)}")


def _issue_detail(issue: Issue) -> Text:
    return Text(f"{issue.kind}: {quote(issue.path)}: {quote(issue.detail)}")


_TREE_COLUMNS = (
    Column("Size", 10, right=True),
    Column("Unique", 10, right=True),
    Column("Freed", 10, right=True),
    Column("Dup", 4, right=True),
    Column("Flags", 5),
    Column("Name"),
)

_ORDER_COLUMNS = {"size": 0, "unique": 1, "freed": 2, "dup": 3, "name": 5}
"""The column of each order (:data:`~pydfm.browse.ORDERS`), whose label is marked."""

_TREE_HELP = """\
**Size**: the bytes of its regular files (hard links once per path). **Unique**: the bytes \
found nowhere else, which deleting it loses. **Freed**: the bytes that deleting it frees. \
**Dup**: the share of its bytes compared that have a copy.

**Flags**: `=` an exact copy exists elsewhere; `*` every content exists elsewhere (deleting it \
loses nothing as of the scans); `R` a redundant directory of the report; `!` incomplete (the \
figures are those of the known part); `?` unverified (files never hashed); `e` only empty \
items; `i` ignored by the rules; `U` an atomic unit; `u` inside one.
"""


class _TreeTable(PagedTable[Item]):  # pylint: disable=too-many-ancestors
    """The rows of the tree (its help: the columns and the flags)."""

    HELP = _TREE_HELP


class TreeScreen(_View):
    """The tree, in the manner of ``ncdu``: the children of the directory ``directory`` (above
    the roots: the roots, ``None``), with their figures and flags, by decreasing size, unique,
    freed or dup bytes, or by name; the entry ``highlight`` highlighted first (else the first
    row). Above them: the path and the figures of the directory, and the order."""

    NAME = "tree"
    SCROLLS = False
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("right", "into", "Into", show=False, priority=True),
        Binding("left,backspace", "up", "Up", priority=True),
        Binding("s", "next_order", "Order"),
    ]

    def __init__(self, directory: int | None, highlight: int | None = None) -> None:
        super().__init__()
        self.directory = directory
        """The directory shown (``None``: above the roots)."""
        self.order = ORDERS[0]
        """The order of its rows (:data:`~pydfm.browse.ORDERS`)."""
        self._highlight = highlight

    def compose_view(self) -> ComposeResult:
        yield PathLine(id="tree-path")
        yield Static(id="tree-figures")
        yield _TreeTable(
            self._fetch,
            self._columns(),
            _item_cells,
            lambda item: _item_detail(self.browser, item),
            entry=lambda item: item.entry,
            position=self._position(self._highlight),
            id="tree",
        )

    def on_mount(self) -> None:
        """Show the directory and its figures."""
        self._show_header()

    def _table(self) -> PagedTable[Item]:
        return self.query_one("#tree", _TreeTable)

    def _fetch(self, offset: int, limit: int) -> Page[Item]:
        if self.directory is None:
            roots = self.browser.roots(order=self.order)
            return Page(roots[offset : offset + limit], offset, len(roots))
        return self.browser.children(
            self.directory, order=self.order, offset=offset, limit=limit
        ).page

    def _columns(self) -> list[Column]:
        """The columns, the label of the order marked."""
        columns = list(_TREE_COLUMNS)
        number = _ORDER_COLUMNS[self.order]
        mark = "▲" if self.order == "name" else "▼"
        columns[number] = dataclasses.replace(columns[number], label=columns[number].label + mark)
        return columns

    def _position(self, entry: int | None) -> int:
        """The position of the row of the entry ``entry`` (the first row: ``None``)."""
        return 0 if entry is None else self.browser.position(entry, order=self.order)

    def _show_header(self) -> None:
        browser = self.browser
        if self.directory is None:
            roots = browser.roots()
            path = Text("The roots of the selection")
            size, files = sum(root.size for root in roots), sum(root.files for root in roots)
            figures = f"{_count(len(roots), 'root')}: Size {format_size(size)} in "
            figures += _count(files, "file")
        else:
            path = Text(_path(browser, self.directory, "directory"))
            figures = _figures(browser.item(self.directory))
        self.query_one("#tree-path", PathLine).show(path)
        self.query_one("#tree-figures", Static).update(Text(f"{figures} · by {self.order}"))

    def go_to(self, directory: int | None, highlight: int | None = None) -> None:
        """Show the children of the directory ``directory`` (``None``: the roots), the row of
        the entry ``highlight`` highlighted (else the first one)."""
        self.directory = directory
        self._table().reload(self._position(highlight))
        self._show_header()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """No ``t`` here: the rows are in the tree already."""
        return action != "show_in_tree" and super().check_action(action, parameters)

    def action_into(self) -> None:
        """Right: into the directory highlighted."""
        item = self._table().current()
        if item is not None and item.kind == "directory":
            self.go_to(item.entry)

    def action_up(self) -> None:
        """Left, Backspace: up to the parent directory, the row of this one highlighted."""
        if self.directory is not None:
            parents = self.browser.parents(self.directory)
            self.go_to(parents[-1] if parents else None, self.directory)

    def action_next_order(self) -> None:
        """``s``: the next order, the same row highlighted."""
        table = self._table()
        entry = table.entry()
        self.order = ORDERS[(ORDERS.index(self.order) + 1) % len(ORDERS)]
        table.set_columns(self._columns())
        table.reload(self._position(entry))
        self._show_header()


class WhereScreen(_View):
    """Where else is the entry ``entry``? Its path, kind, state, size and files, then every
    copy of its contents in the selection (paged), with the files elsewhere never hashed of its
    sizes, counted in a worker (closing the screen cancels it)."""

    NAME = "where else?"
    SCROLLS = False
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "app.close", "Back")]

    def __init__(self, entry: int) -> None:
        super().__init__()
        self.entry = entry
        self.where: Where | None = None
        """The answer, once the files never hashed of its sizes are counted."""
        self._progress: Progress | None = None
        self._cancelled = threading.Event()
        self._timer: Timer | None = None

    def compose_view(self) -> ComposeResult:
        browser = self.browser
        item = browser.item(self.entry)
        app = _app(self)
        scope = "the whole catalog"
        if app.paths is not None:
            scope = ", ".join(quote(path) for path in app.paths)
        lines = [
            _path(browser, self.entry, item.kind),
            "; ".join(_item_words(item)),
            f"Searched in the selection: {scope}.",
        ]
        yield Static(Text("\n".join(lines)), id="where-entry")
        yield Static(id="where-count")
        yield PagedTable(
            lambda offset, limit: browser.copies(self.entry, offset=offset, limit=limit),
            [Column("Copy"), Column("Data", 6), Column("Names", 6), Column("Mounted", 7)],
            _copy_cells,
            lambda copy: _copy_detail(copy, item.kind),
            entry=lambda copy: copy.entry,
            id="copies",
        )

    def on_mount(self) -> None:
        """Count the files never hashed of its sizes (in a worker), if some are not."""
        browser = self.browser
        state = browser.item(self.entry).state
        if browser.analysis.classes.unresolved and state in ("ok", "unverified"):
            self.run_worker(self._count_unhashed, name=_WHERE, thread=True, exit_on_error=False)
            self._timer = self.set_interval(0.1, self._show_count)
        else:
            self.where = browser.where(self.entry, limit=0)  # Nothing to count.
        self._show_count()

    def on_unmount(self) -> None:
        """Cancel the count (the worker ends at its next progress report)."""
        self._cancelled.set()

    def _count_unhashed(self) -> Where:
        hooks = _app(self).hooks(self._cancelled, self._report)
        return self.browser.where(self.entry, limit=0, hooks=hooks)

    def _report(self, progress: Progress) -> None:
        self._progress = progress

    def _show_count(self) -> None:
        if self.where is None:
            progress = self._progress
            done = "" if progress is None else f": {progress.entries:,} of {progress.total:,}"
            text = f"Counting the files never hashed of its sizes elsewhere{done}…"
        elif self.where.unverified:
            files = _count(self.where.unverified, "file")
            text = f"+ {files} elsewhere of the same sizes, never hashed (see the issues): more "
            text += "copies are possible."
        else:
            text = ""
        line = self.query_one("#where-count", Static)
        line.update(Text(text))
        line.display = bool(text)

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        """Show the count once done, or end the application after an error."""
        worker = event.worker
        if worker.name != _WHERE:
            return
        if event.state == WorkerState.SUCCESS:
            assert isinstance(worker.result, Where)
            self.where = worker.result
            if self._timer is not None:
                self._timer.stop()
            self._show_count()
        elif event.state == WorkerState.ERROR and not isinstance(worker.error, _Cancelled):
            _app(self).fail(worker.error)


# FILTERED VIEWS ###############################################################


class _Fields(_View):  # pylint: disable=abstract-method
    """A screen of lists with fields: Tab and Shift-Tab move between the fields and the lists,
    Escape leaves a field for the main list; the line under the lists describes the field
    focused."""

    SCROLLS = False
    LIST: ClassVar[str] = ""
    """The id of its main list."""
    FIELDS: ClassVar[dict[str, str]] = {}
    """The line describing each field, by id."""
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "leave_field", "Leave field"),
    ]

    def table(self) -> PagedTable[Any]:
        """The main list of the screen."""
        return self.query_one(f"#{self.LIST}", PagedTable)

    def field_detail(self) -> Text:
        """The line describing the field focused (or the one holding the widget focused, the
        options of a choice)."""
        node = self.focused
        while node is not None and node is not self:
            if node.id in self.FIELDS:
                return Text(self.FIELDS[node.id])
            node = node.parent if isinstance(node.parent, Widget) else None
        return Text()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Escape leaves a field only in a field (elsewhere, it closes the keys, or the
        screen)."""
        if action == "leave_field":
            focused = self.focused
            return focused is not None and not isinstance(focused, PagedTable)
        return super().check_action(action, parameters)

    def action_leave_field(self) -> None:
        """Escape: leave the field focused for the main list."""
        self.table().focus()


class _Filtered(_Fields):  # pylint: disable=abstract-method
    """A view of one list with fields above it, among which "under the directory of the
    tree" (the checkbox ``#under``: the rows at or below the directory that the tree view
    shows, followed when it changes)."""

    def __init__(self) -> None:
        super().__init__()
        self.under: int | None = None
        """The directory whose rows are listed (none: every row)."""
        self.filtered = False
        """Whether the rows are those under the directory of the tree."""

    def compose_under(self) -> ComposeResult:
        """The field "under the directory of the tree"."""
        yield Checkbox("Under the directory of the tree", id="under")

    def compose_list(self, table: PagedTable[Any]) -> ComposeResult:
        """The line naming the directory of the filter, then the list ``table``."""
        yield PathLine(id="under-path")
        yield table

    def on_mount(self) -> None:
        """Hide the line of the directory (no filter yet)."""
        self.query_one("#under-path", PathLine).display = False

    @on(Checkbox.Changed, "#under")
    def _under_changed(self, event: Checkbox.Changed) -> None:
        self.filtered = event.value
        self._follow_tree(force=True)

    def on_screen_resume(self, _: events.ScreenResume) -> None:
        """List again the rows under the directory of the tree, if it changed meanwhile."""
        self._follow_tree()

    def _follow_tree(self, *, force: bool = False) -> None:
        under = _app(self).tree_directory() if self.filtered else None
        if under == self.under and not force:
            return
        self.under = under
        line = self.query_one("#under-path", PathLine)
        line.display = self.filtered
        if under is None:
            line.show(Text("Under the roots of the selection: every row"))
        else:
            line.show(Text(f"Under {_path(self.browser, under, 'directory')}"))
        self.table().reload()


# GROUPS #######################################################################

_GROUP_COLUMNS = (
    Column("Recoverable", 11, right=True),
    Column("Size", 10, right=True),
    Column("Copies", 9, right=True),
    Column("Files", 7, right=True),
    Column("Names", 6),
    Column("First copy"),
)

_LINKS_COLUMNS = (
    Column("Size", 10, right=True),
    Column("Paths", 7, right=True),
    Column("First path"),
)

_GROUPS_HELP = """\
**Recoverable**: the bytes freed by keeping one copy (up to: each group is judged alone). \
**Size**: the bytes of one copy. **Copies**: the copies listed, + those implied inside the \
copies of duplicated parent directories. **Files**: the files of each copy of a directory. \
**Names**: whether the names of the copies (of their entries, recursively, for directories) \
are the same or differ.

**Hard links**: the same data under several paths, nothing to recover; **Paths** counts them.
"""

_SECTION_FIELD = (
    "The section of the groups, as in the report ([ and ] change it too): the duplicated "
    "directories, the duplicated files, the duplicates inside duplicated directories, the "
    "candidates not verified, the hard links."
)
_NAMES_FIELD = (
    "The groups whose copies have identical names, or names that differ (for directories: the "
    "names of their entries, recursively); every set of hard links is listed."
)
_MIN_SIZE_FIELD = (
    "The minimum size of one copy, e.g. 1000, 4 KiB, 1.5G or 2 MB (empty: any size): Enter "
    "applies it, Escape returns to the list."
)
_UNDER_GROUPS_FIELD = (
    "Only the groups with a copy at or below the directory shown in the tree (Enter or Space "
    "toggles it)."
)
_INVALID_SIZE = "Invalid minimum size: give e.g. 1000, 4 KiB, 1.5G or 2 MB (empty: any size)."


def _section_of(group: Group) -> str:
    """The section of ``group`` (:data:`~pydfm.browse.SECTIONS`, as in the report)."""
    if not group.verified:
        return "unverified"
    if group.inside_duplicate:
        return "inside"
    return "directories" if group.kind == "directory" else "files"


def _group_words(group: Group) -> list[str]:
    """The copies, size, names and implied copies of ``group``, and what keeping one copy
    would recover, in words."""
    copies = f"{_count(len(group.members), 'copy', 'copies')} of {format_size(group.size)}"
    if group.kind == "directory":
        copies += f" ({_count(group.files, 'file')} each)"
    names = "names differ" if group.names_differ else "names identical"
    if any(member.ignored for member in group.members):
        names = f"identical except ignored entries, {names}"
    words = [copies, names]
    if group.implied_copies:
        implied = _count(group.implied_copies, "more copy", "more copies")
        words.append(f"+ {implied} inside the copies of duplicated parent directories")
    if group.verified:
        words.append(f"up to {format_size(group.recoverable)} recoverable by keeping one copy")
    else:
        words.append(
            "candidates, not verified: the same sizes and names, never hashed (see the issues)"
        )
    return words


def _no_group(item: Item) -> str:
    """Why the entry ``item`` has no group, nor any directory holding it (a notification:
    no path)."""
    if item.state not in ("ok", "unverified"):
        return f"No group: {_STATE_WORDS[item.state]}."
    if item.copied:
        return (
            "No group listed for it nor for a directory holding it: smaller than the minimum "
            "size, or only inside atomic units."
        )
    if item.state == "unverified":
        return (
            "No group listed for it nor for a directory holding it (some of its files were never "
            "hashed): where else (w) lists its candidates."
        )
    return "No group: no independent copy of it exists in the selection (where else: w)."


def _links_words(links: HardLinks) -> str:
    """The set of hard links ``links``, in words."""
    what = "hard-linked copies of a directory" if links.kind == "directory" else "hard links"
    return (
        f"{len(links.paths):,} {what} of {format_size(links.size)}: the same data under several "
        "paths, nothing to recover by deleting one of them"
    )


class _GroupsTable(PagedTable[int]):  # pylint: disable=too-many-ancestors
    """The rows of the groups (its help: the columns)."""

    HELP = _GROUPS_HELP


class GroupsScreen(_Filtered):  # pylint: disable=too-many-ancestors
    """The duplicate groups of a section (:data:`~pydfm.browse.SECTIONS`), in the order of the
    report, filtered by the minimum size of a copy, by their names and by the directory of the
    tree: fields above the list; ``[`` and ``]`` change the section; Enter opens a group (its
    members), or a set of hard links (its paths)."""

    NAME = "groups"
    LIST = "groups"
    AUTO_FOCUS = "#groups"
    FIELDS = {
        "section": _SECTION_FIELD,
        "names": _NAMES_FIELD,
        "min-size": _MIN_SIZE_FIELD,
        "under": _UNDER_GROUPS_FIELD,
    }
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(
            "right_square_bracket",
            "section(1)",
            "Section",
            key_display="[ ]",
            tooltip="[ the previous one, ] the next one",
        ),
        Binding("left_square_bracket", "section(-1)", "Previous section", show=False, system=True),
    ]

    def __init__(self, section: str = SECTIONS[0]) -> None:
        super().__init__()
        self.section = section
        """The section listed."""
        self.min_size = 0
        """The minimum size of a copy listed."""
        self.names = NAMES[0]
        """The names of the groups listed (:data:`~pydfm.browse.NAMES`)."""

    def compose_view(self) -> ComposeResult:
        min_size = self.browser.analysis.min_size
        with Horizontal(classes="fields"):
            yield Static(Text("Section"), classes="label")
            yield Select(
                self._section_options(),
                value=self.section,
                allow_blank=False,
                id="section",
            )
            yield Static(Text("Names"), classes="label")
            yield Select(
                [(name, name) for name in NAMES],
                value=self.names,
                allow_blank=False,
                id="names",
                disabled=self.section == "hard-links",
            )
        with Horizontal(classes="fields"):
            yield Static(Text("Min. size"), classes="label")
            yield Input(placeholder=format_size(min_size) if min_size else "any", id="min-size")
            yield from self.compose_under()
        yield from self.compose_list(
            _GroupsTable(self._fetch, self._columns(), self._cells, self._describe, id=self.LIST)
        )

    def _section_options(self) -> list[tuple[str, str]]:
        return [
            (f"{_SECTIONS[section.name][0]} ({section.count:,})", section.name)
            for section in self.browser.sections()
        ]

    def _columns(self) -> Sequence[Column]:
        return _LINKS_COLUMNS if self.section == "hard-links" else _GROUP_COLUMNS

    def _fetch(self, offset: int, limit: int) -> Page[int]:
        return self.browser.groups(
            self.section,
            min_size=self.min_size,
            names=self.names,
            under=self.under,
            offset=offset,
            limit=limit,
        )

    def _cells(self, number: int) -> tuple[Cell, ...]:
        browser, analysis = self.browser, self.browser.analysis
        if self.section == "hard-links":
            links = analysis.hard_links[number]
            first = Text(_path(browser, links.entries[0], links.kind))
            return (format_size(links.size), f"{len(links.paths):,}", first)
        group = analysis.groups[number]
        copies = f"{len(group.members):,}"
        if group.implied_copies:
            copies += f" +{group.implied_copies:,}"
        return (
            format_size(group.recoverable),
            format_size(group.size),
            copies,
            f"{group.files:,}" if group.kind == "directory" else "",
            "differ" if group.names_differ else "same",
            Text(_path(browser, group.members[0].entry, group.kind)),
        )

    def _describe(self, number: int) -> Text:
        browser, analysis = self.browser, self.browser.analysis
        if self.section == "hard-links":
            links = analysis.hard_links[number]
            return Text(f"{_path(browser, links.entries[0], links.kind)}: {_links_words(links)}")
        group = analysis.groups[number]
        first = _path(browser, group.members[0].entry, group.kind)
        return Text(f"{first}: {'; '.join(_group_words(group))}")

    def show_section(self, section: str) -> None:
        """List the groups of ``section``, from the first one."""
        if section == self.section:
            return
        self.section = section
        select: Select[str] = self.query_one("#section", Select)
        if select.value != section:
            select.value = section
        self.query_one("#names", Select).disabled = section == "hard-links"
        table = self.table()
        table.set_columns(self._columns())
        table.reload()

    def action_section(self, step: int) -> None:
        """``[``, ``]``: the previous, the next section."""
        position = SECTIONS.index(self.section) + step
        self.show_section(SECTIONS[position % len(SECTIONS)])

    @on(Select.Changed, "#section")
    def _section_changed(self, event: Select.Changed) -> None:
        if isinstance(event.value, str):
            self.show_section(event.value)

    @on(Select.Changed, "#names")
    def _names_changed(self, event: Select.Changed) -> None:
        if isinstance(event.value, str) and event.value != self.names:
            self.names = event.value
            self.table().reload()

    @on(Input.Submitted, "#min-size")
    def _min_size_submitted(self, event: Input.Submitted) -> None:
        try:
            min_size = parse_size(event.value.strip() or "0")
        except ValueError:
            self.notify(_INVALID_SIZE, severity="warning", timeout=10)
            return
        if min_size != self.min_size:
            self.min_size = min_size
            self.table().reload()

    async def open_row(self, table: PagedTable[Any]) -> None:
        """Enter: the screen of the group (or of the set of hard links) highlighted."""
        number = table.current()
        if isinstance(number, int):
            links = self.section == "hard-links"
            _app(self).push_screen(GroupScreen(number, links=links))


@dataclass(frozen=True)
class _CopyRow:
    """A row of the screen of a group: a member, another path of the data of a member (a
    hard link, ``linked``), or a path of a set of hard links (no member)."""

    path: str
    entry: int
    member: Member | None
    """The member listed, or whose data it holds too."""
    linked: bool


class _Copies:
    """The rows of the screen of the group ``number``: each member, followed by the other
    paths of its data (its hard links), as pages."""

    def __init__(self, browser: Browser, number: int) -> None:
        self.browser = browser
        self.number = number
        members = browser.analysis.groups[number].members
        self.members = members
        self.starts: "array[int] | None" = None
        """The row of each member (then the number of rows), when some have other paths."""
        if any(member.same_data_entries for member in members):
            self.starts = array(
                "q",
                itertools.accumulate(
                    (1 + len(member.same_data_entries) for member in members), initial=0
                ),
            )

    def fetch(self, offset: int, limit: int) -> Page[_CopyRow]:
        """The rows ``offset`` to ``offset + limit``."""
        starts = self.starts
        if starts is None:
            page = self.browser.members(self.number, offset=offset, limit=limit)
            rows = tuple(_CopyRow(member.path, member.entry, member, False) for member in page.rows)
            return Page(rows, offset, page.total)
        first = bisect.bisect_right(starts, offset) - 1  # The member of the row offset.
        members = self.browser.members(self.number, offset=first, limit=limit).rows

        def rows_from_offset() -> Iterator[_CopyRow]:
            for number, member in enumerate(members, first):
                start, stop = starts[number], starts[number + 1]
                for link in range(max(offset - start, 0), stop - start):
                    if link:
                        path, entry = member.same_data[link - 1], member.same_data_entries[link - 1]
                        yield _CopyRow(path, entry, member, True)
                    else:
                        yield _CopyRow(member.path, member.entry, member, False)

        return Page(tuple(itertools.islice(rows_from_offset(), limit)), offset, starts[-1])

    def position(self, entry: int) -> int | None:
        """The position of the row of the entry ``entry``, if listed (a scan of the
        members)."""
        starts = self.starts
        for number, member in enumerate(self.members):
            if member.entry == entry:
                return number if starts is None else starts[number]
            if starts is not None and entry in member.same_data_entries:
                return starts[number] + 1 + member.same_data_entries.index(entry)
        return None


_MEMBERS_HELP = """\
**Data**: `copy` a copy of the group; `linked` the same data as the copy above it (a hard link, \
or a hard-linked copy of a directory): deleting one of them frees nothing. **Mounted**: whether \
its volume is at the path of its scan now. **Notes**: `unit` an atomic unit, `inside unit` \
inside one (a copy, not to be acted upon by itself), `+N ignored` the ignored entries that it \
holds (the copies are identical except these entries).
"""

_LINKS_HELP = """\
The paths of the same data: deleting one of them frees nothing. **Mounted**: whether its volume \
is at the path of its scan now.
"""


class _MembersTable(PagedTable[_CopyRow]):  # pylint: disable=too-many-ancestors
    """The rows of a group (its help: the columns)."""

    HELP = _MEMBERS_HELP


class _LinksTable(PagedTable[_CopyRow]):  # pylint: disable=too-many-ancestors
    """The paths of a set of hard links (its help: the columns)."""

    HELP = _LINKS_HELP


def _member_note(member: Member) -> str:
    if member.unit:
        return "unit"
    if member.inside_unit:
        return "inside unit"
    return f"+{member.ignored:,} ignored" if member.ignored else ""


class GroupScreen(_View):
    """The group ``number`` of :attr:`~pydfm.core.Analysis.groups`: its section, copies, size,
    names, implied copies and whether it is verified, then its members, each followed by the
    other paths of its data (its hard links), with their mounted state; or (``links``) the set
    of hard links ``number`` of :attr:`~pydfm.core.Analysis.hard_links` and its paths.
    ``asked``: the entry whose group was asked (``g``) and the entry whose group it is (itself,
    or the directory holding it), whose row is highlighted when listed."""

    NAME = "group"
    SCROLLS = False
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "app.close", "Back")]

    def __init__(
        self, number: int, *, links: bool = False, asked: tuple[int, int] | None = None
    ) -> None:
        super().__init__()
        self.number = number
        self.links = links
        self.asked = asked

    def compose_view(self) -> ComposeResult:
        browser = self.browser
        if self.links:
            links = browser.analysis.hard_links[self.number]
            head = f"Hard links\n{_links_words(links)}."
            yield Static(Text(head), id="group-head")
            yield _LinksTable(
                lambda offset, limit: Page(
                    tuple(
                        _CopyRow(path, entry, None, True)
                        for path, entry in zip(
                            links.paths[offset : offset + limit],
                            links.entries[offset : offset + limit],
                        )
                    ),
                    offset,
                    len(links.paths),
                ),
                [Column("Path"), Column("Mounted", 7)],
                lambda row: (Text(_path(browser, row.entry, links.kind)), self._mounted(row)),
                lambda row: self._describe(row, links.kind),
                entry=lambda row: row.entry,
                id="members",
            )
            return
        group = browser.analysis.groups[self.number]
        copies = _Copies(browser, self.number)
        lines = [_SECTIONS[_section_of(group)][0], "; ".join(_group_words(group)) + "."]
        position = None
        if self.asked is not None:
            entry, holder = self.asked
            position = copies.position(holder)
            row = None if position is None else copies.fetch(position, 1).rows[0]
            lines.append(self._asked(entry, holder, row, group.kind))
        yield Static(Text("\n".join(lines)), id="group-head")
        yield _MembersTable(
            copies.fetch,
            [Column("Copy"), Column("Data", 6), Column("Mounted", 7), Column("Notes", 14)],
            lambda row: (
                Text(_path(browser, row.entry, group.kind)),
                "linked" if row.linked else "copy",
                self._mounted(row),
                "" if row.linked or row.member is None else _member_note(row.member),
            ),
            lambda row: self._describe(row, group.kind),
            entry=lambda row: row.entry,
            position=position or 0,
            id="members",
        )

    def _asked(self, entry: int, holder: int, row: _CopyRow | None, kind: str) -> str:
        """The line saying how the entry ``entry`` asked about belongs to the group: through
        ``holder`` (itself, or the directory holding it), whose row is ``row`` (none: an
        implied copy)."""
        browser = self.browser
        if row is None:
            role = "a further copy, implied by the copies of a duplicated parent directory (not "
            role += "listed)"
        elif row.linked:
            role = "the same data as a copy listed (highlighted)"
        else:
            role = "a copy listed (highlighted)"
        if entry == holder:
            return f"Asked: {_path(browser, entry, kind)}: {role}."
        asked = _path(browser, entry, browser.item(entry).kind)
        return f"Asked: {asked}: inside {_path(browser, holder, kind)}, {role}."

    def _mounted(self, row: _CopyRow) -> str:
        return "yes" if self.browser.mounted(row.entry) else "no"

    def _describe(self, row: _CopyRow, kind: str) -> Text:
        """The line describing ``row``."""
        link = "a hard-linked copy" if kind == "directory" else "a hard link"
        member = row.member
        if member is None:
            words = ["the same data as the other paths of the set: deleting one of them frees "]
            words[0] += "nothing"
        elif row.linked:
            words = [f"the same data as {quote(member.path)} ({link}): deleting one of them frees "]
            words[0] += "nothing"
        else:
            words = ["a copy"]
            if member.unit:
                words.append("an atomic unit (one content, compared whole)")
            if member.inside_unit:
                words.append("inside an atomic unit: a copy, not to be acted upon by itself")
            if member.ignored:
                ignored = _count(member.ignored, "ignored entry", "ignored entries")
                words.append(
                    f"holds {ignored} of {format_size(member.ignored_bytes)} (the copies are "
                    "identical except these entries)"
                )
            if member.same_data:
                words.append(f"the same data under {_count(len(member.same_data), 'other path')}")
        if not self.browser.mounted(row.entry):
            words.append(_NOT_MOUNTED)
        return Text(f"{_path(self.browser, row.entry, kind)}: {'; '.join(words)}")


# REDUNDANT DIRECTORIES ########################################################

_REDUNDANT_COLUMNS = (
    Column("Freed", 10, right=True),
    Column("Size", 10, right=True),
    Column("Unique", 10, right=True),
    Column("Witnesses", 9, right=True),
    Column("Path"),
)

_JUDGED_ALONE = (
    "Each directory is judged alone: deleting several of them can lose data, as their copies "
    "may be in each other."
)

_REDUNDANT_HELP = f"""\
**Freed**: the bytes that deleting it frees. **Size**: the bytes of its files compared. \
**Unique**: the bytes of its contents found nowhere else (0 when all of them exist elsewhere, \
at most {100 - int(ALMOST_REDUNDANT * 100)}% of its bytes otherwise). **Witnesses**: the \
directories holding copies of its contents.

{_JUDGED_ALONE}
"""

_UNDER_REDUNDANT_FIELD = (
    "Only the redundant directories at or below the directory shown in the tree (Enter or Space "
    "toggles it)."
)


def _redundant_words(item: Redundant) -> list[str]:
    """The size, the contents found nowhere else and the bytes freed of the redundant
    directory ``item``, in words."""
    size = f"{format_size(item.size)} in {_count(item.files, 'file')}"
    if item.ignored:
        ignored = _count(item.ignored, "ignored entry", "ignored entries")
        size += f" + {ignored} of {format_size(item.ignored_bytes)}"
    if item.fully:
        contents = "all of its contents exist elsewhere, without being an exact copy"
    else:
        contents = f"{_count(len(item.unique), 'content')} found nowhere else "
        contents += f"({format_size(item.unique_bytes)}), the others elsewhere"
    freed = f"deleting it frees {format_size(item.freed)}"
    if item.freed < item.size + item.ignored_bytes:
        freed += " only (some of its files have hard links elsewhere)"
    return [size, contents, freed]


class _RedundantTable(PagedTable[int]):  # pylint: disable=too-many-ancestors
    """The rows of the redundant directories (its help: the columns)."""

    HELP = _REDUNDANT_HELP


class RedundantScreen(_Filtered):  # pylint: disable=too-many-ancestors
    """The redundant directories (whose contents all, or almost all, exist elsewhere), as in
    the report, filtered by the directory of the tree; Enter opens one (its witnesses, its
    contents found nowhere else)."""

    NAME = "redundant directories"
    LIST = "redundant"
    AUTO_FOCUS = "#redundant"
    FIELDS = {"under": _UNDER_REDUNDANT_FIELD}

    def compose_view(self) -> ComposeResult:
        with Horizontal(classes="fields"):
            yield from self.compose_under()
        yield Static(Text(_JUDGED_ALONE), id="redundant-note")
        yield from self.compose_list(
            _RedundantTable(
                lambda offset, limit: self.browser.redundant(
                    under=self.under, offset=offset, limit=limit
                ),
                _REDUNDANT_COLUMNS,
                self._cells,
                self._describe,
                entry=lambda number: self.browser.analysis.redundant[number].entry,
                id=self.LIST,
            )
        )

    def _cells(self, number: int) -> tuple[Cell, ...]:
        item = self.browser.analysis.redundant[number]
        return (
            format_size(item.freed),
            format_size(item.size),
            format_size(item.unique_bytes),
            f"{len(item.witnesses) + item.other_witnesses:,}",
            Text(_path(self.browser, item.entry, "directory")),
        )

    def _describe(self, number: int) -> Text:
        item = self.browser.analysis.redundant[number]
        words = _redundant_words(item)
        if not self.browser.mounted(item.entry):
            words.append(_NOT_MOUNTED)
        return Text(f"{_path(self.browser, item.entry, 'directory')}: {'; '.join(words)}")

    async def open_row(self, table: PagedTable[Any]) -> None:
        """Enter: the screen of the redundant directory highlighted."""
        number = table.current()
        if isinstance(number, int):
            _app(self).push_screen(RedundantDirectoryScreen(number))


_UNIQUE_KINDS = {"directory": "empty dir", "symlink": "symlink", "special": "special"}

_UNIQUE_WORDS = {
    "directory": "an empty directory",
    "symlink": "a symbolic link",
    "special": "a special file",
    "file": "a file",
}


def _percent(part: int, whole: int) -> str:
    """``part / whole`` as a percentage rounded down (100% only when equal)."""
    return f"{part * 100 // whole}%" if whole else "0%"


class RedundantDirectoryScreen(_View):
    """The redundant directory ``number`` of :attr:`~pydfm.core.Analysis.redundant`: its path,
    size, contents found nowhere else and bytes freed, the warning that each one is judged
    alone, its witnesses (the directories holding the most of its copies, with their bytes and
    mounted state, and the number of the others), then its contents found nowhere else."""

    NAME = "redundant directory"
    SCROLLS = False
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "app.close", "Back")]

    def __init__(self, number: int) -> None:
        super().__init__()
        self.number = number

    def compose_view(self) -> ComposeResult:
        browser = self.browser
        item = browser.analysis.redundant[self.number]
        words = _redundant_words(item)
        if not browser.mounted(item.entry):
            words.append(_NOT_MOUNTED)
        lines = [_path(browser, item.entry, "directory"), "; ".join(words) + ".", _JUDGED_ALONE]
        yield Static(Text("\n".join(lines)), id="redundant-head")
        yield Static(Text("Copies of its contents, in"), classes="subheading")
        yield PagedTable(
            _slices(item.witnesses),
            [
                Column("Directory"),
                Column("Bytes", 10, right=True),
                Column("Share", 5, right=True),
                Column("Mounted", 7),
            ],
            lambda witness: self._witness_cells(witness, item),
            lambda witness: self._witness_detail(witness, item),
            entry=lambda witness: witness.entry,
            id="witnesses",
        )
        others = _count(item.other_witnesses, "more directory", "more directories")
        other = Static(Text(f"+ copies in {others}"), id="other-witnesses")
        other.display = bool(item.other_witnesses)
        yield other
        yield Static(Text("Contents found nowhere else"), classes="subheading")
        yield PagedTable(
            _slices(item.unique),
            [Column("Kind", 9), Column("Size", 10, right=True), Column("Path")],
            self._unique_cells,
            self._unique_detail,
            entry=lambda unique: unique.entry,
            id="unique",
        )

    def _witness_path(self, witness: Witness) -> str:
        return _path(self.browser, witness.entry, self.browser.item(witness.entry).kind)

    def _witness_cells(self, witness: Witness, item: Redundant) -> tuple[Cell, ...]:
        return (
            Text(self._witness_path(witness)),
            format_size(witness.bytes),
            _percent(witness.bytes, item.size),
            "yes" if witness.mounted else "no",
        )

    def _witness_detail(self, witness: Witness, item: Redundant) -> Text:
        share = _percent(witness.bytes, item.size)
        words = [f"holds copies of {share} of its bytes ({format_size(witness.bytes)})"]
        if not witness.mounted:
            words.append(_NOT_MOUNTED)
        return Text(f"{self._witness_path(witness)}: {'; '.join(words)}")

    def _unique_cells(self, unique: Unique) -> tuple[Cell, ...]:
        kind = "unit" if unique.unit else _UNIQUE_KINDS.get(unique.kind, unique.kind)
        return (
            kind,
            format_size(unique.size),
            Text(_path(self.browser, unique.entry, unique.kind)),
        )

    def _unique_detail(self, unique: Unique) -> Text:
        what = "an atomic unit (one content, compared whole)"
        if not unique.unit:
            what = _UNIQUE_WORDS.get(unique.kind, unique.kind)
        words = [what, format_size(unique.size), "found nowhere else: deleting the directory "]
        words[-1] += "loses it"
        return Text(f"{_path(self.browser, unique.entry, unique.kind)}: {'; '.join(words)}")


# SIMILAR DIRECTORIES ##########################################################

_SIMILAR_COLUMNS = (
    Column("Alike", 5, right=True),
    Column("Shared", 12, right=True),
    Column("In other", 8, right=True),
    Column("", 1),
    Column("Directories"),
)

_SIMILAR_HELP = """\
**Alike**: the bytes in common over the bytes of either directory (the contents of their \
files: names and organization ignored). **Shared**: the bytes in common, then the files. **In \
other**: the share of the bytes of each directory found in the other one.

Each pair takes two lines, the directory A then B. Exact copies (see the groups), a directory \
and its own subdirectories, and the pairs inside a similar pair are left out. Enter shows what \
differs between the two directories.
"""

_DEFAULT_SIMILARITY = f"{MIN_SIMILARITY * 100:g}%"

_SIMILARITY_FIELD = (
    "The bytes in common over the bytes of either directory, at least: a percentage, e.g. 50 or "
    f"66.5% (empty: {_DEFAULT_SIMILARITY}). Enter searches, Escape returns to the list."
)
_SIMILAR_SIZE_FIELD = (
    "The minimum size of both directories, e.g. 1000, 4 KiB, 1.5G or 2 MB (empty: that of the "
    "selection; 0: any size). Enter searches, Escape returns to the list."
)
_LIMIT_FIELD = (
    f"The pairs shown at most, the first ones by bytes in common (empty: {SIMILAR_LIMIT}; 0: all "
    "of them). Enter applies it, Escape returns to the list."
)
_INVALID_SIMILARITY = (
    "Invalid minimum similarity: give a percentage more than 0 and at most 100, e.g. 50 or 66.5% "
    f"(empty: {_DEFAULT_SIMILARITY})."
)
_INVALID_SIMILAR_SIZE = (
    "Invalid minimum size: give e.g. 1000, 4 KiB, 1.5G or 2 MB (empty: that of the selection)."
)
_INVALID_LIMIT = f"Invalid limit: give a number of pairs, 0 for all (empty: {SIMILAR_LIMIT})."


def _parse_similarity(text: str) -> float:
    """A minimum similarity given as a percentage (``50``, ``66.5%``), more than 0 and at most
    100, as a fraction."""
    value = float(text.removesuffix("%"))
    if not 0 < value <= 100:
        raise ValueError(f"not a percentage more than 0 and at most 100: {text!r}")
    return value / 100


def _parse_limit(text: str) -> int:
    """A number of pairs shown (0: all of them)."""
    value = int(text)
    if value < 0:
        raise ValueError(f"not a number of pairs: {text!r}")
    return value


def _pairs_words(key: tuple[float, int]) -> str:
    """The minimum similarity and size of a search, in words."""
    words = f"at least {key[0] * 100:g}% alike"
    return words + f", of {format_size(key[1])} or more each" if key[1] else words


def _side_path(browser: Browser, side: Side) -> Text:
    """The path of the directory ``side`` of a pair, then whether it is incomplete or not
    mounted."""
    text = Text(_path(browser, side.entry, "directory"))
    if not side.complete:
        text.append(" (incomplete)", style="red")
    if not browser.mounted(side.entry):
        text.append(" (not mounted)", style="dim")
    return text


def _side_words(side: Side) -> list[str]:
    """The size, files and ignored entries of the directory ``side`` of a pair or of a diff,
    and whether it is incomplete, in words."""
    words = [f"{format_size(side.size)} in {_count(side.files, 'file')}"]
    if side.ignored:
        ignored = _count(side.ignored, "ignored entry", "ignored entries")
        words.append(f"+ {ignored} of {format_size(side.ignored_bytes)}, never compared")
    if not side.complete:
        words.append("incomplete: only its known part is compared (see the issues)")
    return words


class _Search:  # pylint: disable=too-few-public-methods
    """A search of the similar directories with the minimum similarity and size ``key``, in a
    worker: the event cancelling it, and its last progress report."""

    def __init__(self, key: tuple[float, int]) -> None:
        self.key = key
        self.cancelled = threading.Event()
        self.progress: Progress | None = None
        self.worker: Worker[tuple[Similar, ...]] | None = None


class _SimilarTable(PagedTable[Similar]):  # pylint: disable=too-many-ancestors
    """The rows of the similar directories (its help: the columns)."""

    HELP = _SIMILAR_HELP


class SimilarScreen(_Fields):  # pylint: disable=too-many-instance-attributes
    """The pairs of similar directories (:meth:`~pydfm.browse.Browser.similar`), by bytes in
    common: searched in a worker when the view is first shown, then whenever Enter applies the
    fields above the list (the minimum similarity, the minimum size, the limit), Escape
    cancelling a search; each pair on two lines, A then B; Enter shows what differs between
    them."""

    NAME = "similar directories"
    LIST = "similar"
    AUTO_FOCUS = "#similar"
    FIELDS = {
        "similarity": _SIMILARITY_FIELD,
        "min-size": _SIMILAR_SIZE_FIELD,
        "limit": _LIMIT_FIELD,
    }
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel_search", "Cancel"),
        Binding("escape", "leave_field", "Leave field"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.min_similarity = MIN_SIMILARITY
        self.min_size = 0
        """The minimum size of the directories of a pair (by default, that of the
        selection)."""
        self.limit = SIMILAR_LIMIT
        """The pairs shown at most (0: all of them)."""
        self.pairs: tuple[Similar, ...] = ()
        """The pairs found by the last search, all of them (:meth:`shown`: those shown)."""
        self.searched: tuple[float, int] | None = None
        """The minimum similarity and size of :attr:`pairs`, once found."""
        self.running: _Search | None = None
        """The search running."""
        self._timer: Timer | None = None

    def compose_view(self) -> ComposeResult:
        min_size = self.browser.analysis.min_size
        with Horizontal(classes="fields"):
            yield Static(Text("Min. similarity"), classes="label")
            yield Input(placeholder=_DEFAULT_SIMILARITY, id="similarity")
            yield Static(Text("Min. size"), classes="label")
            yield Input(placeholder=format_size(min_size) if min_size else "any", id="min-size")
            yield Static(Text("Limit"), classes="label")
            yield Input(placeholder=str(SIMILAR_LIMIT), id="limit")
        yield Static(id="similar-status")
        yield _SimilarTable(
            self._fetch,
            _SIMILAR_COLUMNS,
            self._cells,
            self._describe,
            row_height=2,
            id=self.LIST,
        )

    def on_mount(self) -> None:
        """Search the pairs with the default values (those of ``pydfm similar``)."""
        self.min_size = self.browser.analysis.min_size
        self._timer = self.set_interval(0.1, self._show_status, pause=True)
        self.start_search()

    def shown(self) -> tuple[Similar, ...]:
        """The pairs shown: the first :attr:`limit` ones (all of them with 0)."""
        return self.pairs[: self.limit] if self.limit else self.pairs

    def _fetch(self, offset: int, limit: int) -> Page[Similar]:
        shown = self.shown()
        return Page(shown[offset : offset + limit], offset, len(shown))

    def _cells(self, pair: Similar) -> tuple[Cell, ...]:
        browser, shared, a, b = self.browser, pair.shared, pair.a, pair.b
        return (
            _percent(shared, a.size + b.size - shared),
            Text(f"{format_size(shared)}\n{_count(pair.shared_files, 'file')}"),
            Text(f"{_percent(shared, a.size)}\n{_percent(shared, b.size)}"),
            Text("A\nB"),
            Text("\n").join((_side_path(browser, a), _side_path(browser, b))),
        )

    def _describe(self, pair: Similar) -> Text:
        """Each directory of ``pair`` on a line: its whole path, size, files, the share of its
        bytes in the other one, and its notes."""
        browser, lines = self.browser, []
        for name, side, other in (("A", pair.a, "B"), ("B", pair.b, "A")):
            words = [*_side_words(side), f"{_percent(pair.shared, side.size)} of it in {other}"]
            if not browser.mounted(side.entry):
                words.append(_NOT_MOUNTED)
            lines.append(f"{name}: {_path(browser, side.entry, 'directory')}: {', '.join(words)}")
        return Text("\n".join(lines))

    def start_search(self) -> None:
        """Search the pairs with :attr:`min_similarity` and :attr:`min_size` in a worker (a
        search running for other values cancelled), unless they are those of the pairs found:
        then only the limit changed."""
        key = (self.min_similarity, self.min_size)
        running = self.running
        if running is not None:
            if running.key == key:
                return
            running.cancelled.set()
        elif self.searched == key:
            self.table().reload()
            self._show_status()
            return
        self.pairs, self.searched = (), None
        search = _Search(key)
        search.worker = self.run_worker(
            functools.partial(self._search, search),
            name=_SIMILAR,
            thread=True,
            exit_on_error=False,
        )
        self.running = search
        if self._timer is not None:
            self._timer.resume()
        self.refresh_bindings()  # Escape cancels it.
        self.table().reload()
        self._show_status()

    def _search(self, search: _Search) -> tuple[Similar, ...]:
        """The pairs of ``search`` (in a thread worker)."""

        def report(progress: Progress) -> None:
            search.progress = progress

        hooks = _app(self).hooks(search.cancelled, report)
        similarity, min_size = search.key
        return self.browser.similar(min_similarity=similarity, min_size=min_size, hooks=hooks)

    def _stop(self) -> None:
        self.running = None
        if self._timer is not None:
            self._timer.pause()
        self.refresh_bindings()

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        """Show the pairs found, or end the application after an error."""
        worker = event.worker
        if worker.name != _SIMILAR:
            return
        if event.state == WorkerState.ERROR and not isinstance(worker.error, _Cancelled):
            _app(self).fail(worker.error)
            return
        running = self.running
        if event.state != WorkerState.SUCCESS or running is None or worker is not running.worker:
            return  # A search cancelled.
        assert isinstance(worker.result, tuple)
        self._stop()
        self.pairs, self.searched = worker.result, running.key
        self.table().reload()
        self._show_status()

    def _show_status(self) -> None:
        """The line above the list: the progress of the search, or the pairs found."""
        running, searched = self.running, self.searched
        if running is not None:
            progress = running.progress
            done = "" if progress is None else f": {_passes(progress)}"
            text = f"Searching the pairs {_pairs_words(running.key)}{done}… (Escape cancels)"
        elif searched is None:
            text = "Search cancelled: Enter in a field searches again."
        elif not self.pairs:
            text = f"No similar directories {_pairs_words(searched)}."
        else:
            total, shown = len(self.pairs), len(self.shown())
            text = f"{_count(total, 'pair')} of similar directories {_pairs_words(searched)}, "
            text += "by bytes in common"
            text += f": the first {shown:,} shown (Limit 0 shows all)." if shown < total else "."
        self.query_one("#similar-status", Static).update(Text(text))

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Escape cancels a search only while one runs (else it leaves a field)."""
        if action == "cancel_search":
            return self.running is not None
        return super().check_action(action, parameters)

    def action_cancel_search(self) -> None:
        """Escape: cancel the search running (its worker ends at its next progress report)."""
        if self.running is not None:
            self.running.cancelled.set()
            self._stop()
            self._show_status()

    def _field[V](self, name: str, parse: Callable[[str], V], default: V, invalid: str) -> V | None:
        """The value of the field ``name`` (empty: ``default``), or none after saying that it
        is ``invalid`` (a notification never repeats what was typed: it is markup)."""
        text = self.query_one(f"#{name}", Input).value.strip()
        try:
            return parse(text) if text else default
        except ValueError:
            self.notify(invalid, severity="warning", timeout=10)
            return None

    @on(Input.Submitted)
    def _submitted(self, _: Input.Submitted) -> None:
        similarity = self._field(
            "similarity", _parse_similarity, MIN_SIMILARITY, _INVALID_SIMILARITY
        )
        if similarity is None:
            return
        selection = self.browser.analysis.min_size
        min_size = self._field("min-size", parse_size, selection, _INVALID_SIMILAR_SIZE)
        if min_size is None:
            return
        limit = self._field("limit", _parse_limit, SIMILAR_LIMIT, _INVALID_LIMIT)
        if limit is None:
            return
        self.min_similarity, self.min_size, self.limit = similarity, min_size, limit
        self.start_search()

    async def open_row(self, table: PagedTable[Any]) -> None:
        """Enter: what differs between the two directories of the pair highlighted."""
        pair = table.current()
        if isinstance(pair, Similar):
            _app(self).push_screen(DifferencesScreen(pair.a.entry, pair.b.entry))


# DIFFERENCES ##################################################################

_CHANGE_NAMES = {
    "renamed": "renamed",
    "modified": "modified",
    "only-a": "only in A",
    "only-b": "only in B",
    "unknown": "unknown",
}
"""The kinds of change (:data:`~pydfm.browse.CHANGES`), as shown."""

_SIDE_COLUMNS = (
    Column("Side", 4),
    Column("Size", 10, right=True),
    Column("Files", 7, right=True),
    Column("Mounted", 7),
    Column("Notes", 12),
    Column("Directory"),
)

_SIDES_HELP = """\
**Size**, **Files**: those of its files compared (the ignored ones aside). **Mounted**: whether \
its volume is at the path of its scan now. **Notes**: `incomplete` only its known part is \
compared (see the issues); `+N ignored` the ignored entries that it holds, never compared.
"""

_DIFFERENCES_HELP = """\
**Change**: `renamed` the same contents at another path (renamed, moved, or another copy); \
`modified` the same path, other contents; `only in A`, `only in B` contents found nowhere in \
the other directory; `unknown` contents not known (see the issues). **Size**: the bytes of the \
entry (in A when it is there). **In A**, **In B**: its paths in each directory.

The keys of an entry act on its path in the column marked • (b switches to the other one, for \
the rows with a path there).
"""

_CHANGE_FIELD = (
    "The kind of the changes listed: all of them, renamed, modified, only in A, only in B, "
    "unknown."
)

_DIFF_KINDS = {
    "symlink": "a symbolic link",
    "special": "a special file",
    "unknown": "an entry of unknown kind",
}


def _relative(entry: DiffEntry | None) -> str:
    """The path of ``entry`` in its directory, escaped, ``/`` after a directory (nothing
    without entry)."""
    if entry is None:
        return ""
    path = quote(entry.path) or "."
    return path + "/" if entry.kind == "directory" and not path.endswith("/") else path


def _entry_words(entry: DiffEntry) -> str:
    """The kind and the size of ``entry``, in words."""
    if entry.kind == "directory":
        return f"a directory, {format_size(entry.size)} in {_count(entry.files, 'file')}"
    if entry.kind == "file":
        return f"a file, {format_size(entry.size)}"
    return _DIFF_KINDS.get(entry.kind, entry.kind)


def _change_words(difference: Difference, side: str) -> str:
    """What ``difference`` is, in words, from its side ``side`` (``A`` or ``B``)."""
    first, second = difference.a, difference.b
    if difference.change == "renamed" and first is not None and second is not None:
        other, name = (second, "B") if side == "A" else (first, "A")
        words = f"renamed: the same contents at {_relative(other)} in {name} (renamed, moved, "
        words += "or another copy)"
        if difference.names_differ:
            words += ", the names inside differ"
        return f"{words}; {_entry_words(first)}"
    if difference.change == "modified" and first is not None and second is not None:
        return (
            f"modified: the same path, other contents: {format_size(first.size)} in A, "
            f"{format_size(second.size)} in B"
        )
    entry = first or second
    assert entry is not None
    if difference.change == "unknown":
        return f"unknown: its contents are not known ({quote(difference.detail)})"
    elsewhere = "B" if side == "A" else "A"
    return f"only in {side}: its contents are found nowhere in {elsewhere}; {_entry_words(entry)}"


@dataclass(frozen=True)
class _SideRow:
    """A row of the sides of a diff: the directory ``entry``, ``A`` or ``B`` (``name``), as the
    comparison describes it (``side``) once done."""

    name: str
    entry: int
    side: Side | None


class _SidesTable(PagedTable[_SideRow]):  # pylint: disable=too-many-ancestors
    """The two directories of a diff (its help: the columns)."""

    HELP = _SIDES_HELP


class _DifferencesTable(PagedTable[Difference]):  # pylint: disable=too-many-ancestors
    """The differences of a diff (its help: the columns, and ``b``)."""

    HELP = _DIFFERENCES_HELP


class DifferencesScreen(_Fields):  # pylint: disable=too-many-instance-attributes
    """What differs between the directories ``first`` (A) and ``second`` (B), neither inside
    the other (:meth:`~pydfm.browse.Browser.compare`, in a worker: closing the screen cancels
    it): the two directories, the bytes in common and identical, then the differences, of the
    kind of change chosen in the field above them; the keys of an entry act on the path of a
    difference in A, or in B after ``b`` (when it has one there)."""

    NAME = "differences"
    LIST = "differences"
    AUTO_FOCUS = "#differences"
    FIELDS = {"change": _CHANGE_FIELD}
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("b", "switch_side", "Side"),
        Binding("escape", "leave_field", "Leave field"),
        Binding("escape", "app.close", "Back"),
    ]

    def __init__(self, first: int, second: int) -> None:
        super().__init__()
        self.first = first
        self.second = second
        self.comparison: Comparison | None = None
        """The comparison, once done."""
        self.change: str | None = None
        """The kind of the changes listed (:data:`~pydfm.browse.CHANGES`; none: all)."""
        self.side = 0
        """The side of the differences whose entries the keys act on: 0 (A) or 1 (B)."""
        self._progress: Progress | None = None
        self._cancelled = threading.Event()
        self._timer: Timer | None = None

    def compose_view(self) -> ComposeResult:
        yield _SidesTable(
            self._sides,
            _SIDE_COLUMNS,
            self._side_cells,
            self._side_detail,
            entry=lambda row: row.entry,
            id="sides",
        )
        yield Static(id="diff-summary")
        with Horizontal(classes="fields"):
            yield Static(Text("Change"), classes="label")
            # Its options once compared (a change of value relabels a Select: not its options).
            yield Select(
                [("comparing…", "")], value="", allow_blank=False, id="change", disabled=True
            )
        yield _DifferencesTable(
            self._fetch,
            self._columns(),
            self._cells,
            self._describe,
            entry=lambda difference: self._acted(difference)[1].entry,
            id=self.LIST,
        )

    def on_mount(self) -> None:
        """Compare the two directories, in a worker."""
        self.run_worker(self._compare, name=_DIFF, thread=True, exit_on_error=False)
        self._timer = self.set_interval(0.1, self._show_summary)
        self._show_summary()

    def on_unmount(self) -> None:
        """Cancel the comparison (its worker ends at its next progress report)."""
        self._cancelled.set()

    def _compare(self) -> Comparison:
        hooks = _app(self).hooks(self._cancelled, self._report)
        return self.browser.compare(self.first, self.second, hooks=hooks)

    def _report(self, progress: Progress) -> None:
        self._progress = progress

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        """Show the comparison once done, or end the application after an error."""
        worker = event.worker
        if worker.name != _DIFF:
            return
        if event.state == WorkerState.SUCCESS:
            assert isinstance(worker.result, Comparison)
            self.comparison = worker.result
            if self._timer is not None:
                self._timer.stop()
            self._show_summary()
            sides = self.query_one("#sides", PagedTable)
            sides.reload(sides.position)
            select: Select[str] = self.query_one("#change", Select)
            select.set_options(self._change_options(self.comparison))
            select.disabled = False
            self.table().reload()
        elif event.state == WorkerState.ERROR and not isinstance(worker.error, _Cancelled):
            _app(self).fail(worker.error)

    def _change_options(self, comparison: Comparison) -> list[tuple[str, str]]:
        """The kinds of change of ``comparison``, each with its number."""
        counts = Counter(difference.change for difference in comparison.differences)
        return [
            (f"all ({len(comparison.differences):,})", "all"),
            *((f"{name} ({counts[change]:,})", change) for change, name in _CHANGE_NAMES.items()),
        ]

    def _show_summary(self) -> None:
        """The line between the lists: the progress of the comparison, or the bytes in common
        and identical."""
        comparison = self.comparison
        if comparison is None:
            progress = self._progress
            done = "" if progress is None else f": {_passes(progress)}"
            text = f"Comparing the two directories{done}…"
        else:
            shared, a, b = comparison.shared, comparison.a, comparison.b
            files = _count(comparison.identical_files, "file")
            text = (
                f"In common: {format_size(shared)} ({_count(comparison.shared_files, 'file')}), "
                f"{_percent(shared, a.size)} of A and {_percent(shared, b.size)} of B "
                f"({_percent(shared, a.size + b.size - shared)} alike); identical at the same "
                f"paths: {format_size(comparison.identical)} ({files})."
            )
            if not comparison.differences:
                text += " No difference: the same contents and names."
            elif comparison.partial:
                text += " Some contents are not known (the unknown changes)."
        self.query_one("#diff-summary", Static).update(Text(text))

    def _sides(self, offset: int, limit: int) -> Page[_SideRow]:
        comparison = self.comparison
        rows = (
            _SideRow("A", self.first, None if comparison is None else comparison.a),
            _SideRow("B", self.second, None if comparison is None else comparison.b),
        )
        return Page(rows[offset : offset + limit], offset, len(rows))

    def _side_cells(self, row: _SideRow) -> tuple[Cell, ...]:
        browser, side = self.browser, row.side
        path = Text(_path(browser, row.entry, "directory"))
        mounted = "yes" if browser.mounted(row.entry) else "no"
        if side is None:
            return (row.name, "", "", mounted, "", path)
        notes = [] if side.complete else ["incomplete"]
        if side.ignored:
            notes.append(f"+{side.ignored:,} ignored")
        return (
            row.name,
            format_size(side.size),
            f"{side.files:,}",
            mounted,
            ", ".join(notes),
            path,
        )

    def _side_detail(self, row: _SideRow) -> Text:
        words = [] if row.side is None else _side_words(row.side)
        if not self.browser.mounted(row.entry):
            words.append(_NOT_MOUNTED)
        text = f"{row.name}: {_path(self.browser, row.entry, 'directory')}"
        return Text(f"{text}: {'; '.join(words)}" if words else text)

    def _columns(self) -> list[Column]:
        """The columns, the side that the keys act on marked."""
        marks = ("•", "") if self.side == 0 else ("", "•")
        return [
            Column("Change", 9),
            Column("Size", 10, right=True),
            Column(f"In A{marks[0]}"),
            Column(f"In B{marks[1]}"),
        ]

    def _fetch(self, offset: int, limit: int) -> Page[Difference]:
        comparison = self.comparison
        if comparison is None:
            return Page((), offset, 0)
        return self.browser.differences(comparison, change=self.change, offset=offset, limit=limit)

    def _cells(self, difference: Difference) -> tuple[Cell, ...]:
        entry = difference.a or difference.b
        assert entry is not None
        size = format_size(entry.size)
        if difference.change == "unknown" or entry.kind not in ("file", "directory"):
            size = ""
        return (
            _CHANGE_NAMES[difference.change],
            size,
            Text(_relative(difference.a)),
            Text(_relative(difference.b)),
        )

    def _acted(self, difference: Difference) -> tuple[str, DiffEntry]:
        """The side (``A`` or ``B``) and the entry of ``difference`` that the keys act on: that
        of :attr:`side`, else that of the other side."""
        sides = [("A", difference.a), ("B", difference.b)]
        for name, entry in sides[self.side :] + sides[: self.side]:
            if entry is not None:
                return name, entry
        raise AssertionError("a difference without entry")

    def _describe(self, difference: Difference) -> Text:
        name, entry = self._acted(difference)
        path = _path(self.browser, entry.entry, entry.kind)
        return Text(f"{name}: {path}: {_change_words(difference, name)}")

    @on(Select.Changed, "#change")
    def _change_changed(self, event: Select.Changed) -> None:
        change = event.value if isinstance(event.value, str) and event.value in CHANGES else None
        if change != self.change:
            self.change = change
            self.table().reload()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """``b`` on the differences only."""
        if action == "switch_side":
            focused = self.focused
            return isinstance(focused, PagedTable) and focused.id == self.LIST
        return super().check_action(action, parameters)

    def action_switch_side(self) -> None:
        """``b``: the keys of an entry act on the other side of the differences."""
        table = self.table()
        self.side = 1 - self.side
        table.set_columns(self._columns())
        table.reload(table.position)


def _graphical() -> bool:
    """Whether a graphical session is reachable."""
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _reason(error: OSError) -> str:
    """Why ``error`` happened, without its paths (a notification is parsed as markup)."""
    return error.strerror or type(error).__name__


class TuiApp(App[None]):  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """The application of ``pydfm tui``: the analysis of ``paths`` in the catalog at
    ``catalog`` (the whole catalog when ``None``), under ``rules``, its groups of less than
    ``min_size`` per copy left out (see the module)."""

    TITLE = "pydfm"
    ENABLE_COMMAND_PALETTE = False
    CSS = f"""
    #title {{
        height: 1;
        padding: 0 1;
        background: $panel;
        text-style: bold;
    }}
    #view {{
        height: 1fr;
    }}
    #too-small {{
        display: none;
        height: 1fr;
        padding: 1 2;
    }}
    App.-too-small #too-small {{
        display: block;
    }}
    App.-too-small #view, App.-too-small #detail {{
        display: none;
    }}
    #detail {{
        height: auto;
        max-height: 4;
        padding: 0 1;
        background: $panel;
    }}
    .heading {{
        padding: 1 1 0 1;
        text-style: bold;
    }}
    #summary {{
        padding: 1 1 0 1;
    }}
    #roots, #ignored {{
        max-height: 9;
    }}
    #findings {{
        max-height: {len(_SECTIONS) + 6};
    }}
    #issues {{
        max-height: 14;
    }}
    #tree-path, #tree-figures, #where-count, #under-path, #redundant-note, #similar-status,
    #diff-summary {{
        padding: 0 1;
    }}
    #other-witnesses {{
        padding: 0 1 0 3;
    }}
    #tree-path, #under-path {{
        text-style: bold;
    }}
    #where-entry, #group-head, #redundant-head {{
        padding: 1 1 0 1;
    }}
    .subheading {{
        padding: 0 1;
        text-style: bold;
    }}
    #tree, #copies, #groups, #members, #redundant, #unique, #similar, #differences {{
        height: 1fr;
    }}
    #witnesses {{
        max-height: 6;
    }}
    .fields {{
        height: 1;
        padding: 0 1;
    }}
    .fields > .label {{
        width: auto;
        padding: 0 1 0 0;
    }}
    .fields > Select {{
        width: 42;
        margin: 0 2 0 0;
    }}
    .fields > Select#names {{
        width: 15;
    }}
    .fields > Select#change {{
        width: 24;
    }}
    .fields > Select > SelectCurrent, .fields > Select:focus > SelectCurrent {{
        border: none;
        padding: 0 1;
    }}
    .fields > Select:focus > SelectCurrent {{
        background: $block-cursor-blurred-background;
    }}
    .fields > Input, .fields > Input:focus {{
        border: none;
        height: 1;
        width: 14;
        padding: 0 1;
        margin: 0 2 0 0;
    }}
    .fields > Input#similarity, .fields > Input#limit {{
        width: 9;
    }}
    .fields > Checkbox, .fields > Checkbox:focus {{
        border: none;
        height: 1;
        padding: 0 1 0 0;
    }}
    #loading {{
        padding: 1 2;
        height: auto;
    }}
    #bar {{
        margin: 1 0;
    }}
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+c", "quit", "Quit", show=False, priority=True),
        Binding("ctrl+q", "quit", "Quit", show=False, priority=True),
        Binding("q", "quit", "Quit"),
        Binding("question_mark,f1", "toggle_keys", "Keys"),
        Binding("escape", "close", "Close", show=False),
        Binding(
            "1",
            "view('overview')",
            "Views",
            key_display="1-5",
            tooltip="1 the overview, 2 the tree, 3 the groups, 4 the redundant directories, 5 "
            "the similar directories",
        ),
        Binding("2", "view('tree')", "Tree", show=False, system=True),
        Binding("3", "view('groups')", "Groups", show=False, system=True),
        Binding("4", "view('redundant')", "Redundant", show=False, system=True),
        Binding("5", "view('similar')", "Similar", show=False, system=True),
    ]
    MODES: ClassVar[dict[str, str | Callable[[], Screen[Any]]]] = {
        "loading": LoadingScreen,
        "overview": OverviewScreen,
        "redundant": RedundantScreen,
        "similar": SimilarScreen,
    }
    DEFAULT_MODE: ClassVar[str] = "loading"

    def __init__(
        self,
        catalog: str,
        paths: Sequence[str] | None = None,
        *,
        rules: Rules = NO_RULES,
        min_size: int = 0,
    ) -> None:
        super().__init__()
        self.catalog = catalog
        self.paths = None if paths is None else tuple(paths)
        self.rules = rules
        self.min_size = min_size
        self.browser: Browser | None = None
        """The browser of the analysis, once loaded."""
        self.progress: Progress | None = None
        """The last progress report of the load (set by its worker)."""
        self.started = time.monotonic()
        self.error: str | None = None
        """The message of the error that ended the application (see :func:`run`)."""
        self.tree_screen: TreeScreen | None = None
        """The tree view, once shown."""
        self._tree_start: tuple[int | None, int | None] | None = None
        self.groups_screen: GroupsScreen | None = None
        """The groups view, once shown."""
        self._groups_start = SECTIONS[0]
        self.mark: int | None = None
        """The directory marked for a diff (``m``)."""
        self._quitting = threading.Event()
        self.add_mode("tree", self._new_tree)
        self.add_mode("groups", self._new_groups)

    def on_mount(self) -> None:
        """Load the analysis in a thread worker."""
        self.started = time.monotonic()
        self.run_worker(self._load, name=_LOAD, thread=True, exit_on_error=False)

    def on_resize(self, event: events.Resize) -> None:
        """Replace the views by a notice while the terminal is too small."""
        size = event.size
        self.set_class(size.width < MIN_WIDTH or size.height < MIN_HEIGHT, "-too-small")

    def _load(self) -> Browser:
        """The analysis and its browser (in a thread worker: the catalog is opened in it).

        The garbage collector is disabled meanwhile (a full collection takes about 1 s at 10⁷
        entries, and the analysis is faster without it), then the objects loaded are frozen,
        so that no later collection walks through them while browsing."""
        hooks = Hooks(progress=self._report)
        collecting = gc.isenabled()
        gc.disable()
        try:
            with Catalog(self.catalog, readonly=True) as catalog:
                analysis = catalog.analyze(
                    self.paths,
                    ignore=self.rules.ignore,
                    atomic=self.rules.atomic,
                    ignore_cache_tags=self.rules.ignore_cache_tags,
                    hooks=hooks,
                )
            if self.min_size:
                analysis = analysis.with_min_size(self.min_size)
            browser = Browser(analysis, hooks=hooks)
            gc.freeze()
        finally:
            if collecting:
                gc.enable()
        return browser

    def _report(self, progress: Progress) -> None:
        """The progress hook of the load: keep the report for the loading screen, or cancel
        the load once quitting."""
        if self._quitting.is_set():
            raise _Cancelled
        self.progress = progress

    def hooks(self, cancelled: threading.Event, report: Callable[[Progress], None]) -> Hooks:
        """The hooks of a computation in a worker: its progress reported to ``report``, and
        cancelled (its hook raising) once ``cancelled`` is set or the application quits."""

        def progress(reported: Progress) -> None:
            if cancelled.is_set() or self._quitting.is_set():
                raise _Cancelled
            report(reported)

        return Hooks(progress=progress)

    async def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        """Show the overview once loaded, or exit after an error."""
        worker = event.worker
        if worker.name != _LOAD or self._quitting.is_set():
            return
        if event.state == WorkerState.SUCCESS:
            assert isinstance(worker.result, Browser)
            self.browser = worker.result
            await self.switch_mode("overview")
            await self.remove_mode("loading")
        elif event.state == WorkerState.ERROR:
            self.fail(worker.error)

    def fail(self, error: BaseException | None) -> None:
        """End the application after ``error`` (an error of the catalog, else an internal
        error, whose traceback :func:`run` prints)."""
        if isinstance(error, CatalogError):
            self.error = f"pydfm: error: {error}"
        else:
            lines = traceback.format_exception(error) if error is not None else []
            self.error = "pydfm: internal error\n" + "".join(lines).rstrip("\n")
        self.exit(return_code=1)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """The views only once the analysis is loaded."""
        return action != "view" or self.browser is not None

    async def action_quit(self) -> None:
        """Quit (a computation running in a worker stops at its next progress report)."""
        self._quitting.set()
        self.exit()

    async def action_view(self, mode: str) -> None:
        """Show the view ``mode``."""
        await self.switch_mode(mode)

    def action_toggle_keys(self) -> None:
        """Show or hide the keys of the view."""
        if self.screen.query("HelpPanel"):
            self.action_hide_help_panel()
        else:
            self.action_show_help_panel()

    def action_close(self) -> None:
        """Close the keys, or the screen on top of the view."""
        if self.screen.query("HelpPanel"):
            self.action_hide_help_panel()
        elif len(self.screen_stack) > 1:
            self.pop_screen()

    # ENTRIES ##################################################################

    def _browser(self) -> Browser:
        browser = self.browser
        assert browser is not None
        return browser

    def _tree_first(self) -> tuple[int | None, int | None]:
        """Where the tree view starts (its directory, the entry highlighted): where a jump
        asks, else the children of the root when there is one, the roots otherwise."""
        if self._tree_start is not None:
            return self._tree_start
        roots = self._browser().roots()
        return (roots[0].entry, None) if len(roots) == 1 else (None, None)

    def _new_tree(self) -> TreeScreen:
        """The tree view, made when first shown."""
        self.tree_screen = TreeScreen(*self._tree_first())
        return self.tree_screen

    def tree_directory(self) -> int | None:
        """The directory that the tree view shows (none: the roots), or would show first."""
        if self.tree_screen is not None:
            return self.tree_screen.directory
        return self._tree_first()[0]

    async def _show_view(self, mode: str) -> None:
        """Show the view ``mode``, the screens pushed on it closed."""
        await self.switch_mode(mode)
        while len(self.screen_stack) > 1:
            self.pop_screen()

    async def show_in_tree(self, entry: int, *, inside: bool = False) -> None:
        """Show the entry ``entry`` in the tree view (the screens pushed on it closed): its row
        highlighted among those of its directory, or (``inside``, a directory) its
        children."""
        directory: int | None = entry
        highlight: int | None = None
        if not inside:
            parents = self._browser().parents(entry)
            directory, highlight = (parents[-1] if parents else None), entry
        tree = self.tree_screen
        self._tree_start = (directory, highlight)  # For a tree view not made yet.
        await self._show_view("tree")
        if tree is not None:
            tree.go_to(directory, highlight)

    def _new_groups(self) -> GroupsScreen:
        """The groups view, made when first shown."""
        self.groups_screen = GroupsScreen(self._groups_start)
        return self.groups_screen

    async def show_groups(self, section: str) -> None:
        """Show the groups of ``section`` in the groups view (the screens pushed on it
        closed)."""
        groups = self.groups_screen
        self._groups_start = section  # For a groups view not made yet.
        await self._show_view("groups")
        if groups is not None:
            groups.show_section(section)

    async def show_redundant(self) -> None:
        """Show the redundant directories view (the screens pushed on it closed)."""
        await self._show_view("redundant")

    def show_group(self, entry: int) -> None:
        """Show the group of the entry ``entry``, or of the nearest directory holding it that
        has one (the entry is then a copy implied by that group), on the current view; or say
        why it has none."""
        browser = self._browser()
        found = browser.group_of(entry)
        if found is None:
            self.notify(_no_group(browser.item(entry)), severity="warning", timeout=10)
            return
        group, holder = found
        screen: Screen[Any] = self.screen
        if isinstance(screen, GroupScreen) and not screen.links and screen.number == group:
            self.notify("This is its group.")
            return
        self.push_screen(GroupScreen(group, asked=(entry, holder)))

    def mark_directory(self, entry: int) -> None:
        """Mark the directory ``entry`` for a diff (``d`` on another directory then shows what
        differs between them), shown in the title of the views."""
        if self._browser().item(entry).kind != "directory":
            self.notify(
                "Not marked: only a directory can be marked for a diff.", severity="warning"
            )
            return
        self.mark = entry
        self._show_mark()
        self.notify("Marked for a diff: d on another directory shows what differs (M: unmark).")

    def clear_mark(self) -> None:
        """Clear the mark of the directory marked for a diff."""
        if self.mark is None:
            self.notify("No directory is marked for a diff.")
            return
        self.mark = None
        self._show_mark()
        self.notify("The mark is cleared.")

    def _show_mark(self) -> None:
        """Show the mark in the title of the screen shown (the other screens show it again when
        shown)."""
        for title in self.screen.query(_TitleLine):
            title.refresh()

    def diff_with_mark(self, entry: int) -> None:
        """Show what differs between the directory marked for a diff (A) and the directory
        ``entry`` (B), neither inside the other, on the current view; or say why not."""
        browser, mark = self._browser(), self.mark
        end = browser.analysis.tree.end
        reason = None
        if mark is None:
            reason = "no directory is marked: m marks one, then d on another one shows what "
            reason += "differs."
        elif browser.item(entry).kind != "directory":
            reason = "d compares the marked directory with another directory."
        elif entry == mark:
            reason = "this is the marked directory: d on another one shows what differs."
        elif mark < entry < end[mark] or entry < mark < end[entry]:
            reason = "one of the two directories is inside the other."
        if reason is not None:
            self.notify(f"No diff: {reason}", severity="warning", timeout=10)
            return
        assert mark is not None
        self.push_screen(DifferencesScreen(mark, entry))

    async def open_entry(self, entry: int) -> None:
        """Open the entry ``entry``: a directory in the tree (its children), anything else in
        "where else is this?"."""
        if self._browser().item(entry).kind == "directory":
            await self.show_in_tree(entry, inside=True)
        else:
            self.push_screen(WhereScreen(entry))

    def copy_path(self, entry: int) -> None:
        """Copy the path of the entry ``entry`` to the clipboard (OSC 52), only when it is
        printable: a copied path must be the exact path (no undecodable byte, nothing
        invisible), and a newline in it would run a command when pasted into a shell."""
        path = self._browser().path(entry)
        if not path.isprintable():
            self.notify(_NOT_COPIED, severity="warning", timeout=10)
            return
        self.copy_to_clipboard(path)
        self.notify(_COPIED)

    def open_directory(self, entry: int) -> None:
        """Open the directory of the entry ``entry`` (itself, or the parent of anything else:
        never a file, which an application could modify) in the file manager, with
        ``xdg-open`` (no shell, detached, its output discarded), only within a graphical
        session, when its root is mounted and the path is still a directory."""
        browser = self._browser()
        item = browser.item(entry)
        path = browser.path(entry)
        directory = path if item.kind == "directory" else os.path.dirname(path)
        reason = None
        if not _graphical():
            reason = "no graphical session (neither DISPLAY nor WAYLAND_DISPLAY is set)."
        elif not item.mounted:
            reason = "its volume is not mounted at the path of its scan."
        else:
            try:
                mode = os.lstat(directory).st_mode
            except OSError as error:
                reason = f"it cannot be found now ({_reason(error)})."
            else:
                if not stat.S_ISDIR(mode):
                    reason = "it is no longer a directory."
        if reason is None:
            try:
                process = subprocess.Popen(  # pylint: disable=consider-using-with
                    ["xdg-open", directory],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError as error:
                reason = f"xdg-open cannot be run ({_reason(error)}: apt install xdg-utils)."
            else:
                threading.Thread(target=process.wait, daemon=True).start()
        if reason is not None:
            self.notify(_NOT_OPENED + reason, severity="warning", timeout=10)
        elif item.kind == "directory":
            self.notify("Opening the directory in the file manager.")
        else:
            self.notify(f"Opening the directory of the {item.kind} in the file manager.")


def run(
    catalog: str,
    paths: Sequence[str] | None = None,
    *,
    rules: Rules = NO_RULES,
    min_size: int = 0,
) -> int:
    """Run the TUI over the catalog at ``catalog`` (see :class:`TuiApp`), and return the return
    code of the application: 0 once quit, another number after an error, whose message is
    printed once the terminal is restored (on the standard error, as it is: Textual's own
    errors are printed by Textual)."""
    app = TuiApp(catalog, paths, rules=rules, min_size=min_size)
    app.run()
    if app.error is not None:
        print(app.error, file=sys.stderr)
    return app.return_code or 0
