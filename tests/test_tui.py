"""Tests of the TUI (``pydfm tui``, PLAN.md 2.10, phase 5a), skipped when Textual is missing.

The application runs headless through ``App.run_test()`` under a plain ``asyncio.run()``, at
80 × 24 and 120 × 40, over small hand-made trees scanned into a scratch catalog; the assertions
bear on the data of the widgets (the texts of the cells, the cursor, the screens), never on
screenshots. The command runs in-process, its ``App.run()`` made headless and driven by a
scenario.
"""

import asyncio
import gc
import io
import os
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Coroutine, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from conftest import TreeBuilder
from support import Entry, HardLink

import pydfm
from pydfm.browse import PAGE, Browser, Page
from pydfm.catalog import Catalog, CatalogError
from pydfm.cli import main
from pydfm.core import Analysis
from pydfm.report import format_size, quote, summary_lines, to_json
from pydfm.rules import Rules
from pydfm.scan import Progress

try:
    from rich.cells import cell_len
    from rich.text import Text
    from textual.app import App, ComposeResult
    from textual.pilot import Pilot
    from textual.screen import Screen
    from textual.widget import Widget
    from textual.widgets import ProgressBar, Static

    import pydfm.tui  # pylint: disable=ungrouped-imports
    from pydfm.tui import Column, LoadingScreen, OverviewScreen, PagedTable, TuiApp
except ImportError:  # pragma: no cover
    pytest.skip("Textual is missing (apt install python3-textual)", allow_module_level=True)

SIZES = [(80, 24), (120, 40)]

type Scenario = Callable[[Pilot[Any]], Coroutine[Any, Any, None]]


@pytest.fixture(autouse=True, name="collector")
def collector_fixture() -> Iterator[None]:
    """The garbage collector as the TUI leaves it: enabled; the objects that a load froze are
    unfrozen after each test."""
    yield
    assert gc.isenabled()
    gc.unfreeze()


# HELPERS ######################################################################


def scanned(base: Path, roots: Sequence[str], exclude: Sequence[str] = ()) -> Path:
    """Scan ``base/root`` for each root into a new catalog beside ``base``; return its path."""
    catalog = base.parent / f"{base.name}.sqlite"
    with Catalog(catalog) as opened:
        opened.scan([base / root for root in roots], exclude=exclude)
    return catalog


def run_app(app: App[None], scenario: Scenario, size: tuple[int, int] = (80, 24)) -> float:
    """Run ``app`` headless through ``scenario``; return the time from the end of the scenario
    to the end of the run (the workers of the app finished)."""
    ended = 0.0

    async def run() -> None:
        nonlocal ended
        async with app.run_test(size=size) as pilot:
            await scenario(pilot)
            ended = time.monotonic()

    asyncio.run(run())
    return time.monotonic() - ended


async def until(pilot: Pilot[Any], condition: Callable[[], bool], timeout: float = 20) -> None:
    """Wait until ``condition`` holds."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await pilot.pause(0.02)


async def loaded(pilot: Pilot[Any]) -> OverviewScreen:
    """Wait until the analysis is loaded, and return the overview."""
    await until(pilot, lambda: isinstance(pilot.app.screen, OverviewScreen))
    await pilot.pause()
    screen: Screen[Any] = pilot.app.screen
    assert isinstance(screen, OverviewScreen)
    return screen


def text_of(widget: Static) -> str:
    """The text shown by ``widget``."""
    shown = widget.renderable
    assert isinstance(shown, (str, Text))
    return str(shown)


def displayed(widget: Widget) -> bool:
    """Whether ``widget`` is displayed (a call: not narrowed by type checkers)."""
    return widget.display


def cells(table: PagedTable[Any]) -> list[list[str]]:
    """The texts of the cells of ``table`` (the page shown)."""
    return [[cell.plain for cell in table.get_row_at(row)] for row in range(table.row_count)]


def shows(cell: str, text: str) -> bool:
    """Whether ``cell`` shows ``text``, maybe cropped by its beginning."""
    return cell == text or (cell.startswith("…") and text.endswith(cell[1:]))


def detail(screen: OverviewScreen) -> str:
    """The line under the lists."""
    return text_of(screen.query_one("#detail", Static))


class Tty(io.StringIO):
    """A stream that says it is a terminal."""

    def isatty(self) -> bool:
        return True


def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Standard input and output as terminals (the checks of the command)."""
    monkeypatch.setattr(sys, "stdin", Tty())
    monkeypatch.setattr(sys, "stdout", Tty())


def headless(
    monkeypatch: pytest.MonkeyPatch, scenario: Scenario, size: tuple[int, int] = (80, 24)
) -> list[TuiApp]:
    """Make the command run its application headless, driven by ``scenario``; return the
    applications run."""
    apps: list[TuiApp] = []
    original: Callable[..., object] = TuiApp.run

    def run(self: TuiApp, **_: object) -> None:
        apps.append(self)
        original(self, headless=True, size=size, auto_pilot=scenario)

    monkeypatch.setattr(TuiApp, "run", run)
    return apps


SIMPLE: dict[str, Entry] = {"r": {"A": {"x": b"x" * 100}, "B": {"x": b"x" * 100}}}


# THE COMMAND ##################################################################


def test_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        main(["tui", "--help"])
    assert exited.value.code == 0
    usage = capsys.readouterr().out
    assert usage.startswith("usage: pydfm tui [-h] [--catalog PATH] [--config PATH]")
    for option in ("--min-size SIZE", "--ignore PATTERN", "--atomic PATTERN", "[PATH ...]"):
        assert option in usage
    assert "apt install python3-textual" in usage and "exit status: 0 once quit" in usage
    with pytest.raises(SystemExit):
        main(["--help"])
    assert "browse the duplicates known to the catalog in the terminal" in capsys.readouterr().out


def test_textual_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "textual", None)
    monkeypatch.delitem(sys.modules, "pydfm.tui")
    monkeypatch.delattr(pydfm, "tui")
    assert main(["tui"]) == 2
    error = "pydfm tui: error: the TUI needs Textual (apt install python3-textual)\n"
    assert capsys.readouterr().err == error


def test_other_import_errors_are_internal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failing import that is not Textual's is not taken for Textual missing."""
    monkeypatch.setitem(sys.modules, "pydfm.browse", None)
    monkeypatch.delitem(sys.modules, "pydfm.tui")
    monkeypatch.delattr(pydfm, "tui")
    assert main(["tui"]) == 2
    error = capsys.readouterr().err
    assert error.startswith("pydfm: internal error\n") and "pydfm.browse" in error


@pytest.mark.parametrize("ttys", [(False, False), (True, False), (False, True)])
def test_not_a_terminal(
    ttys: tuple[bool, bool],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    catalog = scanned(tmp_path, [])
    monkeypatch.setattr(sys, "stdin", Tty() if ttys[0] else io.StringIO())
    monkeypatch.setattr(sys, "stdout", Tty() if ttys[1] else io.StringIO())
    monkeypatch.setattr(pydfm.tui, "run", pytest.fail)
    assert main(["tui", "--catalog", str(catalog)]) == 2
    error = "pydfm tui: error: the TUI needs a terminal (its standard input and output)\n"
    assert capsys.readouterr().err == error


def test_catalog_missing_or_not_a_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    terminal(monkeypatch)
    monkeypatch.setattr(pydfm.tui, "run", pytest.fail)
    missing = tmp_path / "missing.sqlite"
    assert main(["tui", "--catalog", str(missing)]) == 2
    error = f"pydfm: error: no catalog at {missing}: scan some directories first\n"
    assert capsys.readouterr().err == error
    other = tmp_path / "other.sqlite"
    other.write_bytes(b"not a catalog" * 100)
    assert main(["tui", "--catalog", str(other)]) == 2
    assert capsys.readouterr().err.startswith(f"pydfm: error: cannot open the catalog {other}")
    assert other.read_bytes() == b"not a catalog" * 100


def test_command_options(
    tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The options of the command, and those of the configuration, reach the analysis; the
    catalog is left as it was."""
    base = tree({**SIMPLE, "s": {"node_modules": {"m": b"m"}, "y": b"y"}})
    catalog = scanned(base, ["r", "s"])
    before = catalog.read_bytes()
    config = base.parent / f"{base.name}.toml"
    config.write_text('[report]\nmin_size = "50 B"\n[rules]\nignore = ["*.tmp"]\n')
    terminal(monkeypatch)
    shown: list[str] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await loaded(pilot)
        shown.append(text_of(screen.query_one("#summary", Static)))
        await pilot.press("q")

    apps = headless(monkeypatch, scenario)
    arguments = ["tui", "--catalog", str(catalog), "--config", str(config)]
    assert main([*arguments, "--ignore", "node_modules", str(base / "r")]) == 0
    assert main([*arguments, "--min-size", "200", "--no-ignore"]) == 0
    assert capsys.readouterr() == ("", "")
    assert [(app.paths, app.min_size, app.rules) for app in apps] == [
        ((str(base / "r"),), 50, Rules(("*.tmp", "node_modules"))),
        (None, 200, Rules()),
    ]
    assert "Rules: ignoring '*.tmp', 'node_modules';" in shown[0]
    assert "Groups of less than 50 B per copy not shown." in shown[0]
    assert "Groups of less than 200 B per copy not shown." in shown[1]
    assert catalog.read_bytes() == before


@pytest.mark.parametrize("error", [RuntimeError("boom"), CatalogError("the catalog is gone")])
def test_errors_of_the_load(
    error: Exception,
    tree: TreeBuilder,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An internal error while loading exits with status 2 and its traceback, printed once the
    terminal is restored; an error of the catalog with its message only."""
    catalog = scanned(tree(SIMPLE), ["r"])
    terminal(monkeypatch)

    def fail(*_: object, **__: object) -> Browser:
        raise error

    monkeypatch.setattr(pydfm.tui, "Browser", fail)

    async def scenario(pilot: Pilot[Any]) -> None:
        await until(pilot, lambda: pilot.app.return_code is not None)

    apps = headless(monkeypatch, scenario)
    assert main(["tui", "--catalog", str(catalog)]) == 2
    assert apps[0].return_code == 1
    output = capsys.readouterr()
    assert output.out == ""
    if isinstance(error, CatalogError):
        assert output.err == "pydfm: error: the catalog is gone\n"
    else:
        assert output.err.startswith("pydfm: internal error\nTraceback (most recent call last):")
        assert output.err.endswith("\nRuntimeError: boom\n")
        # Printed as it is: the lines of the traceback (the paths of the sources) not wrapped.
        assert f'  File "{pydfm.tui.__file__}", line ' in output.err


# THE LOAD #####################################################################


def test_progress_of_the_load(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """The loading screen shows the phase, the work done, a bar when its total is known, and
    the time elapsed; then the overview."""
    catalog = scanned(tree(SIMPLE), ["r"])
    gates = [threading.Event(), threading.Event()]
    analyze = Catalog.analyze

    def slow(self: Catalog, *args: Any, **kwargs: Any) -> Any:
        hooks = kwargs["hooks"]
        hooks.progress(Progress("load", 1234))
        assert gates[0].wait(20)
        hooks.progress(Progress("analyze", 50, step=3, total=200))
        assert gates[1].wait(20)
        return analyze(self, *args, **kwargs)

    monkeypatch.setattr(Catalog, "analyze", slow)
    app = TuiApp(str(catalog), [str(catalog.parent / "elsewhere")])

    async def scenario(pilot: Pilot[Any]) -> None:
        try:
            screen: Screen[Any] = pilot.app.screen  # Not Screen[object]: narrowed below.
            assert isinstance(screen, LoadingScreen)
            phase = screen.query_one("#phase", Static)
            progress_bar = screen.query_one("#bar", ProgressBar)
            loading = [
                text_of(static) for static in screen.query("#loading Static").results(Static)
            ]
            assert loading[:2] == [
                f"Catalog: {catalog}",
                f"Selection: {catalog.parent / 'elsewhere'}",
            ]
            await until(pilot, lambda: "1,234" in text_of(phase))
            assert text_of(phase) == "Loading the snapshots of the catalog: 1,234 entries"
            assert not displayed(progress_bar)
            assert text_of(screen.query_one("#elapsed", Static)).startswith("Elapsed: 0:00:0")
            gates[0].set()
            await until(pilot, lambda: "Analyzing" in text_of(phase))
            assert text_of(phase) == "Analyzing, pass 3: 50 of 200"
            assert displayed(progress_bar)
            assert (progress_bar.progress, progress_bar.total) == (50, 200)
            gates[1].set()
            await loaded(pilot)
            await pilot.press("q")
        finally:
            for gate in gates:
                gate.set()

    run_app(app, scenario)
    assert app.return_code == 0
    assert app.browser is not None and app.browser.analysis.issues[0].kind == "not-in-catalog"


def test_load_freezes_the_objects_loaded(tree: TreeBuilder) -> None:
    """Once loaded, the objects of the analysis are out of the reach of the collector (no
    pause of a full collection while browsing), and the collector is enabled."""
    catalog = scanned(tree(SIMPLE), ["r"])
    app = TuiApp(str(catalog))
    frozen: list[int] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        await loaded(pilot)
        frozen.append(gc.get_freeze_count())
        assert gc.isenabled()
        await pilot.press("q")

    run_app(app, scenario)
    assert frozen[0] > 0


@pytest.mark.parametrize("key", ["q", "ctrl+c", "ctrl+q"])
def test_quit_during_the_load(key: str, tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """Quitting during the load cancels it through its progress hook: the application exits
    within a second, its worker done."""
    catalog = scanned(tree(SIMPLE), ["r"])
    raised: list[BaseException] = []

    def endless(_: Catalog, *__: Any, **kwargs: Any) -> Any:
        deadline = time.monotonic() + 20
        try:
            while time.monotonic() < deadline:
                kwargs["hooks"].progress(Progress("analyze", 1, total=10))
                time.sleep(0.01)
        except BaseException as error:
            raised.append(error)
            raise
        raise AssertionError("never cancelled")

    monkeypatch.setattr(Catalog, "analyze", endless)
    app = TuiApp(str(catalog))

    async def scenario(pilot: Pilot[Any]) -> None:
        await until(pilot, lambda: app.progress is not None)
        await pilot.press(key)

    assert run_app(app, scenario) < 1
    assert app.return_code == 0 and app.browser is None
    assert [type(error).__name__ for error in raised] == ["_Cancelled"]


@pytest.mark.parametrize("key", ["q", "ctrl+c", "ctrl+q"])
def test_quit_after_the_load(key: str, tree: TreeBuilder) -> None:
    catalog = scanned(tree(SIMPLE), ["r"])
    app = TuiApp(str(catalog))

    async def scenario(pilot: Pilot[Any]) -> None:
        await loaded(pilot)
        await pilot.press(key)

    assert run_app(app, scenario) < 1
    assert app.return_code == 0


# THE OVERVIEW #################################################################

OVERVIEW: dict[str, Entry] = {
    "r": {
        "A": {"x": b"x" * 100, "y": b"y" * 50},
        "B": {"x": b"x" * 100, "y": b"y" * 50},
        "C": {"x": b"x" * 100, "f": b"f" * 70},  # Redundant: its contents are in A and f1.
        "f1": b"f" * 70,
        "f2": b"f" * 70,
        "u": b"unique",
        "h": HardLink("r/u"),
        "e": b"",
        "empty": {},
        "node_modules": {"m.js": b"m" * 40},
        "w.tmp": b"excluded",
        "v.tmp": b"excluded",
    }
}


def expected_findings(analysis: Analysis) -> list[list[str]]:
    """The findings of the overview of ``analysis`` (name, count, bytes), from its JSON form
    and its browser."""
    data = to_json(analysis)
    sections: Counter[str] = Counter()
    for group in data["groups"]:
        if not group["verified"]:
            sections["unverified"] += 1
        elif group["inside_duplicate"]:
            sections["inside"] += 1
        else:
            sections["directories" if group["kind"] == "directory" else "files"] += 1
    counts = [sections[name] for name in ("directories", "files", "inside", "unverified")]
    counts += [len(data["hard_links"]), len(data["redundant"])]
    counts += [data["stats"]["empty_files"] + data["stats"]["empty_directories"]]
    sizes: list[int | None] = [section.bytes for section in Browser(analysis).sections()]
    sizes += [sum(item["freed"] for item in data["redundant"]), None]
    names = [
        "Duplicated directories",
        "Duplicated files",
        "Duplicates inside duplicates",
        "Candidates, not verified",
        "Hard links",
        "Redundant directories",
        "Empty items",
    ]
    for total in data["ignored_totals"]:
        names.append(f"Ignored: {total['pattern']!r}")
        counts.append(total["entries"])
        sizes.append(total["bytes"])
    return [
        [name, f"{count:,}", "" if size is None else format_size(size)]
        for name, count, size in zip(names, counts, sizes, strict=True)
    ]


def overview_of(app: TuiApp, size: tuple[int, int]) -> dict[str, Any]:
    """What the overview of ``app`` shows: the cells of its lists, the bottom lines of their
    borders, its texts, the list focused first, and the lines describing the first two roots
    and the first two findings."""
    seen: dict[str, Any] = {}

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await loaded(pilot)
        tables = {
            name: screen.query_one(f"#{name}", PagedTable)
            for name in ("roots", "findings", "ignored", "issues")
        }
        seen.update({name: cells(table) for name, table in tables.items()})
        seen["subtitles"] = {name: str(table.border_subtitle) for name, table in tables.items()}
        seen["summary"] = text_of(screen.query_one("#summary", Static))
        seen["kinds"] = text_of(screen.query_one("#issue-kinds", Static))
        seen["focused"] = screen.focused
        seen["details"] = [detail(screen)]
        for key in ("down", "tab", "down"):  # The second root, the first two findings.
            await pilot.press(key)
            seen["details"].append(detail(screen))
        await pilot.press("q")

    run_app(app, scenario, size)
    return seen


@pytest.mark.parametrize("size", SIZES)
def test_overview(size: tuple[int, int], tree: TreeBuilder) -> None:
    """The overview shows what the library answers: the roots, the head of the report, the
    sections of its groups, the redundant directories, the hard links, the empty items, the
    ignored entries and the issues."""
    base = tree(OVERVIEW)
    catalog = scanned(base, ["r"], exclude=["*.tmp"])
    paths = [str(base / "r"), str(base / "nowhere")]
    with Catalog(catalog, readonly=True) as opened:
        analysis = opened.analyze(paths, ignore=["node_modules"])
    seen = overview_of(TuiApp(str(catalog), paths, rules=Rules(("node_modules",))), size)
    roots = [quote(root.real_path) for root in analysis.roots]
    assert [shows(row[0], root) for row, root in zip(seen["roots"], roots, strict=True)] == [
        True,
        True,
    ]
    assert seen["roots"][0][1].startswith("scanned ")
    assert seen["roots"][1][1] == "not scanned (see the errors)"
    assert seen["summary"] == "\n".join(summary_lines(analysis))
    findings = expected_findings(analysis)
    assert [row[:3] for row in seen["findings"]] == findings
    # 1 group of directories (A, B), 2 of files (f1, f2, C/f; and x), 1 set of hard links, 1
    # redundant directory (C), 2 empty items, 1 ignored entry.
    assert [row[1] for row in findings] == ["1", "2", "0", "0", "1", "1", "2", "1"]
    assert len(seen["ignored"]) == 1 and shows(seen["ignored"][0][0], roots[0])
    assert seen["ignored"][0][1:] == ["1", format_size(40)]
    issues = sorted(analysis.issues, key=lambda issue: (issue.kind == "excluded", issue.path))
    assert len(seen["issues"]) == 3 == len(issues)
    for row, issue in zip(seen["issues"], issues, strict=True):
        assert row[0] == issue.kind and shows(row[1], quote(issue.path)) and row[2] == issue.detail
    kinds = "Issues: 1 not-in-catalog, 2 excluded. Partial analysis: the directories holding "
    assert seen["kinds"] == kinds + "errors are never duplicates."
    assert seen["subtitles"]["issues"] == "rows 1–3 of 3"
    assert seen["focused"] is not None and seen["focused"].id == "roots"
    assert seen["details"][:2] == [
        f"{roots[0]}: root, {seen['roots'][0][1]}",
        f"{roots[1]}: root, not scanned (see the errors)",
    ]
    assert seen["details"][2:] == [
        f"1 group of duplicated directories, up to {findings[0][2]} recoverable by keeping one "
        "copy of each.",
        f"2 groups of duplicated files, up to {findings[1][2]} recoverable by keeping one copy "
        "of each.",
    ]


def test_overview_pages_the_issues(tree: TreeBuilder) -> None:
    """The issues are listed a page at a time, from the browser."""
    base = tree({"r": {f"{number:03}.tmp": b"" for number in range(PAGE + 50)}})
    catalog = scanned(base, ["r"], exclude=["*.tmp"])
    app = TuiApp(str(catalog))
    seen: list[tuple[str, str, int]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await loaded(pilot)
        table = screen.query_one("#issues", PagedTable)
        table.focus()
        for key in ("ctrl+end", "ctrl+home"):
            await pilot.pause()
            seen.append((str(table.border_subtitle), detail(screen), table.row_count))
            await pilot.press(key)
        seen.append((str(table.border_subtitle), detail(screen), table.row_count))
        await pilot.press("q")

    run_app(app, scenario)
    first = f"excluded: {base / 'r' / '000.tmp'}: matches '*.tmp'"
    last = f"excluded: {base / 'r' / '249.tmp'}: matches '*.tmp'"
    assert seen == [
        ("rows 1–200 of 250", first, PAGE),
        ("rows 201–250 of 250", last, 50),
        ("rows 1–200 of 250", first, PAGE),
    ]


WEIRD_NAMES = ["[b]x[/b]", "a\nb", "写真" * 30, os.fsdecode(b"caf\xe9")]
"""Names to show literally and escaped: markup, a newline, wide characters (a long name, to be
cropped), an undecodable byte."""


def test_names_shown_literally(tree: TreeBuilder) -> None:
    base = tree({name.split("/")[0]: {"b]": {}} if "/" in name else {} for name in WEIRD_NAMES})
    base = base.resolve()
    roots = sorted(WEIRD_NAMES, key=os.fsencode)
    catalog = scanned(base, roots, exclude=["*.tmp"])
    app = TuiApp(str(catalog), [str(base / root) for root in roots])
    seen: list[tuple[Text, str]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await loaded(pilot)
        table = screen.query_one("#roots", PagedTable)
        for row in range(len(roots)):
            seen.append((table.get_row_at(row)[0], detail(screen)))
            await pilot.press("down")
        await pilot.press("q")

    run_app(app, scenario)
    assert len(seen) == len(roots)
    for (cell, shown), root in zip(seen, roots, strict=True):
        path = quote(str(base / root))
        assert shows(cell.plain, path) and not cell.spans
        assert shown.startswith(f"{path}: root, scanned ")
    plain = [cell.plain for cell, _ in seen]
    assert plain[0].endswith("/[b]x[/b]") and plain[1].endswith("/a\\nb")
    assert plain[2].endswith("/caf\\xe9") and plain[3].startswith("…") and "写真" in plain[3]


# LISTS ########################################################################


class ListApp(App[None]):
    """A list of the numbers below ``count`` in a :class:`PagedTable`, the pages fetched
    recorded."""

    def __init__(self, count: int, name: Callable[[int], str] = str) -> None:
        super().__init__()
        self.count = count
        self.name_of = name
        self.fetched: list[int] = []

    def compose(self) -> ComposeResult:
        yield PagedTable(
            self.fetch,
            [Column("Name"), Column("Number", 8, right=True)],
            lambda number: (self.name_of(number), f"{number:,}"),
            lambda number: Text(f"number {number}"),
        )

    def fetch(self, offset: int, limit: int) -> Page[int]:
        """The page of ``limit`` numbers from ``offset``."""
        self.fetched.append(offset)
        return Page(tuple(range(offset, min(offset + limit, self.count))), offset, self.count)


@pytest.mark.parametrize("size", SIZES)
def test_paged_table(size: tuple[int, int]) -> None:
    """Moving past the end or the beginning of a page loads the next or the previous one
    (once); Ctrl-Home and Ctrl-End load the first and the last page; the table never holds
    more than a page."""
    app = ListApp(450)
    seen: list[tuple[int, int, str, int | None]] = []
    shown: list[int] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        table = app.query_one(PagedTable)

        async def press(*keys: str) -> None:
            await pilot.press(*keys)
            assert table.row_count <= PAGE
            seen.append(
                (table.page.offset, table.position, str(table.border_subtitle), table.current())
            )

        await press()
        await press("ctrl+end")
        await press("down")
        table.go(400)
        await press()
        await press("up")
        await press("down")
        await press("ctrl+home")
        await press("up")
        table.go(195)
        shown.append(table.scrollable_content_region.height - table.header_height)
        await press("pagedown")
        await press("pageup")
        assert str(table.detail()) == "number 195"
        await pilot.press("q")

    run_app(app, scenario, size)
    page = shown[0]
    assert seen == [
        (0, 0, "rows 1–200 of 450", 0),
        (400, 449, "rows 401–450 of 450", 449),
        (400, 449, "rows 401–450 of 450", 449),
        (400, 400, "rows 401–450 of 450", 400),
        (200, 399, "rows 201–400 of 450", 399),
        (400, 400, "rows 401–450 of 450", 400),
        (0, 0, "rows 1–200 of 450", 0),
        (0, 0, "rows 1–200 of 450", 0),
        (200, 195 + page, "rows 201–400 of 450", 195 + page),
        (0, 195, "rows 1–200 of 450", 195),
    ]
    assert app.fetched == [0, 400, 200, 400, 0, 200, 0]


def test_empty_list() -> None:
    app = ListApp(0)
    seen: list[tuple[str, object, str]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        table = app.query_one(PagedTable)
        await pilot.press("down", "ctrl+end", "pagedown", "up", "ctrl+home")
        seen.append((str(table.border_subtitle), table.current(), str(table.detail())))
        await pilot.press("q")

    run_app(app, scenario)
    assert seen == [("no rows", None, "")]


def test_paths_cropped_by_their_beginning() -> None:
    """A path too long for its column loses its beginning, to the width of the terminal."""
    app = ListApp(3, lambda number: "写" * 40 + "/d" * 30 + f"/{number}")
    seen: list[tuple[str, int]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        table = app.query_one(PagedTable)
        await pilot.press("down")
        for size in ((80, 24), (120, 40)):
            await pilot.resize_terminal(*size)
            await pilot.pause()
            seen.append((table.get_row_at(1)[0].plain, table.size.width))
            assert table.cursor_row == 1
        await pilot.press("q")

    run_app(app, scenario)
    full = app.name_of(1)
    for cell, width in seen:
        assert cell.startswith("…") and full.endswith(cell[1:])
        # The flexible column takes the width left by the other one, the padding and a
        # scrollbar (a wide character may leave one cell).
        assert width - 2 - 10 - 2 - 1 <= cell_len(cell) <= width - 2 - 10 - 2
    assert len(seen[1][0]) > len(seen[0][0])


# KEYS AND SIZES ###############################################################


def test_keys_panel(tree: TreeBuilder) -> None:
    catalog = scanned(tree(SIMPLE), ["r"])
    app = TuiApp(str(catalog))
    seen: list[int] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await loaded(pilot)
        for key in ("question_mark", "question_mark", "f1", "escape"):
            await pilot.press(key)
            seen.append(len(screen.query("HelpPanel")))
        await pilot.press("q")

    run_app(app, scenario)
    assert seen == [1, 0, 1, 0]


def test_terminal_too_small(tree: TreeBuilder) -> None:
    """Below 80 × 24, a notice replaces the views until the terminal grows."""
    catalog = scanned(tree(SIMPLE), ["r"])
    app = TuiApp(str(catalog))
    seen: list[tuple[bool, bool]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await loaded(pilot)
        for size in ((79, 24), (80, 24), (80, 23), (120, 40)):
            await pilot.resize_terminal(*size)
            await pilot.pause()
            view, notice = (screen.query_one(name).display for name in ("#view", "#too-small"))
            seen.append((view, notice))
        await pilot.press("q")

    run_app(app, scenario, (79, 24))
    assert seen == [(False, True), (True, False), (False, True), (True, False)]
