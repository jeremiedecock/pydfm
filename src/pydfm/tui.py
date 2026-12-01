# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock
# pylint: disable=too-many-lines

"""The TUI: ``pydfm tui``, a read-only front-end in the terminal (PLAN.md 2.7 and 2.10, phase
5a), built with Textual.

The application loads one analysis from the catalog (:meth:`~pydfm.catalog.Catalog.analyze`,
then a :class:`~pydfm.browse.Browser` over it) in a thread worker, behind a screen showing its
progress, then shows its views (the overview, the tree), and the screens pushed on them ("where
else is this?"), whose data all come from the browser. Every list is a :class:`PagedTable`,
which holds one page of a query at a time: no widget holds a whole list.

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
    "Column",
    "LoadingScreen",
    "OverviewScreen",
    "PagedTable",
    "PathLine",
    "TreeScreen",
    "TuiApp",
    "WhereScreen",
    "run",
]

import dataclasses
import gc
import os
import stat
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from rich.cells import get_character_cell_size
from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.message import Message
from textual.screen import Screen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import DataTable, Footer, ProgressBar, Static
from textual.worker import Worker, WorkerState

from pydfm import __version__
from pydfm.browse import ORDERS, PAGE, Browser, Item, Page, Where
from pydfm.catalog import Catalog, CatalogError
from pydfm.core import ALMOST_REDUNDANT, Analysis, Copy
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

_LOAD = "load"
"""The name of the worker loading the analysis."""
_WHERE = "where"
"""The name of the worker counting the files never hashed of "where else is this?"."""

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
    """Its width (cells); ``None``: the width that the other columns leave (one such column at
    most), its texts cropped by their beginning when too long (the paths)."""
    right: bool = False
    """Whether its texts are aligned on the right (the figures)."""


type Cell = str | Text
"""A cell of a :class:`PagedTable`: a string, shown escaped by :func:`~pydfm.report.quote` (a
path), or a :class:`~rich.text.Text` shown as it is (already escaped where needed)."""

_SCROLLBAR = 2
"""The cells of a vertical scrollbar, always left to it by the flexible column."""
_MIN_FLEXIBLE = 12
"""The narrowest flexible column."""


class PagedTable[T](DataTable[Text]):  # pylint: disable=too-many-instance-attributes
    """A list shown one page at a time (:data:`~pydfm.browse.PAGE` rows): the rows of a query
    ``fetch(offset, limit)``, each shown as the ``cells`` of the ``columns``, ``describe``
    giving the line under the list (the whole path of the row, its kind, its state), ``entry``
    the entry of the analysis that a row names, if the rows name entries (the keys of an entry
    then apply to them), the row ``position`` highlighted first.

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
        self.page: Page[T] = Page((), 0, 0)
        """The page shown."""
        self._flexible = 0
        """The width of the flexible column of the rows shown."""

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
        """Show the next pages with ``columns`` (as many: other labels, other widths)."""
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
        self.add_rows(self._row(row) for row in page.rows)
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
                text = _crop_start(text, self._flexible)
            text.no_wrap, text.overflow = True, "ellipsis"
            text.justify = "right" if column.right else "left"
            texts.append(text)
        return texts

    def _flexible_width(self) -> int:
        """The width that the fixed columns leave to the flexible one (cells, padding of every
        column and a scrollbar aside)."""
        padding = 2 * self.cell_padding
        widths = [column.width for column in self._columns]
        taken = sum(width + padding for width in widths if width is not None) + padding
        return max(self.size.width - _SCROLLBAR - taken, _MIN_FLEXIBLE)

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
        return max(self.scrollable_content_region.height - header, 1)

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


def _app(node: Screen[Any]) -> "TuiApp":
    app = node.app
    assert isinstance(app, TuiApp)
    return app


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
                phase += f", pass {progress.step}: {progress.entries:,}"
                phase += f" of {progress.total:,}" if progress.total else ""
        progress_bar.display = progress is not None and progress.total > 0
        if progress is not None and progress.total:
            progress_bar.update(total=progress.total, progress=progress.entries)
        self.query_one("#phase", Static).update(Text(phase))
        elapsed = _duration(time.monotonic() - app.started)
        self.query_one("#elapsed", Static).update(Text(f"Elapsed: {elapsed}"))


_ENTRY_ACTIONS = frozenset({"show_in_tree", "where", "copy_path", "open_directory"})
"""The actions of the keys of an entry (on a row naming one)."""


class _View(Screen[None]):
    """A view, or a screen pushed on one: its title, its body (replaced by a notice while the
    terminal is too small), the line describing the highlighted row of the list focused, and
    the keys; on a row naming an entry, Enter opens it (a directory in the tree, anything else
    in "where else is this?"), and the keys of an entry apply to it."""

    NAME: ClassVar[str] = ""
    SCROLLS: ClassVar[bool] = True
    """Whether its body scrolls (several lists), or its lists fill it (one list, of ``height:
    1fr``)."""
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("t", "show_in_tree", "In tree"),
        Binding("w", "where", "Where"),
        Binding("c", "copy_path", "Copy"),
        Binding("o", "open_directory", "Open"),
    ]

    @property
    def browser(self) -> Browser:
        """The browser of the analysis shown."""
        browser = _app(self).browser
        assert browser is not None
        return browser

    def compose(self) -> ComposeResult:
        yield Static(Text(f"pydfm {__version__} · {self.NAME}"), id="title")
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

    @on(PagedTable.Moved)
    def _moved(self, event: PagedTable.Moved) -> None:
        if event.table is self.focused:
            self._show_detail()

    def on_descendant_focus(self, _: events.DescendantFocus) -> None:
        """Describe the highlighted row of the list focused."""
        self._show_detail()

    def _show_detail(self) -> None:
        focused = self.focused
        detail = focused.detail() if isinstance(focused, PagedTable) else Text()
        self.query_one("#detail", Static).update(detail)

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

    def action_copy_path(self) -> None:
        """``c``: copy the path of the entry of the row."""
        if (entry := self._named()) is not None:
            _app(self).copy_path(entry)

    def action_open_directory(self) -> None:
        """``o``: open the directory of the entry of the row in the file manager."""
        if (entry := self._named()) is not None:
            _app(self).open_directory(entry)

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
        findings.append(_Finding(Text(name), section.count, section.bytes, note, detail))
    findings.append(_redundant_finding(analysis))
    stats = analysis.stats
    empty_files = _count(stats.empty_files, "empty file")
    empty_dirs = _count(stats.empty_directories, "empty directory", "empty directories")
    detail = f"{empty_files} and {empty_dirs} (or holding only empty items), not reported as "
    detail += "duplicates."
    empty = stats.empty_files + stats.empty_directories
    findings.append(_Finding(Text("Empty items"), empty, None, "not duplicates", detail))
    findings.extend(map(_ignored_finding, analysis.ignored_totals))
    return findings


def _ignored_finding(total: IgnoredTotal) -> _Finding:
    rule = CACHE_TAGS_TEXT if total.pattern is None else repr(total.pattern)
    what = f"{_count(total.entries, 'entry', 'entries')} of {format_size(total.bytes)}"
    detail = f"Ignored by {rule}: {what} (the top-most entries matching it, with what they "
    detail += "hold), analyzed as if deleted: never compared, never a copy."
    label = Text(f"Ignored: {rule}")
    return _Finding(label, total.entries, total.bytes, "as if deleted", detail)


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
    return _Finding(name, len(redundant), freed, "freed, each alone", detail)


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
    directory holding ignored entries, in the tree, and shows the entry of an issue in it."""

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
        """Enter: the entry of an issue shown in the tree, the other entries opened."""
        if table.id != "issues":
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
    #tree-path, #tree-figures, #where-count {{
        padding: 0 1;
    }}
    #tree-path {{
        text-style: bold;
    }}
    #where-entry {{
        padding: 1 1 0 1;
    }}
    #tree, #copies {{
        height: 1fr;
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
        Binding("1", "view('overview')", "Overview"),
        Binding("2", "view('tree')", "Tree"),
    ]
    MODES: ClassVar[dict[str, str | Callable[[], Screen[Any]]]] = {
        "loading": LoadingScreen,
        "overview": OverviewScreen,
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
        self._quitting = threading.Event()
        self.add_mode("tree", self._new_tree)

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

    def _new_tree(self) -> TreeScreen:
        """The tree view, made when first shown: where a jump asks, else the children of the
        root when there is one, the roots otherwise."""
        start = self._tree_start
        if start is None:
            roots = self._browser().roots()
            start = (roots[0].entry, None) if len(roots) == 1 else (None, None)
        self.tree_screen = TreeScreen(*start)
        return self.tree_screen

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
        await self.switch_mode("tree")
        while len(self.screen_stack) > 1:
            self.pop_screen()
        if tree is not None:
            tree.go_to(directory, highlight)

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
