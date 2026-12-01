# pylint: disable=too-many-lines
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
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Coroutine, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from conftest import TreeBuilder
from support import Entry, HardLink, Symlink, Unreadable, skip_if_root

import pydfm
from pydfm.browse import ORDERS, PAGE, Browser, Page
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
    from pydfm.tui import (
        Column,
        LoadingScreen,
        OverviewScreen,
        PagedTable,
        PathLine,
        TreeScreen,
        TuiApp,
        WhereScreen,
    )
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


def detail(screen: Screen[Any]) -> str:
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


# THE TREE #####################################################################

TREE: dict[str, Entry] = {
    "r": {
        "A": {"x": b"x" * 100, "y": b"y" * 50},
        "B": {"x": b"x" * 100, "y": b"y" * 50},
        "C": {"x": b"x" * 100, "f": b"f" * 70},  # Redundant: its contents are in A and f1.
        "f1": b"f" * 70,
        "f2": b"f" * 70,
        "solo": b"s" * 30,
        "u": b"unique",
        "h": HardLink("r/u"),
        "e": b"",
        "empty": {},
        "node_modules": {"m.js": b"m" * 40},
        "link": Symlink("A"),
        "p": {".git": {"HEAD": b"ref"}},
        "q": {".git": {"HEAD": b"ref"}},
    }
}
"""Copies, a redundant directory, a unique file, hard links, empty items, an ignored directory
(``node_modules``), a symbolic link, and two copies of a directory holding an atomic unit."""

TREE_ROWS = [  # By size: Size, Unique, Freed, Dup, Flags, Name.
    ["170 B", "0 B", "170 B", "100%", " *R  ", "C/"],
    ["150 B", "0 B", "150 B", "100%", "=*   ", "A/"],
    ["150 B", "0 B", "150 B", "100%", "=*   ", "B/"],
    ["70 B", "0 B", "70 B", "100%", "=*   ", "f1"],
    ["70 B", "0 B", "70 B", "100%", "=*   ", "f2"],
    ["40 B", "0 B", "40 B", "", "   i ", "node_modules/"],
    ["30 B", "30 B", "30 B", "0%", "     ", "solo"],
    ["6 B", "0 B", "0 B", "100%", " *   ", "h"],  # A hard link of u: frees nothing.
    ["6 B", "0 B", "0 B", "100%", " *   ", "u"],
    ["3 B", "0 B", "3 B", "100%", "=*   ", "p/"],
    ["3 B", "0 B", "3 B", "100%", "=*   ", "q/"],
    ["0 B", "0 B", "0 B", "", "   e ", "e"],
    ["0 B", "0 B", "0 B", "", "   e ", "empty/"],
    ["0 B", "0 B", "0 B", "", "     ", "link -> A"],
]

TREE_FIGURES = (
    "Size 698 B in 15 files · Unique 259 B (9 contents) · Freed 692 B · Dup 60% · 1 ignored "
    "entry of 40 B"
)
"""The figures of ``r``: every content is unique to it (the only root), the 6 bytes of the hard
links freed once, the 40 bytes of ``node_modules`` not compared."""


async def tree_view(pilot: Pilot[Any]) -> TreeScreen:
    """Wait until the analysis is loaded, show the tree with ``2``, and return it."""
    await loaded(pilot)
    await pilot.press("2")
    return await showing(pilot, TreeScreen)


async def showing[S: Screen[Any]](pilot: Pilot[Any], kind: type[S]) -> S:
    """Wait until the screen shown is a ``kind``, and return it."""
    await until(pilot, lambda: isinstance(pilot.app.screen, kind))
    await pilot.pause()
    screen = pilot.app.screen
    assert isinstance(screen, kind)
    return screen


def tree_shown(screen: TreeScreen) -> dict[str, Any]:
    """What the tree shows: the path and the figures of its directory, the labels of its
    columns, its rows, the position of the highlighted one, and the line describing it."""
    table = screen.query_one("#tree", PagedTable)
    return {
        "path": screen.query_one("#tree-path", PathLine).path_text.plain,
        "figures": text_of(screen.query_one("#tree-figures", Static)),
        "labels": [str(column.label) for column in table.ordered_columns],
        "rows": cells(table),
        "position": table.position,
        "detail": detail(screen),
    }


def where_shown(screen: WhereScreen) -> dict[str, Any]:
    """What "where else is this?" shows: its entry, the count of the files never hashed, the
    copies and the line describing the highlighted one."""
    table = screen.query_one("#copies", PagedTable)
    count = screen.query_one("#where-count", Static)
    return {
        "entry": text_of(screen.query_one("#where-entry", Static)).split("\n"),
        "count": text_of(count) if displayed(count) else None,
        "rows": cells(table),
        "detail": detail(screen),
    }


@pytest.mark.parametrize("size", SIZES)
def test_tree_view(size: tuple[int, int], tree: TreeBuilder) -> None:
    """The tree opens the single root, shows its children with their figures and flags, and
    above them its path, its figures and the order; ``s`` changes the order, the same row
    highlighted; Right goes into a directory, Left and Backspace up to its parent (above the
    roots: the roots), the row left highlighted; Enter opens a directory, or where else for
    anything else."""
    base = tree(TREE).resolve()
    catalog = scanned(base, ["r"])
    app = TuiApp(str(catalog), rules=Rules(("node_modules",)))
    seen: dict[str, Any] = {}

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await tree_view(pilot)
        seen["first"] = tree_shown(screen)
        seen["orders"] = []
        for _ in ORDERS:
            await pilot.press("s")
            seen["orders"].append(tree_shown(screen))
        await pilot.press("down", "right")  # Into A.
        seen["A"] = tree_shown(screen)
        await pilot.press("left")
        seen["back"] = tree_shown(screen)
        await pilot.press("backspace")
        seen["roots"] = tree_shown(screen)
        await pilot.press("left")
        seen["still"] = tree_shown(screen)
        await pilot.press("enter")
        seen["again"] = tree_shown(screen)
        await pilot.press("ctrl+end", "enter")  # The symbolic link: where else.
        where = await showing(pilot, WhereScreen)
        seen["where"] = where_shown(where)
        await pilot.press("escape")
        seen["closed"] = (await showing(pilot, TreeScreen)) is screen
        await pilot.press("q")

    run_app(app, scenario, size)
    r = quote(str(base / "r"))
    assert seen["first"] == {
        "path": f"{r}/",
        "figures": f"{TREE_FIGURES} · by size",
        "labels": ["Size▼", "Unique", "Freed", "Dup", "Flags", "Name"],
        "rows": TREE_ROWS,
        "position": 0,
        "detail": f"{r}/C/: directory; 170 B in 2 files; every content exists elsewhere: "
        "deleting it loses nothing as of the scans; a redundant directory of the report (each "
        "judged alone)",
    }
    names = {
        "unique": ["solo", "A/", "B/", "C/", "e", "empty/", "f1", "f2", "h"],
        "freed": ["C/", "A/", "B/", "f1", "f2", "node_modules/", "solo", "p/", "q/", "e"],
        "dup": ["A/", "B/", "C/", "f1", "f2", "h", "p/", "q/", "u", "e", "empty/"],
        "name": ["A/", "B/", "C/", "e", "empty/", "f1", "f2", "h", "link -> A"],
        "size": [row[5] for row in TREE_ROWS],
    }
    for order, shown in zip((*ORDERS[1:], ORDERS[0]), seen["orders"], strict=True):
        column = {"size": 0, "unique": 1, "freed": 2, "dup": 3, "name": 5}[order]
        assert shown["labels"][column].endswith("▲" if order == "name" else "▼"), order
        assert [row[5] for row in shown["rows"]][: len(names[order])] == names[order], order
        assert sorted(shown["rows"]) == sorted(TREE_ROWS), order
        assert shown["rows"][shown["position"]][5] == "C/", order  # The same row highlighted.
        assert shown["figures"] == f"{TREE_FIGURES} · by {order}"
    assert [seen["A"][name] for name in ("path", "position", "rows", "detail")] == [
        f"{r}/A/",
        0,
        [
            ["100 B", "0 B", "100 B", "100%", "=*   ", "x"],
            ["50 B", "0 B", "50 B", "100%", "=*   ", "y"],
        ],
        f"{r}/A/x: file; 100 B; an exact copy exists elsewhere",
    ]
    assert (seen["back"]["path"], seen["back"]["position"]) == (f"{r}/", 1)
    assert seen["back"]["detail"].startswith(f"{r}/A/: directory; 150 B in 2 files")
    roots = seen["roots"]
    assert roots["path"] == "The roots of the selection" and roots["position"] == 0
    assert roots["figures"] == "1 root: Size 698 B in 15 files · by size"
    assert len(roots["rows"]) == 1 and shows(roots["rows"][0][5], f"{r}/")
    assert roots["rows"][0][:5] == ["698 B", "259 B", "692 B", "60%", "     "]
    assert seen["still"] == roots and seen["again"] == seen["first"]
    assert seen["where"]["entry"] == [
        f"{r}/link",
        "symlink -> A; symbolic links and special files are only compared within their "
        "directory",
        "Searched in the selection: the whole catalog.",
    ]
    assert seen["where"]["rows"] == [] and seen["where"]["count"] is None
    assert seen["closed"]


def test_tree_pages_of_a_large_directory(tree: TreeBuilder) -> None:
    """A directory of 450 children, by pages of 200 rows: Ctrl-End shows the last page; going
    into the last child and back up lands on its page and row; a change of order keeps it
    highlighted, on its page in the new order."""
    children = {
        f"d{number:03}": {"f": bytes([number % 256, number // 256]) * (number % 7 + 1)}
        for number in range(450)
    }
    base = tree({"r": children}).resolve()
    catalog = scanned(base, ["r"])
    app = TuiApp(str(catalog))
    seen: list[tuple[str, int, str, str]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await tree_view(pilot)
        table = screen.query_one("#tree", PagedTable)

        async def press(*keys: str) -> None:
            await pilot.press(*keys)
            assert table.row_count <= PAGE
            seen.append(
                (
                    screen.query_one("#tree-path", PathLine).path_text.plain,
                    table.position,
                    str(table.border_subtitle),
                    detail(screen).partition(":")[0],
                )
            )

        await press()
        await press("ctrl+end")
        await press("right")
        await press("left")
        for _ in ORDERS:
            await press("s")
        await pilot.press("q")

    run_app(app, scenario)
    r = quote(str(base / "r"))
    # By size: the 2-byte files last (their number a multiple of 7), the last one d448.
    assert seen[:4] == [
        (f"{r}/", 0, "rows 1–200 of 450", f"{r}/d006/"),  # The first of the largest.
        (f"{r}/", 449, "rows 401–450 of 450", f"{r}/d448/"),
        (f"{r}/d448/", 0, "rows 1–1 of 1", f"{r}/d448/f"),
        (f"{r}/", 449, "rows 401–450 of 450", f"{r}/d448/"),
    ]
    # Unique and freed as size (every content unique), dup 0% for all and name: by name.
    assert seen[4:] == [
        (f"{r}/", 449, "rows 401–450 of 450", f"{r}/d448/"),
        (f"{r}/", 449, "rows 401–450 of 450", f"{r}/d448/"),
        (f"{r}/", 448, "rows 401–450 of 450", f"{r}/d448/"),
        (f"{r}/", 448, "rows 401–450 of 450", f"{r}/d448/"),
        (f"{r}/", 449, "rows 401–450 of 450", f"{r}/d448/"),
    ]


@skip_if_root
def test_tree_flags(tree: TreeBuilder) -> None:
    """The flags of the entries not known (``!``, their status after their names), of the
    atomic units and their entries (``U``, ``u``), and of the candidates of a preview
    (``?``)."""
    base = tree(
        {
            "r": {
                "locked": Unreadable({"f": b"f"}),
                "secret": b"s" * 10,
                "twin": b"t" * 10,
                "p": {".git": {"HEAD": b"ref"}},
                "q": {".git": {"HEAD": b"ref"}},
            },
            "v": {"d1": {"a": b"1234"}, "d2": {"a": b"5678"}},
        }
    ).resolve()
    secret = base / "r" / "secret"
    secret.chmod(0)
    try:
        catalog = scanned(base, ["r"])
    finally:
        secret.chmod(0o600)
    preview = base.parent / f"{base.name}-preview.sqlite"
    with Catalog(preview) as opened:
        opened.scan([base / "v"], mode="preview")
    seen: list[list[list[str]]] = []
    details: list[str] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await tree_view(pilot)
        table = screen.query_one("#tree", PagedTable)
        seen.append(cells(table))
        table.go(2)
        await pilot.press("right", "right")  # p/.git
        seen.append(cells(table))
        await pilot.press("backspace")
        details.append(detail(screen))
        await pilot.press("backspace", "backspace")
        seen.append(cells(table))
        details.append(detail(screen))
        await pilot.press("q")

    run_app(TuiApp(str(catalog)), scenario, (120, 40))
    assert seen == [
        [  # By size, then in the order of the tree.
            ["10 B", "0 B", "0 B", "0%", "   ! ", "secret (unreadable)"],
            ["10 B", "10 B", "10 B", "0%", "     ", "twin"],
            ["3 B", "0 B", "3 B", "100%", "=*   ", "p/"],
            ["3 B", "0 B", "3 B", "100%", "=*   ", "q/"],
            ["0 B", "0 B", "0 B", "", "   ! ", "locked/ (unreadable)"],
        ],
        [["3 B", "0 B", "3 B", "100%", "=   u", "HEAD"]],  # Inside a unit: no content.
        [["26 B", "13 B", "16 B", "11%", "   ! ", seen[2][0][5]]],  # Twin and the unit.
    ]
    assert shows(seen[2][0][5], f"{quote(str(base / 'r'))}/")
    p = quote(str(base / "r" / "p"))
    assert details[0] == (
        f"{p}/.git/: directory; 3 B in 1 file; an exact copy exists elsewhere; an atomic unit "
        "(one content, compared whole)"
    )
    assert details[1].startswith(f"{quote(str(base / 'r'))}/: directory; ")
    assert "unreadable" not in details[1] and "contents not fully known" in details[1]
    previewed: list[list[list[str]]] = []

    async def preview_scenario(pilot: Pilot[Any]) -> None:
        screen = await tree_view(pilot)
        table = screen.query_one("#tree", PagedTable)
        previewed.append(cells(table))
        await pilot.press("right")
        previewed.append(cells(table))
        await pilot.press("q")

    run_app(TuiApp(str(preview)), preview_scenario, (120, 40))
    assert previewed == [
        [
            ["4 B", "4 B", "4 B", "0%", "   ? ", "d1/"],
            ["4 B", "4 B", "4 B", "0%", "   ? ", "d2/"],
        ],
        [["4 B", "4 B", "4 B", "0%", "   ? ", "a"]],
    ]


FILE_NAMES = ["[b]x", "a\nb", "写真" * 30, os.fsdecode(b"caf\xe9")]
"""Names to show literally and escaped (see ``WEIRD_NAMES``), without slash."""


def test_tree_shows_names_literally(tree: TreeBuilder) -> None:
    base = tree({"r": {name: b"same" for name in FILE_NAMES}}).resolve()
    catalog = scanned(base, ["r"])
    seen: list[tuple[Text, str]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await tree_view(pilot)
        table = screen.query_one("#tree", PagedTable)
        for row in range(len(FILE_NAMES)):
            seen.append((table.get_row_at(row)[5], detail(screen)))
            await pilot.press("down")
        await pilot.press("q")

    run_app(TuiApp(str(catalog)), scenario)
    names = sorted(FILE_NAMES, key=os.fsencode)  # Equal sizes: in the order of the tree.
    for (cell, shown), name in zip(seen, names, strict=True):
        assert shows(cell.plain, quote(name)) and not cell.spans
        path = quote(str(base / "r" / name))
        assert shown == f"{path}: file; 4 B; an exact copy exists elsewhere"
    assert [cell.plain for cell, _ in seen][:3] == ["[b]x", "a\\nb", "caf\\xe9"]


# WHERE ELSE IS THIS? ##########################################################


def test_where_else(tree: TreeBuilder) -> None:
    """Enter on a file, or ``w`` on a row naming an entry, shows every copy of its contents,
    as ``pydfm where`` lists them; ``w`` on a copy pushes its own; ``t`` on a copy shows it in
    the tree, the screens pushed closed; Escape returns."""
    base = tree(TREE).resolve()
    catalog = scanned(base, ["r"])
    with Catalog(catalog, readonly=True) as opened:
        located = opened.locate([str(base / "r" / name) for name in ("f1", "A")])
    app = TuiApp(str(catalog), [str(base / "r")])
    seen: dict[str, Any] = {}

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await tree_view(pilot)
        screen.query_one("#tree", PagedTable).go(3)  # f1
        await pilot.press("enter")
        seen["f1"] = where_shown(await showing(pilot, WhereScreen))
        await pilot.press("w")
        await until(pilot, lambda: len(pilot.app.screen_stack) == 3)
        seen["C/f"] = where_shown(await showing(pilot, WhereScreen))
        await pilot.press("escape")
        await until(pilot, lambda: len(pilot.app.screen_stack) == 2)
        await pilot.press("down", "t")  # f2, shown in the tree.
        tree_screen = await showing(pilot, TreeScreen)
        seen["stack"] = len(pilot.app.screen_stack)
        seen["f2"] = tree_shown(tree_screen)
        tree_screen.query_one("#tree", PagedTable).go(1)  # A
        await pilot.press("w")
        seen["A"] = where_shown(await showing(pilot, WhereScreen))
        await pilot.press("q")

    run_app(app, scenario, (120, 40))
    r = quote(str(base / "r"))
    assert seen["f1"]["entry"] == [
        f"{r}/f1",
        "file; 70 B; an exact copy exists elsewhere",
        f"Searched in the selection: {r}.",
    ]
    assert [row[0] for row in seen["f1"]["rows"]] == [
        quote(copy.path) for copy in located[0].copies
    ]
    assert seen["f1"]["rows"] == [
        [f"{r}/C/f", "copy", "differ", "yes"],
        [f"{r}/f2", "copy", "differ", "yes"],
    ]
    assert seen["f1"]["detail"] == f"{r}/C/f: an independent copy, names differ"
    assert seen["f1"]["count"] is None
    assert [row[0] for row in seen["C/f"]["rows"]] == [f"{r}/f1", f"{r}/f2"]
    assert seen["stack"] == 1
    assert seen["f2"]["position"] == 4 and seen["f2"]["detail"].startswith(f"{r}/f2: file")
    assert seen["A"]["entry"][:2] == [
        f"{r}/A/",
        "directory; 150 B in 2 files; an exact copy exists elsewhere",
    ]
    assert seen["A"]["rows"] == [[f"{r}/B", "copy", "same", "yes"]]
    assert [copy.path for copy in located[1].copies] == [str(base / "r" / "B")]


def test_where_counts_the_files_never_hashed(
    tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a preview, the files elsewhere never hashed of the sizes of the entry are counted in
    a worker, as ``locate`` counts them; closing the screen cancels the count, and so does
    quitting (the application ends within a second)."""
    base = tree(TREE).resolve()
    catalog = base.parent / f"{base.name}-preview.sqlite"
    with Catalog(catalog) as opened:
        opened.scan([base / "r"], mode="preview")
    with Catalog(catalog, readonly=True) as opened:
        located = opened.locate([str(base / "r" / "f1")])[0]
    assert located.unverified == 2  # f2 and C/f: the same size, other names.
    seen: list[dict[str, Any]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await tree_view(pilot)
        screen.query_one("#tree", PagedTable).go(3)  # f1
        await pilot.press("enter")
        where = await showing(pilot, WhereScreen)
        await until(pilot, lambda: where.where is not None)
        seen.append(where_shown(where))
        await pilot.press("q")

    run_app(TuiApp(str(catalog)), scenario)
    assert seen[0]["entry"][1] == (
        "file; 70 B; some files never hashed (see the issues): its copies are only candidates "
        "with the same sizes and names"
    )
    assert seen[0]["count"] == (
        "+ 2 files elsewhere of the same sizes, never hashed (see the issues): more copies are "
        "possible."
    )
    assert seen[0]["rows"] == []  # No candidate: the same sizes, other names.
    raised: list[BaseException] = []

    def endless(_: Browser, *__: Any, **kwargs: Any) -> Any:
        deadline = time.monotonic() + 20
        try:
            while time.monotonic() < deadline:
                kwargs["hooks"].progress(Progress("where", 12, step=1, total=34))
                time.sleep(0.01)
        except BaseException as error:
            raised.append(error)
            raise
        raise AssertionError("never cancelled")

    monkeypatch.setattr(Browser, "where", endless)
    shown: list[str | None] = []

    async def cancel(pilot: Pilot[Any]) -> None:
        screen = await tree_view(pilot)
        screen.query_one("#tree", PagedTable).go(3)
        for _ in range(2):
            await pilot.press("enter")
            where = await showing(pilot, WhereScreen)
            count = where.query_one("#where-count", Static)
            await until(pilot, lambda: "12 of 34" in text_of(count))  # pylint: disable=W0640
            shown.append(text_of(count))
            if not raised:
                await pilot.press("escape")  # Closing the screen cancels its count.
                await until(pilot, lambda: len(raised) == 1)
                await showing(pilot, TreeScreen)
        await pilot.press("q")

    assert run_app(TuiApp(str(catalog)), cancel) < 1  # Quitting cancels the second one.
    assert [type(error).__name__ for error in raised] == ["_Cancelled", "_Cancelled"]
    assert shown == ["Counting the files never hashed of its sizes elsewhere: 12 of 34…"] * 2


# JUMPS AND OUTSIDE INTERACTIONS ###############################################


def test_overview_opens_entries(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """Enter on a root opens it in the tree, on a directory holding ignored entries too; on an
    issue it shows its entry in the tree, or says that it names none; ``t`` shows a root
    among the roots; ``w`` shows where else a root is; the keys of an entry are hidden on the
    findings."""
    base = tree(OVERVIEW).resolve()
    catalog = scanned(base, ["r"], exclude=["*.tmp"])
    paths = [str(base / "r"), str(base / "nowhere")]
    app = TuiApp(str(catalog), paths, rules=Rules(("node_modules",)))
    notices: list[str] = []
    monkeypatch.setattr(app, "notify", lambda message, **_: notices.append(message))
    seen: dict[str, Any] = {}

    async def overview(pilot: Pilot[Any], table: str, row: int = 0) -> PagedTable[Any]:
        """Show the overview, the row ``row`` of its list ``table`` highlighted."""
        await pilot.press("1")
        screen = await showing(pilot, OverviewScreen)
        found = screen.query_one(f"#{table}", PagedTable)
        found.focus()
        found.go(row)
        await pilot.pause()
        return found

    async def scenario(pilot: Pilot[Any]) -> None:
        await loaded(pilot)
        await pilot.press("enter")  # The root r.
        seen["root"] = tree_shown(await showing(pilot, TreeScreen))
        await overview(pilot, "roots", 1)
        await pilot.press("enter")  # Not scanned: no entry.
        seen["not scanned"] = (type(pilot.app.screen).__name__, list(notices))
        await overview(pilot, "issues", 1)  # The first entry excluded, v.tmp.
        await pilot.press("enter")
        seen["issue"] = tree_shown(await showing(pilot, TreeScreen))
        await overview(pilot, "ignored")
        await pilot.press("enter")
        seen["ignored"] = tree_shown(await showing(pilot, TreeScreen))
        await overview(pilot, "roots")
        await pilot.press("t")
        seen["t"] = tree_shown(await showing(pilot, TreeScreen))
        await overview(pilot, "roots")
        await pilot.press("w")
        seen["w"] = where_shown(await showing(pilot, WhereScreen))
        await pilot.press("escape")
        findings = await overview(pilot, "findings")
        await pilot.press("w", "t", "c", "o", "enter")
        seen["findings"] = (pilot.app.screen, len(pilot.app.screen_stack), list(notices))
        assert pilot.app.screen.focused is findings
        await pilot.press("q")

    run_app(app, scenario, (120, 40))
    r = quote(str(base / "r"))
    assert seen["root"]["path"] == f"{r}/" and seen["root"]["position"] == 0
    assert seen["not scanned"] == ("OverviewScreen", ["This row names no entry of the analysis."])
    assert seen["issue"]["path"] == f"{r}/"
    assert seen["issue"]["rows"][seen["issue"]["position"]][5] == "v.tmp (excluded)"
    assert seen["issue"]["detail"] == (
        f"{r}/v.tmp: unknown; excluded: matches '*.tmp'; contents not fully known (see the "
        "issues): the figures are those of the known part, and no copy can be claimed"
    )
    assert seen["ignored"]["path"] == f"{r}/"
    assert seen["t"]["path"] == "The roots of the selection" and seen["t"]["position"] == 0
    assert seen["w"]["entry"][0] == f"{r}/" and seen["w"]["rows"] == []
    screen, stack, final = seen["findings"]
    assert isinstance(screen, OverviewScreen) and stack == 1 and len(final) == 1


@pytest.mark.parametrize("name", ["plain", "a\nb", os.fsdecode(b"caf\xe9"), "zero\u200bwidth"])
def test_copy_path(name: str, tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """``c`` copies the path of the entry (OSC 52) only when it is printable: an exact path,
    nothing that a shell would run when pasted; otherwise it refuses, saying why."""
    base = tree({"r": {name: b"x"}}).resolve()
    catalog = scanned(base, ["r"])
    app = TuiApp(str(catalog))
    copied: list[str] = []
    notices: list[str] = []
    monkeypatch.setattr(app, "copy_to_clipboard", copied.append)
    monkeypatch.setattr(app, "notify", lambda message, **_: notices.append(message))

    async def scenario(pilot: Pilot[Any]) -> None:
        await tree_view(pilot)
        await pilot.press("c")
        await pilot.press("q")

    run_app(app, scenario)
    if name == "plain":
        assert copied == [str(base / "r" / name)]
        assert notices == [pydfm.tui._COPIED]  # pylint: disable=protected-access
    else:
        assert not copied
        assert notices == [pydfm.tui._NOT_COPIED]  # pylint: disable=protected-access


class Spawned:
    """The processes that ``subprocess.Popen`` would have started."""

    def __init__(self, error: OSError | None = None) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.error = error

    def __call__(self, args: list[str], **kwargs: Any) -> "Spawned":
        if self.error is not None:
            raise self.error
        self.calls.append((args, kwargs))
        return self

    def wait(self) -> int:
        """The process ended."""
        return 0


OPENED = {
    "stdin": subprocess.DEVNULL,
    "stdout": subprocess.DEVNULL,
    "stderr": subprocess.DEVNULL,
    "start_new_session": True,
}


def test_open_directory(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """``o`` opens in the file manager the directory of the entry (itself, or the parent of a
    file) with xdg-open, detached; it refuses without a graphical session, when the root is
    not mounted, when the path is no longer a directory, or when xdg-open cannot be run."""
    base = tree({"r": {"A": {"x": b"x"}, "B": {"y": b"y"}, "f": b"f"}, "s": {"g": b"g"}})
    base = base.resolve()
    catalog = scanned(base, ["r", "s"])
    (base / "s").rename(base / "unplugged")  # Not mounted at the path of its scan now.
    (base / "r" / "B" / "y").unlink()
    (base / "r" / "B").rmdir()
    (base / "r" / "B").write_bytes(b"no longer a directory")
    spawned = Spawned()
    monkeypatch.setattr(subprocess, "Popen", spawned)
    notices: list[str] = []
    runs: list[tuple[dict[str, str], tuple[str, ...]]] = [
        ({}, ("o",)),  # A, without graphical session.
        ({"DISPLAY": ":0"}, ("o", "down", "o", "down", "o")),  # A, B, f.
        ({"WAYLAND_DISPLAY": "wayland-0"}, ("o", "backspace", "down", "o")),  # A, the root s.
    ]
    for environment, keys in runs:
        for variable in ("DISPLAY", "WAYLAND_DISPLAY"):
            monkeypatch.delenv(variable, raising=False)
        for variable, value in environment.items():
            monkeypatch.setenv(variable, value)
        app = TuiApp(str(catalog))
        monkeypatch.setattr(app, "notify", lambda message, **_: notices.append(message))

        async def scenario(pilot: Pilot[Any], keys: tuple[str, ...] = keys) -> None:
            await loaded(pilot)
            await pilot.press("2")
            screen = await showing(pilot, TreeScreen)
            screen.go_to(screen.browser.entry_of(str(base / "r")))
            await pilot.pause()
            await pilot.press(*keys)
            await pilot.press("q")

        run_app(app, scenario, (120, 40))
    assert [call[0] for call in spawned.calls] == [
        ["xdg-open", str(base / "r" / "A")],
        ["xdg-open", str(base / "r")],  # The directory of the file f.
        ["xdg-open", str(base / "r" / "A")],
    ]
    assert all(call[1] == OPENED for call in spawned.calls)
    assert notices == [
        "Directory not opened: no graphical session (neither DISPLAY nor WAYLAND_DISPLAY is "
        "set).",
        "Opening the directory in the file manager.",
        "Directory not opened: it is no longer a directory.",
        "Opening the directory of the file in the file manager.",
        "Opening the directory in the file manager.",
        "Directory not opened: its volume is not mounted at the path of its scan.",
    ]
    notices.clear()
    monkeypatch.setattr(subprocess, "Popen", Spawned(FileNotFoundError(2, "No such file")))
    app = TuiApp(str(catalog))
    monkeypatch.setattr(app, "notify", lambda message, **_: notices.append(message))

    async def missing(pilot: Pilot[Any]) -> None:
        await loaded(pilot)
        await pilot.press("2")
        screen = await showing(pilot, TreeScreen)
        screen.go_to(screen.browser.entry_of(str(base / "r")))
        await pilot.pause()
        await pilot.press("o", "q")

    run_app(app, missing)
    assert notices == [
        "Directory not opened: xdg-open cannot be run (No such file: apt install xdg-utils)."
    ]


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
