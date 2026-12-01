# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""The TUI: ``pydfm tui``, a read-only front-end in the terminal (PLAN.md 2.7 and 2.10, phase
5a), built with Textual.

The application loads one analysis from the catalog (:meth:`~pydfm.catalog.Catalog.analyze`,
then a :class:`~pydfm.browse.Browser` over it) in a thread worker, behind a screen showing its
progress, then shows its views, whose data all come from the browser. Every list is a
:class:`PagedTable`, which holds one page of a query at a time: no widget holds a whole list.

Nothing is written: the catalog is opened read-only (``PRAGMA query_only``) and closed once the
analysis is loaded. Every path is shown escaped by :func:`~pydfm.report.quote`, in a
:class:`rich.text.Text`: never parsed as markup.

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
    "TuiApp",
    "run",
]

import gc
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
from textual.widgets import DataTable, Footer, ProgressBar, Static
from textual.worker import Worker, WorkerState

from pydfm import __version__
from pydfm.browse import PAGE, Browser, Page
from pydfm.catalog import Catalog, CatalogError
from pydfm.core import ALMOST_REDUNDANT, Analysis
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


class _Cancelled(Exception):
    """Raised by the progress hook of the load once the application quits."""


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
    giving the line under the list (the whole path of the row, its kind, its state).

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
        page_size: int = PAGE,
        id: str | None = None,  # pylint: disable=redefined-builtin
    ) -> None:
        super().__init__(cursor_type="row", id=id)
        self._fetch = fetch
        self._columns = tuple(columns)
        self._cells = cells
        self._describe = describe
        self.page_size = page_size
        self.page: Page[T] = Page((), 0, 0)
        """The page shown."""
        self._flexible = 0
        """The width of the flexible column of the rows shown."""

    def on_mount(self) -> None:
        """Show the first page."""
        self.reload()

    @property
    def position(self) -> int:
        """The position of the highlighted row in the whole list."""
        return self.page.offset + self.cursor_row

    def current(self) -> T | None:
        """The highlighted row (``None`` in an empty list)."""
        rows = self.page.rows
        return rows[self.cursor_row] if 0 <= self.cursor_row < len(rows) else None

    def detail(self) -> Text:
        """The line under the list: the description of the highlighted row."""
        row = self.current()
        return Text() if row is None else self._describe(row)

    def reload(self) -> None:
        """Show the first page of the list (asked again: after a change of its query)."""
        self._show(self._fetch(0, self.page_size))
        self.move_cursor(row=0)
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


class _View(Screen[None]):
    """A view: its title, its body (replaced by a notice while the terminal is too small), the
    line describing the highlighted row of the list focused, and the keys."""

    NAME: ClassVar[str] = ""

    @property
    def browser(self) -> Browser:
        """The browser of the analysis shown."""
        browser = _app(self).browser
        assert browser is not None
        return browser

    def compose(self) -> ComposeResult:
        yield Static(Text(f"pydfm {__version__} · {self.NAME}"), id="title")
        with VerticalScroll(id="view", can_focus=False):
            yield from self.compose_view()
        yield Static(Text(TOO_SMALL), id="too-small")
        yield Static(id="detail")
        yield Footer()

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
    the most ignored entries, the issues by kind, then all of them."""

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
                id="ignored",
            )
        yield Static(Text(_issue_kinds(browser)), classes="heading", id="issue-kinds")
        yield PagedTable(
            lambda offset, limit: browser.issues(offset=offset, limit=limit),
            [Column("Kind", 14), Column("Path"), Column("Detail", 24)],
            lambda issue: (issue.kind, issue.path, issue.detail),
            _issue_detail,
            id="issues",
        )

    def _root_cells(self, root: Root) -> tuple[Cell, ...]:
        notes = root_notes(root, self.browser.analysis.rules)
        return (root.real_path, Text(", ".join(notes)))

    def _root_detail(self, root: Root) -> Text:
        notes = root_notes(root, self.browser.analysis.rules)
        return Text(f"{quote(root.real_path)}: root, {', '.join(notes) or 'scanned'}")


def _finding_cells(finding: _Finding) -> tuple[Cell, ...]:
    size = "" if finding.bytes is None else format_size(finding.bytes)
    return (finding.name, f"{finding.count:,}", size, finding.note)


def _ignored_detail(item: IgnoredDirectory) -> Text:
    entries = _count(item.entries, "ignored entry", "ignored entries")
    return Text(f"{quote(item.path)}: holds {entries} of {format_size(item.bytes)}")


def _issue_detail(issue: Issue) -> Text:
    return Text(f"{issue.kind}: {quote(issue.path)}: {quote(issue.detail)}")


class TuiApp(App[None]):  # pylint: disable=too-many-instance-attributes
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
        self._quitting = threading.Event()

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
            error = worker.error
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
        """Quit (a load running stops at its next progress report)."""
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
