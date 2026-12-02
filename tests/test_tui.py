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
import itertools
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
from pydfm.browse import CHANGES, ORDERS, PAGE, SECTIONS, Browser, Page
from pydfm.catalog import Catalog, CatalogError
from pydfm.cli import main
from pydfm.compare import compare, similar
from pydfm.core import Analysis
from pydfm.report import (
    comparison_to_json,
    format_size,
    quote,
    similar_to_json,
    summary_lines,
    to_json,
)
from pydfm.rules import Rules
from pydfm.scan import Progress

try:
    from rich.cells import cell_len
    from rich.text import Text
    from textual.app import App, ComposeResult
    from textual.pilot import Pilot
    from textual.screen import Screen
    from textual.widget import Widget
    from textual.widgets import Checkbox, Input, ProgressBar, Select, Static

    import pydfm.tui  # pylint: disable=ungrouped-imports
    from pydfm.tui import (
        Column,
        DifferencesScreen,
        GroupScreen,
        GroupsScreen,
        LoadingScreen,
        OverviewScreen,
        PagedTable,
        PathLine,
        RedundantDirectoryScreen,
        RedundantScreen,
        SimilarScreen,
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
    """Whether ``cell`` shows ``text``, each of its lines maybe cropped by its beginning."""
    lines, wanted = cell.split("\n"), text.split("\n")
    return len(lines) == len(wanted) and all(
        line == want or (line.startswith("…") and want.endswith(line[1:]))
        for line, want in zip(lines, wanted)
    )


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


# GROUPS #######################################################################

X, Y, Z, F = b"x" * 100, b"y" * 50, b"z" * 300, b"f" * 70

GROUPS: dict[str, Entry] = {
    "r": {
        "A": {"x": X, "y": Y, "sub": {"z": Z}, "node_modules": {"m.js": b"m1"}},
        "B": {"x": X, "y": Y, "sub": {"z": Z}, "node_modules": {"m.js": b"m22"}},
        "C": {"x": X, "f": F},
        "E": {"z": Z},
        "f1": F,
        "f1-link": HardLink("r/f1"),
        "f2": F,
        "ref.txt": b"ref",
        "repo.git": {"HEAD": b"ref"},
        "s": {"repo.git": {"HEAD": b"ref"}},
        "u": b"unique",
        "h": HardLink("r/u"),
    }
}
"""Groups of every kind (the rule ignoring ``node_modules``): duplicated directories holding
ignored entries (A, B), with a copy implied by them (A/sub, E; B/sub), and atomic units (the
``repo.git``); duplicated files whose names differ, one with a hard link (C/f, f1, f2), with a
copy implied by A and B (A/x, C/x; B/x), inside the units (ref.txt and the HEAD files); two sets
of hard links."""

GROUPS_RULES = Rules(("node_modules",))


def group_rows(r: str) -> dict[str, list[list[str]]]:
    """The rows of each section of the groups of ``GROUPS`` (``r``: the path of its root)."""
    return {
        "directories": [
            ["450 B", "450 B", "2", "3", "same", f"{r}/A/"],
            ["300 B", "300 B", "2 +1", "1", "same", f"{r}/A/sub/"],
            ["3 B", "3 B", "2", "1", "same", f"{r}/repo.git/"],
        ],
        "files": [
            ["140 B", "70 B", "3", "", "differ", f"{r}/C/f"],
            ["100 B", "100 B", "2 +1", "", "same", f"{r}/A/x"],
            ["3 B", "3 B", "2 +1", "", "differ", f"{r}/ref.txt"],
        ],
        "inside": [],
        "unverified": [],
        "hard-links": [["70 B", "2", f"{r}/f1"], ["6 B", "2", f"{r}/h"]],
    }


def uncropped(rows: list[list[str]], expected: list[list[str]]) -> list[list[str]]:
    """``rows`` with each cell showing a text of ``expected`` cropped by its beginning replaced
    by that text (to compare them with a readable difference)."""
    empty: list[str] = []
    pairs = itertools.zip_longest(rows, expected, fillvalue=empty)
    return [
        [want if shows(cell, want) else cell for cell, want in zip(row, wants)] + row[len(wants) :]
        for row, wants in pairs
    ]


def entry_at(browser: Browser, path: Path) -> int:
    """The entry of the analysis at ``path``."""
    found = browser.entry_of(str(path))
    assert found is not None
    return found


def groups_shown(screen: GroupsScreen) -> dict[str, Any]:
    """What the groups view shows: its section, whether its names are a field, the labels of
    its columns, its rows, the bottom line of the list and the line describing the highlighted
    row."""
    table = screen.query_one("#groups", PagedTable)
    return {
        "section": screen.query_one("#section", Select).value,
        "names": not screen.query_one("#names", Select).disabled,
        "labels": [str(column.label) for column in table.ordered_columns],
        "rows": cells(table),
        "subtitle": str(table.border_subtitle),
        "detail": detail(screen),
    }


def group_shown(screen: GroupScreen) -> dict[str, Any]:
    """What the screen of a group shows: its head, its rows, the highlighted one, and the line
    describing it."""
    table = screen.query_one("#members", PagedTable)
    return {
        "head": text_of(screen.query_one("#group-head", Static)).split("\n"),
        "rows": cells(table),
        "position": table.position,
        "detail": detail(screen),
    }


def json_sections(analysis: Analysis) -> dict[str, list[str]]:
    """The path of the first copy of each group of each section, from the JSON report."""
    firsts: dict[str, list[str]] = {name: [] for name in SECTIONS}
    for group in to_json(analysis)["groups"]:
        if not group["verified"]:
            section = "unverified"
        elif group["inside_duplicate"]:
            section = "inside"
        else:
            section = "directories" if group["kind"] == "directory" else "files"
        firsts[section].append(group["members"][0]["path"])
    firsts["hard-links"] = [links["paths"][0] for links in to_json(analysis)["hard_links"]]
    return firsts


@pytest.mark.parametrize("size", SIZES)
def test_groups_view(size: tuple[int, int], tree: TreeBuilder) -> None:
    """``3`` shows the groups of the first section, as in the report, the list focused; ``]``
    and ``[`` go through the sections (the field of the section following), the hard links in
    columns of their own, without the field of the names; the line under the list describes
    the group highlighted."""
    base = tree(GROUPS).resolve()
    app = TuiApp(str(scanned(base, ["r"])), rules=GROUPS_RULES)
    seen: dict[str, Any] = {}

    async def scenario(pilot: Pilot[Any]) -> None:
        await loaded(pilot)
        await pilot.press("3")
        screen = await showing(pilot, GroupsScreen)
        seen["analysis"] = screen.browser.analysis
        seen["focused"] = screen.focused
        seen["sections"] = [groups_shown(screen)]
        for _ in SECTIONS:
            await pilot.press("right_square_bracket")
            seen["sections"].append(groups_shown(screen))
        await pilot.press("left_square_bracket")
        seen["back"] = groups_shown(screen)
        await pilot.press("q")

    run_app(app, scenario, size)
    r = quote(str(base / "r"))
    expected = group_rows(r)
    shown = seen["sections"]
    assert [view["section"] for view in shown] == [*SECTIONS, SECTIONS[0]]
    assert seen["focused"] is not None and seen["focused"].id == "groups"
    for view in shown:
        rows = expected[view["section"]]
        assert uncropped(view["rows"], rows) == rows, view["section"]
        assert view["subtitle"] == (f"rows 1–{len(rows)} of {len(rows)}" if rows else "no rows")
        assert view["names"] == (view["section"] != "hard-links")
    for name, paths in json_sections(seen["analysis"]).items():  # As in the JSON report.
        slash = "/" if name == "directories" else ""
        assert [row[-1] for row in expected[name]] == [quote(path) + slash for path in paths]
    assert shown[0]["labels"] == ["Recoverable", "Size", "Copies", "Files", "Names", "First copy"]
    assert shown[4]["labels"] == ["Size", "Paths", "First path"]
    assert shown[0]["detail"] == (
        f"{r}/A/: 2 copies of 450 B (3 files each); identical except ignored entries, names "
        "identical; up to 450 B recoverable by keeping one copy"
    )
    assert shown[1]["detail"] == (
        f"{r}/C/f: 3 copies of 70 B; names differ; up to 140 B recoverable by keeping one copy"
    )
    assert shown[4]["detail"] == (
        f"{r}/f1: 2 hard links of 70 B: the same data under several paths, nothing to recover "
        "by deleting one of them"
    )
    assert seen["back"] == shown[4]


async def files_groups(pilot: Pilot[Any]) -> GroupsScreen:
    """Wait until the analysis is loaded, show the groups of files, and return the view."""
    await loaded(pilot)
    await pilot.press("3")
    screen = await showing(pilot, GroupsScreen)
    screen.show_section("files")
    await pilot.pause()
    return screen


def test_groups_min_size_and_names(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fields of the minimum size (the printable keys typed into it, Enter applying it, an
    invalid size refused) and of the names filter the groups as the browser does; Tab moves to
    the fields, Escape back to the list; the line under the list describes the field
    focused."""
    base = tree(GROUPS).resolve()
    app = TuiApp(str(scanned(base, ["r"])), rules=GROUPS_RULES)
    notices: list[str] = []
    monkeypatch.setattr(app, "notify", lambda message, **_: notices.append(message))
    seen: dict[str, Any] = {}

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await files_groups(pilot)
        table = screen.query_one("#groups", PagedTable)
        field = screen.query_one("#min-size", Input)
        await pilot.press("tab")
        seen["tab"] = (screen.focused, detail(screen))
        field.focus()
        await pilot.press("1", "q", "enter")  # Typed into the field: neither a view nor quit.
        seen["invalid"] = (field.value, list(notices))
        await pilot.press("backspace", "0", "0", "enter")
        seen["min size"] = (cells(table), detail(screen), type(pilot.app.screen).__name__)
        await pilot.press("escape")
        seen["escape"] = screen.focused
        field.value = ""
        field.focus()
        await pilot.press("enter")
        screen.query_one("#names", Select).focus()
        await pilot.press("enter", "down", "down", "enter")  # Names that differ.
        seen["names"] = (screen.names, cells(table))
        screen.query_one("#names", Select).value = "identical"
        await pilot.pause()
        seen["identical"] = cells(table)
        await pilot.press("q")

    run_app(app, scenario, (120, 40))
    files = group_rows(quote(str(base / "r")))["files"]
    focused, shown = seen["tab"]
    assert focused.id == "section" and shown.startswith("The section of the groups, as in the")
    assert seen["invalid"] == ("1q", [pydfm.tui._INVALID_SIZE])  # pylint: disable=W0212
    rows, shown, screen = seen["min size"]
    assert uncropped(rows, files[1:2]) == files[1:2]  # Copies of 100 bytes at least.
    assert shown.startswith("The minimum size of one copy") and screen == "GroupsScreen"
    assert seen["escape"] is not None and seen["escape"].id == "groups"
    names, rows = seen["names"]
    assert names == "differ" and uncropped(rows, [files[0], files[2]]) == [files[0], files[2]]
    assert uncropped(seen["identical"], files[1:2]) == files[1:2]


def test_groups_under_the_tree(tree: TreeBuilder) -> None:
    """ "Under the directory of the tree" lists the groups with a copy at or below the directory
    that the tree shows, followed when the tree shows another one (above the roots: every
    group), the directory named above the list."""
    base = tree(GROUPS).resolve()
    app = TuiApp(str(scanned(base, ["r"])), rules=GROUPS_RULES)
    seen: list[tuple[list[list[str]], str, bool]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await files_groups(pilot)
        table = screen.query_one("#groups", PagedTable)
        under = screen.query_one("#under-path", PathLine)
        await app.show_in_tree(entry_at(screen.browser, base / "r" / "C"), inside=True)
        await pilot.press("3")
        await showing(pilot, GroupsScreen)
        screen.query_one("#under", Checkbox).focus()
        for keys in (["space"], ["2", "backspace", "3"], ["2", "backspace", "3"], ["space"]):
            await pilot.press(*keys)  # On, the tree up to r, above the roots, off.
            await showing(pilot, GroupsScreen)
            seen.append((cells(table), under.path_text.plain, displayed(under)))
        await pilot.press("q")

    run_app(app, scenario, (120, 40))
    r = quote(str(base / "r"))
    files = group_rows(r)["files"]
    roots = "Under the roots of the selection: every row"
    expected = [
        (files[:2], f"Under {r}/C/", True),  # C/f and C/x: their groups.
        (files, f"Under {r}/", True),
        (files, roots, True),
        (files, roots, False),
    ]
    assert [
        (uncropped(rows, want[0]), path, shown)
        for (rows, path, shown), want in zip(seen, expected, strict=True)
    ] == expected


def test_group_screen(tree: TreeBuilder) -> None:
    """Enter on a group shows its members, each followed by the other paths of its data, with
    their mounted state and notes (ignored entries, units), and its implied copies; Enter on a
    member opens it, ``t`` shows it in the tree; a set of hard links lists its paths."""
    base = tree(GROUPS).resolve()
    catalog = scanned(base, ["r"])
    app = TuiApp(str(catalog), rules=GROUPS_RULES)
    seen: dict[object, Any] = {}

    async def group(pilot: Pilot[Any], section: str, row: int) -> GroupScreen:
        """Open the group ``row`` of ``section``."""
        await app.show_groups(section)
        screen = await showing(pilot, GroupsScreen)
        screen.query_one("#groups", PagedTable).go(row)
        await pilot.press("enter")
        return await showing(pilot, GroupScreen)

    async def scenario(pilot: Pilot[Any]) -> None:
        await loaded(pilot)
        for section, row in [("directories", 0), ("directories", 2), ("files", 0), ("files", 2)]:
            seen[section, row] = group_shown(await group(pilot, section, row))
        seen["links"] = group_shown(await group(pilot, "hard-links", 0))
        screen = await group(pilot, "files", 0)
        screen.query_one("#members", PagedTable).go(2)  # f1-link
        await pilot.pause()
        seen["linked"] = detail(screen)
        await pilot.press("enter")  # A file: where else.
        seen["where"] = where_shown(await showing(pilot, WhereScreen))
        await pilot.press("escape")
        await showing(pilot, GroupScreen)
        await pilot.press("t")
        seen["tree"] = tree_shown(await showing(pilot, TreeScreen))
        await pilot.press("3")
        seen["back"] = type(await showing(pilot, GroupScreen)).__name__
        await pilot.press("q")

    run_app(app, scenario, (120, 40))
    r = quote(str(base / "r"))
    assert seen["directories", 0]["head"] == [
        "Duplicated directories",
        "2 copies of 450 B (3 files each); identical except ignored entries, names identical; "
        "up to 450 B recoverable by keeping one copy.",
    ]
    rows = [[f"{r}/A/", "copy", "yes", "+1 ignored"], [f"{r}/B/", "copy", "yes", "+1 ignored"]]
    assert uncropped(seen["directories", 0]["rows"], rows) == rows
    assert seen["directories", 0]["detail"] == (
        f"{r}/A/: a copy; holds 1 ignored entry of 2 B (the copies are identical except these "
        "entries)"
    )
    assert seen["directories", 2]["head"][1] == (
        "2 copies of 3 B (1 file each); names identical; up to 3 B recoverable by keeping one "
        "copy."
    )
    rows = [[f"{r}/repo.git/", "copy", "yes", "unit"], [f"{r}/s/repo.git/", "copy", "yes", "unit"]]
    assert uncropped(seen["directories", 2]["rows"], rows) == rows
    assert seen["directories", 2]["detail"] == (
        f"{r}/repo.git/: a copy; an atomic unit (one content, compared whole)"
    )
    assert seen["files", 0]["head"] == [
        "Duplicated files",
        "3 copies of 70 B; names differ; up to 140 B recoverable by keeping one copy.",
    ]
    rows = [
        [f"{r}/C/f", "copy", "yes", ""],
        [f"{r}/f1", "copy", "yes", ""],
        [f"{r}/f1-link", "linked", "yes", ""],
        [f"{r}/f2", "copy", "yes", ""],
    ]
    assert uncropped(seen["files", 0]["rows"], rows) == rows
    assert seen["linked"] == (
        f"{r}/f1-link: the same data as {r}/f1 (a hard link): deleting one of them frees nothing"
    )
    assert seen["files", 2]["head"][1] == (
        "2 copies of 3 B; names differ; + 1 more copy inside the copies of duplicated parent "
        "directories; up to 3 B recoverable by keeping one copy."
    )
    rows = [
        [f"{r}/ref.txt", "copy", "yes", ""],
        [f"{r}/repo.git/HEAD", "copy", "yes", "inside unit"],
    ]
    assert uncropped(seen["files", 2]["rows"], rows) == rows
    assert seen["links"]["head"] == [
        "Hard links",
        "2 hard links of 70 B: the same data under several paths, nothing to recover by deleting "
        "one of them.",
    ]
    rows = [[f"{r}/f1", "yes"], [f"{r}/f1-link", "yes"]]
    assert uncropped(seen["links"]["rows"], rows) == rows
    assert seen["where"]["entry"][0] == f"{r}/f1-link"
    assert [row[0] for row in seen["where"]["rows"]] == [f"{r}/C/f", f"{r}/f1", f"{r}/f2"]
    assert seen["tree"]["path"] == f"{r}/"
    assert seen["tree"]["rows"][seen["tree"]["position"]][5] == "f1-link"
    assert seen["back"] == "GroupScreen"  # The screen pushed on the groups view stays.


def test_group_screen_of_candidates_and_unmounted_copies(tree: TreeBuilder) -> None:
    """The group of candidates (a preview) says that they are not verified; the copies of a
    volume no longer at the path of its scan are not mounted."""
    base = tree({"r": {"x": X, "d": {"x": X}}, "s": {"x": X, "d": {"x": X}}}).resolve()
    catalog = base.parent / f"{base.name}-preview.sqlite"
    with Catalog(catalog) as opened:
        opened.scan([base / "r"], mode="preview")
    other = scanned(base, ["r", "s"])
    (base / "s").rename(base / "unplugged")
    seen: list[dict[str, Any]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        await loaded(pilot)
        await pilot.press("3")
        screen = await showing(pilot, GroupsScreen)
        section = "unverified" if screen.browser.sections()[3].count else "directories"
        screen.show_section(section)
        await pilot.pause()
        await pilot.press("enter")
        seen.append(group_shown(await showing(pilot, GroupScreen)))
        await pilot.press("q")

    run_app(TuiApp(str(catalog)), scenario, (120, 40))
    run_app(TuiApp(str(other)), scenario, (120, 40))
    assert len(seen) == 2
    assert seen[0]["head"][0] == "Candidates, not verified"
    assert seen[0]["head"][1].endswith(
        "; candidates, not verified: the same sizes and names, never hashed (see the issues)."
    )
    r, s = quote(str(base / "r")), quote(str(base / "s"))
    rows = [[f"{r}/", "copy", "yes", ""], [f"{s}/", "copy", "no", ""]]
    assert uncropped(seen[1]["rows"], rows) == rows


def test_group_key(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """``g`` on a row naming an entry shows its group, the row of the entry highlighted when
    listed, and how the entry belongs to it (a copy, the same data as one, a copy implied, or
    inside one); it says why when there is none, and when it is the group shown."""
    base = tree(GROUPS).resolve()
    catalog = scanned(base, ["r"])
    app = TuiApp(str(catalog), rules=GROUPS_RULES)
    notices: list[str] = []
    monkeypatch.setattr(app, "notify", lambda message, **_: notices.append(message))
    seen: dict[str, Any] = {}
    asked = ["B", "B/y", "B/sub", "f1-link", "s/repo.git/HEAD", "u", "A/node_modules"]

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await tree_view(pilot)
        browser = screen.browser
        for path in asked:
            await app.show_in_tree(entry_at(browser, base / "r" / path))
            await pilot.pause()
            await pilot.press("g")
            await pilot.pause()
            if isinstance(pilot.app.screen, GroupScreen):
                seen[path] = group_shown(pilot.app.screen)
            else:
                seen[path] = notices[-1]
        await app.show_in_tree(entry_at(browser, base / "r" / "B"))
        await pilot.press("g")
        await showing(pilot, GroupScreen)
        await pilot.press("g")  # On the row of B, in its group.
        seen["again"] = (notices[-1], len(pilot.app.screen_stack))
        await pilot.press("q")

    run_app(app, scenario, (120, 40))
    r = quote(str(base / "r"))
    assert seen["B"]["head"][2] == f"Asked: {r}/B/: a copy listed (highlighted)."
    assert seen["B"]["position"] == 1 and seen["B"]["detail"].startswith(f"{r}/B/: a copy")
    assert seen["B/y"]["head"][2] == (
        f"Asked: {r}/B/y: inside {r}/B/, a copy listed (highlighted)."
    )
    assert seen["B/y"]["position"] == 1
    assert seen["B/sub"]["head"] == [
        "Duplicated directories",
        "2 copies of 300 B (1 file each); names identical; + 1 more copy inside the copies of "
        "duplicated parent directories; up to 300 B recoverable by keeping one copy.",
        f"Asked: {r}/B/sub/: a further copy, implied by the copies of a duplicated parent "
        "directory (not listed).",
    ]
    assert seen["B/sub"]["position"] == 0
    assert seen["f1-link"]["head"][2] == (
        f"Asked: {r}/f1-link: the same data as a copy listed (highlighted)."
    )
    assert seen["f1-link"]["position"] == 2
    assert seen["s/repo.git/HEAD"]["head"][2] == (
        f"Asked: {r}/s/repo.git/HEAD: a further copy, implied by the copies of a duplicated "
        "parent directory (not listed)."
    )
    assert seen["u"] == (
        "No group: no independent copy of it exists in the selection (where else: w)."
    )
    assert seen["A/node_modules"] == (
        "No group: ignored by the rules: analyzed as if deleted, never a copy."
    )
    assert seen["again"] == ("This is its group.", 2)


# REDUNDANT DIRECTORIES ########################################################

BIG = b"b" * 1000

REDUNDANT: dict[str, Entry] = {
    "r": {
        "A": {"x": X, "y": Y},
        "C": {"x": X, "f": F},
        "D": {"big": BIG, "tiny": b"t", "hollow": {}},
        "W": {"a": b"a" * 400, "b": b"b" * 300, "c": b"c" * 200, "d": b"d" * 100},
        "W1": {"a": b"a" * 400},
        "W2": {"b": b"b" * 300},
        "W3": {"c": b"c" * 200},
        "W4": {"d": b"d" * 100},
        "big-copy": BIG,
        "f1": F,
    }
}
"""Redundant directories: all of the contents of C, W and W1 to W4 exist elsewhere (those of W
in four directories), almost all of those of D (a byte and an empty directory found nowhere
else)."""


def redundant_shown(screen: RedundantDirectoryScreen) -> dict[str, Any]:
    """What the screen of a redundant directory shows: its head, its witnesses, the line of the
    others, its contents found nowhere else."""
    other = screen.query_one("#other-witnesses", Static)
    return {
        "head": text_of(screen.query_one("#redundant-head", Static)).split("\n"),
        "witnesses": cells(screen.query_one("#witnesses", PagedTable)),
        "other": text_of(other) if displayed(other) else None,
        "unique": cells(screen.query_one("#unique", PagedTable)),
        "detail": detail(screen),
    }


@pytest.mark.parametrize("size", SIZES)
def test_redundant_view(size: tuple[int, int], tree: TreeBuilder) -> None:
    """``4`` shows the redundant directories as in the report; Enter opens one: its witnesses,
    the others counted, its contents found nowhere else, the warning that each one is judged
    alone."""
    base = tree(REDUNDANT).resolve()
    catalog = scanned(base, ["r"])
    with Catalog(catalog, readonly=True) as opened:
        analysis = opened.analyze(None)
    app = TuiApp(str(catalog))
    seen: dict[object, Any] = {}

    async def scenario(pilot: Pilot[Any]) -> None:
        await loaded(pilot)
        await pilot.press("4")
        screen = await showing(pilot, RedundantScreen)
        table = screen.query_one("#redundant", PagedTable)
        seen["rows"] = cells(table)
        seen["note"] = text_of(screen.query_one("#redundant-note", Static))
        seen["detail"] = detail(screen)
        for row in (0, 6):  # W, then D.
            table.go(row)
            await pilot.press("enter")
            seen[row] = redundant_shown(await showing(pilot, RedundantDirectoryScreen))
            await pilot.press("escape")
            await showing(pilot, RedundantScreen)
        await pilot.press("q")

    run_app(app, scenario, size)
    r = quote(str(base / "r"))
    rows = [
        ["1000 B", "1000 B", "0 B", "4", f"{r}/W/"],
        ["400 B", "400 B", "0 B", "1", f"{r}/W1/"],
        ["300 B", "300 B", "0 B", "1", f"{r}/W2/"],
        ["200 B", "200 B", "0 B", "1", f"{r}/W3/"],
        ["170 B", "170 B", "0 B", "2", f"{r}/C/"],
        ["100 B", "100 B", "0 B", "1", f"{r}/W4/"],
        ["1001 B", "1001 B", "1 B", "1", f"{r}/D/"],
    ]
    assert uncropped(seen["rows"], rows) == rows
    assert [row[-1] for row in rows] == [
        quote(item["path"]) + "/" for item in to_json(analysis)["redundant"]
    ]
    assert seen["note"] == (
        "Each directory is judged alone: deleting several of them can lose data, as their "
        "copies may be in each other."
    )
    assert seen["detail"] == (
        f"{r}/W/: 1000 B in 4 files; all of its contents exist elsewhere, without being an exact "
        "copy; deleting it frees 1000 B"
    )
    w = seen[0]
    assert w["head"] == [
        f"{r}/W/",
        "1000 B in 4 files; all of its contents exist elsewhere, without being an exact copy; "
        "deleting it frees 1000 B.",
        seen["note"],
    ]
    witnesses = [
        [f"{r}/W1/", "400 B", "40%", "yes"],
        [f"{r}/W2/", "300 B", "30%", "yes"],
        [f"{r}/W3/", "200 B", "20%", "yes"],
    ]
    assert uncropped(w["witnesses"], witnesses) == witnesses
    assert w["other"] == "+ copies in 1 more directory" and w["unique"] == []
    assert w["detail"] == f"{r}/W1/: holds copies of 40% of its bytes (400 B)"
    d = seen[6]
    assert d["head"][1] == (
        "1001 B in 2 files; 2 contents found nowhere else (1 B), the others elsewhere; deleting "
        "it frees 1001 B."
    )
    assert uncropped(d["witnesses"], [[f"{r}/", "1000 B", "99%", "yes"]]) == [
        [f"{r}/", "1000 B", "99%", "yes"]
    ]
    assert d["other"] is None
    unique = [["file", "1 B", f"{r}/D/tiny"], ["empty dir", "0 B", f"{r}/D/hollow/"]]
    assert uncropped(d["unique"], unique) == unique


def test_redundant_jumps_and_filter(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """``t`` on a witness shows it in the tree, ``g`` on a content found nowhere else says that
    it has no group; "under the directory of the tree" lists the redundant directories at or
    below it."""
    base = tree(REDUNDANT).resolve()
    app = TuiApp(str(scanned(base, ["r"])))
    notices: list[str] = []
    monkeypatch.setattr(app, "notify", lambda message, **_: notices.append(message))
    seen: dict[str, Any] = {}

    async def scenario(pilot: Pilot[Any]) -> None:
        await loaded(pilot)
        await pilot.press("4")
        screen = await showing(pilot, RedundantScreen)
        screen.query_one("#redundant", PagedTable).go(6)  # D
        await pilot.press("enter")
        directory = await showing(pilot, RedundantDirectoryScreen)
        directory.query_one("#unique", PagedTable).focus()
        await pilot.press("g")  # D/tiny
        seen["g"] = list(notices)
        directory.query_one("#witnesses", PagedTable).focus()
        await pilot.press("t")  # The witness of D: r, among the roots.
        seen["tree"] = tree_shown(await showing(pilot, TreeScreen))
        await app.show_in_tree(entry_at(screen.browser, base / "r" / "W"), inside=True)
        await pilot.press("4", "escape")
        await showing(pilot, RedundantScreen)
        screen.query_one("#under", Checkbox).value = True
        await pilot.pause()
        seen["under W"] = cells(screen.query_one("#redundant", PagedTable))
        await pilot.press("q")

    run_app(app, scenario, (120, 40))
    r = quote(str(base / "r"))
    assert seen["g"] == [
        "No group: no independent copy of it exists in the selection (where else: w)."
    ]
    assert seen["tree"]["path"] == "The roots of the selection"
    assert seen["tree"]["position"] == 0
    rows = [["1000 B", "1000 B", "0 B", "4", f"{r}/W/"]]
    assert uncropped(seen["under W"], rows) == rows


def test_overview_opens_findings(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """Enter on a finding of the overview opens its view: a section of the groups (the screens
    pushed on that view closed), the redundant directories; the others say where to look."""
    base = tree(OVERVIEW).resolve()
    catalog = scanned(base, ["r"], exclude=["*.tmp"])
    app = TuiApp(str(catalog), rules=Rules(("node_modules",)))
    notices: list[str] = []
    monkeypatch.setattr(app, "notify", lambda message, **_: notices.append(message))
    seen: list[tuple[str, object, int]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        await loaded(pilot)
        await pilot.press("3", "enter")  # A group pushed on the groups view.
        await showing(pilot, GroupScreen)
        for row in range(8):
            await pilot.press("1")
            screen = await showing(pilot, OverviewScreen)
            findings = screen.query_one("#findings", PagedTable)
            findings.focus()
            findings.go(row)
            await pilot.press("enter")
            await pilot.pause()
            shown: Screen[Any] = pilot.app.screen
            what = shown.section if isinstance(shown, GroupsScreen) else notices[-1:]
            seen.append((type(shown).__name__, what, len(pilot.app.screen_stack)))
        await pilot.press("q")

    run_app(app, scenario, (120, 40))
    sections = [("GroupsScreen", name, 1) for name in SECTIONS]
    assert seen == [
        *sections,
        ("RedundantScreen", [], 1),
        ("OverviewScreen", [pydfm.tui._EMPTY_ITEMS], 1),  # pylint: disable=W0212
        ("OverviewScreen", [pydfm.tui._IGNORED_ENTRIES], 1),  # pylint: disable=W0212
    ]


# SIMILAR DIRECTORIES AND DIFFERENCES ##########################################

FILES = [bytes([65 + number]) * 1000 for number in range(8)]
"""Eight files of 1,000 bytes."""

SIMILAR: dict[str, Entry] = {
    "r": {
        "a": {**{f"{number}.bin": FILES[number] for number in range(6)}, "x": b"x" * 1000},
        "b": {**{f"{number}.bin": FILES[number] for number in range(6)}, "y": b"y" * 2000},
        "[b]c": {"s1": b"s1" * 50, "s2": b"s2" * 50},
        "d\ne": {"s1": b"s1" * 50, "s2": b"s2" * 50, "t": b"t" * 50},
        "v1": {
            "same": FILES[0],
            "old.txt": FILES[1],
            "conf": b"1" * 10,
            "gone": {"g": FILES[2]},
            "locked": Unreadable({"f": b"f"}),
        },
        "v2": {
            "same": FILES[0],
            "sub": {"new.txt": FILES[1]},
            "conf": b"2" * 20,
            "added": FILES[3],
        },
    }
}
"""Two pairs of similar directories (a and b, 66% alike; ``[b]c`` and ``d\\ne``, 80%), and two
directories differing in every way, not similar (v1 and v2: a file renamed and moved, a file
modified, a directory only in v1, a file only in v2, an unreadable directory in v1)."""

PAIRS_ROWS = [  # Alike, Shared, In other, the sides, Directories (r/ in its place).
    ["66%", "5.9 KiB\n6 files", "85%\n75%", "A\nB", "r/a/\nr/b/"],
    ["80%", "200 B\n2 files", "100%\n80%", "A\nB", "r/[b]c/\nr/d\\ne/"],
]

V1_V2_ROWS = [  # Change, Size, In A, In B.
    ["only in B", "1000 B", "", "added"],
    ["modified", "10 B", "conf", "conf"],
    ["only in A", "1000 B", "gone/", ""],
    ["unknown", "", "locked/", ""],
    ["renamed", "1000 B", "old.txt", "sub/new.txt"],
]


def rooted(rows: list[list[str]], r: str) -> list[list[str]]:
    """``rows`` with ``r/`` at the start of each line of their cells replaced by ``r``, the
    path of the root."""
    return [
        [
            "\n".join(
                f"{r}{line[1:]}" if line.startswith("r/") else line for line in cell.split("\n")
            )
            for cell in row
        ]
        for row in rows
    ]


async def similar_view(pilot: Pilot[Any]) -> SimilarScreen:
    """Wait until the analysis is loaded, show the similar directories with ``5``, wait until
    their search ends, and return the view."""
    await loaded(pilot)
    await pilot.press("5")
    screen = await showing(pilot, SimilarScreen)
    await until(pilot, lambda: screen.running is None)
    await pilot.pause()
    return screen


async def compared(pilot: Pilot[Any]) -> DifferencesScreen:
    """Wait until the screen of the differences is shown and its comparison done; return
    it."""
    screen = await showing(pilot, DifferencesScreen)
    await until(pilot, lambda: screen.comparison is not None)
    await pilot.pause()
    return screen


def title_of(screen: Screen[Any]) -> str:
    """The title line of ``screen``."""
    rendered = screen.query_one("#title").render()
    assert isinstance(rendered, Text)
    return rendered.plain


def similar_shown(screen: SimilarScreen) -> dict[str, Any]:
    """What the similar directories view shows: the line above the list, the labels of its
    columns, its rows, the bottom line of the list and the line describing the pair
    highlighted."""
    table = screen.query_one("#similar", PagedTable)
    return {
        "status": text_of(screen.query_one("#similar-status", Static)),
        "labels": [str(column.label) for column in table.ordered_columns],
        "rows": cells(table),
        "subtitle": str(table.border_subtitle),
        "detail": detail(screen),
    }


def differences_shown(screen: DifferencesScreen) -> dict[str, Any]:
    """What the screen of the differences shows: its title, the two directories, the line
    between the lists, the kind of change chosen, the labels of the columns of the
    differences, their rows and the line describing the row highlighted."""
    table = screen.query_one("#differences", PagedTable)
    return {
        "title": title_of(screen),
        "sides": cells(screen.query_one("#sides", PagedTable)),
        "summary": text_of(screen.query_one("#diff-summary", Static)),
        "change": text_of(screen.query_one("#change").query_one("#label", Static)),
        "labels": [str(column.label) for column in table.ordered_columns],
        "rows": cells(table),
        "detail": detail(screen),
    }


def analyzed(catalog: Path) -> Analysis:
    """The analysis of the whole catalog at ``catalog``."""
    with Catalog(catalog, readonly=True) as opened:
        return opened.analyze(None)


def changes_of(analysis: Analysis, first: Path, second: Path) -> list[list[str]]:
    """What differs between the directories ``first`` and ``second`` of ``analysis``, as
    ``pydfm diff --json`` says: the change, the path in A, the path in B."""
    browser = Browser(analysis)
    comparison = compare(analysis, entry_at(browser, first), entry_at(browser, second))
    return [
        [item["change"], (item["a"] or {}).get("path", ""), (item["b"] or {}).get("path", "")]
        for item in comparison_to_json(comparison)["differences"]
    ]


@pytest.mark.parametrize("size", SIZES)
def test_similar_view(size: tuple[int, int], tree: TreeBuilder) -> None:
    """``5`` shows the pairs of similar directories that ``pydfm similar`` finds, searched in
    a worker, each on two lines (A, then B), names shown literally and escaped; the line under
    the list describes the pair highlighted; Enter shows what differs between its two
    directories, as ``pydfm diff`` says."""
    base = tree(SIMILAR).resolve()
    catalog = scanned(base, ["r"])
    app = TuiApp(str(catalog))
    seen: dict[str, Any] = {}

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await similar_view(pilot)
        seen["view"] = similar_shown(screen)
        seen["focused"] = screen.focused
        await pilot.press("down")
        seen["second"] = detail(screen)
        await pilot.press("up", "enter")
        seen["differences"] = differences_shown(await compared(pilot))
        await pilot.press("escape")
        seen["back"] = (await showing(pilot, SimilarScreen)) is screen
        await pilot.press("q")

    run_app(app, scenario, size)
    r = quote(str(base / "r"))
    rows = rooted(PAIRS_ROWS, r)
    assert uncropped(seen["view"].pop("rows"), rows) == rows
    assert seen["view"] == {
        "status": "2 pairs of similar directories at least 50% alike, by bytes in common.",
        "labels": ["Alike", "Shared", "In other", "", "Directories"],
        "subtitle": "rows 1–2 of 2",
        "detail": f"A: {r}/a/: 6.8 KiB in 7 files, 85% of it in B\n"
        f"B: {r}/b/: 7.8 KiB in 7 files, 75% of it in A",
    }
    assert seen["focused"] is not None and seen["focused"].id == "similar"
    analysis = analyzed(catalog)
    pairs = similar_to_json(analysis, similar(analysis), min_similarity=0.5, total=2)["pairs"]
    for row, pair in zip(rows, pairs, strict=True):  # As pydfm similar finds them.
        assert row[4] == f"{quote(pair['a']['path'])}/\n{quote(pair['b']['path'])}/"
        assert row[0] == f"{int(pair['similarity'] * 100)}%"
        assert row[1].startswith(format_size(pair["shared"]))
    assert seen["second"] == (
        f"A: {r}/[b]c/: 200 B in 2 files, 100% of it in B\n"
        f"B: {r}/d\\ne/: 250 B in 3 files, 80% of it in A"
    )
    sides = [
        ["A", "6.8 KiB", "7", "yes", "", f"{r}/a/"],
        ["B", "7.8 KiB", "7", "yes", "", f"{r}/b/"],
    ]
    assert uncropped(seen["differences"].pop("sides"), sides) == sides
    assert seen["differences"] == {
        "title": f"pydfm {pydfm.__version__} · differences",
        "summary": "In common: 5.9 KiB (6 files), 85% of A and 75% of B (66% alike); identical "
        "at the same paths: 5.9 KiB (6 files).",
        "change": "all (2)",
        "labels": ["Change", "Size", "In A•", "In B"],
        "rows": [["only in A", "1000 B", "x", ""], ["only in B", "2.0 KiB", "", "y"]],
        "detail": f"A: {r}/a/x: only in A: its contents are found nowhere in B; a file, 1000 B",
    }
    assert changes_of(analysis, base / "r" / "a", base / "r" / "b") == [
        ["only-a", "x", ""],
        ["only-b", "", "y"],
    ]
    assert seen["back"]


def test_similar_fields(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fields of the minimum similarity, the minimum size and the limit search again when
    Enter applies them (the printable keys typed into them), as the options of ``pydfm
    similar`` do; a new limit only shows more or fewer pairs; an invalid value is refused,
    saying which field; Tab moves to the fields, Escape back to the list."""
    base = tree(SIMILAR).resolve()
    app = TuiApp(str(scanned(base, ["r"])))
    notices: list[str] = []
    monkeypatch.setattr(app, "notify", lambda message, **_: notices.append(message))
    seen: dict[str, Any] = {}

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await similar_view(pilot)
        table = screen.query_one("#similar", PagedTable)
        fields = {
            name: screen.query_one(f"#{name}", Input)
            for name in ("similarity", "min-size", "limit")
        }

        async def search(name: str, *keys: str) -> tuple[list[list[str]], str]:
            fields[name].focus()
            await pilot.press(*keys)
            await until(pilot, lambda: screen.running is None)
            await pilot.pause()
            return cells(table), similar_shown(screen)["status"]

        await pilot.press("tab")
        seen["tab"] = (screen.focused, detail(screen))
        seen["75%"] = await search("similarity", "7", "5", "%", "enter")  # Typed: not a view.
        fields["similarity"].value = ""
        seen["1 KiB"] = await search("min-size", "1", " ", "K", "i", "B", "enter")
        fields["min-size"].value = ""
        await search("similarity", "enter")
        fields["limit"].focus()
        await pilot.press("1", "enter")  # The same pairs: no search.
        seen["limit"] = (screen.running, cells(table), similar_shown(screen)["status"])
        await pilot.press("backspace", "0", "enter")
        seen["all"] = cells(table)
        for name, value in (("limit", "x"), ("similarity", "0"), ("min-size", "big")):
            fields[name].value = value
            fields[name].focus()
            await pilot.press("enter")
            fields[name].value = ""
        seen["refused"] = (list(notices), screen.running, cells(table))
        await pilot.press("escape")
        seen["escape"] = screen.focused
        await pilot.press("q")

    run_app(app, scenario, (120, 40))
    rows = rooted(PAIRS_ROWS, quote(str(base / "r")))
    focused, shown = seen["tab"]
    assert focused.id == "similarity" and shown.startswith("The bytes in common over the bytes")
    assert uncropped(seen["75%"][0], rows[1:]) == rows[1:]
    assert seen["75%"][1] == (
        "1 pair of similar directories at least 75% alike, by bytes in common."
    )
    assert uncropped(seen["1 KiB"][0], rows[:1]) == rows[:1]
    assert seen["1 KiB"][1] == (
        "1 pair of similar directories at least 50% alike, of 1.0 KiB or more each, by bytes in "
        "common."
    )
    running, shown_rows, status = seen["limit"]
    assert running is None and uncropped(shown_rows, rows[:1]) == rows[:1]
    assert status == (
        "2 pairs of similar directories at least 50% alike, by bytes in common: the first 1 shown "
        "(Limit 0 shows all)."
    )
    assert uncropped(seen["all"], rows) == rows
    tui = pydfm.tui
    assert seen["refused"] == (
        [
            tui._INVALID_LIMIT,  # pylint: disable=protected-access
            tui._INVALID_SIMILARITY,  # pylint: disable=protected-access
            tui._INVALID_SIMILAR_SIZE,  # pylint: disable=protected-access
        ],
        None,
        seen["all"],
    )
    assert seen["escape"] is not None and seen["escape"].id == "similar"


def until_cancelled(phase: str, raised: list[BaseException]) -> Callable[..., Any]:
    """A computation reporting its progress in ``phase`` until cancelled (its exception
    appended to ``raised``), for 20 s at most."""

    def compute(*_: Any, **kwargs: Any) -> Any:
        deadline = time.monotonic() + 20
        try:
            while time.monotonic() < deadline:
                kwargs["hooks"].progress(Progress(phase, 12, step=2, total=34))
                time.sleep(0.01)
        except BaseException as error:
            raised.append(error)
            raise
        raise AssertionError("never cancelled")

    return compute


def test_similar_search_cancelled(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """A search of the similar directories shows its progress; Escape cancels it (its worker
    ends), Enter in a field searches again, and quitting cancels the search running: the
    application ends within a second."""
    base = tree(SIMILAR).resolve()
    raised: list[BaseException] = []
    monkeypatch.setattr(Browser, "similar", until_cancelled("similar", raised))
    shown: list[tuple[str, list[list[str]]]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        await loaded(pilot)
        await pilot.press("5")
        screen = await showing(pilot, SimilarScreen)
        status = screen.query_one("#similar-status", Static)
        await until(pilot, lambda: "12 of 34" in text_of(status))
        shown.append((text_of(status), cells(screen.query_one("#similar", PagedTable))))
        await pilot.press("escape")
        await until(pilot, lambda: len(raised) == 1)
        shown.append((text_of(status), cells(screen.query_one("#similar", PagedTable))))
        screen.query_one("#similarity", Input).focus()
        await pilot.press("enter")
        await until(pilot, lambda: "12 of 34" in text_of(status))
        await pilot.press("ctrl+q")

    assert run_app(TuiApp(str(scanned(base, ["r"]))), scenario) < 1
    assert [type(error).__name__ for error in raised] == ["_Cancelled", "_Cancelled"]
    assert shown == [
        ("Searching the pairs at least 50% alike: pass 2: 12 of 34… (Escape cancels)", []),
        ("Search cancelled: Enter in a field searches again.", []),
    ]


async def diff_v1_v2(pilot: Pilot[Any], app: TuiApp, base: Path) -> DifferencesScreen:
    """In the tree, mark ``r/v1`` (``m``), then show what differs from ``r/v2`` (``d``): return
    the screen of the differences once compared."""
    browser = app.browser
    assert browser is not None
    await app.show_in_tree(entry_at(browser, base / "r" / "v1"))
    await pilot.press("m")
    await app.show_in_tree(entry_at(browser, base / "r" / "v2"))
    await pilot.press("d")
    return await compared(pilot)


@skip_if_root
@pytest.mark.parametrize("size", SIZES)
def test_differences(size: tuple[int, int], tree: TreeBuilder) -> None:
    """``m`` marks a directory (shown in the title of the views), ``d`` on another one shows
    what differs between them as ``pydfm diff`` says, computed in a worker: the two
    directories, the bytes in common and identical, then the differences, of the kind of
    change chosen in the field (each with its number)."""
    base = tree(SIMILAR).resolve()
    catalog = scanned(base, ["r"])
    app = TuiApp(str(catalog))
    seen: dict[str, Any] = {}

    async def scenario(pilot: Pilot[Any]) -> None:
        await tree_view(pilot)
        differences = await diff_v1_v2(pilot, app, base)
        seen["all"] = differences_shown(differences)
        select = differences.query_one("#change", Select)
        for change in CHANGES:
            select.value = change
            await pilot.pause()
            seen[change] = differences_shown(differences)["rows"]
        await pilot.press("q")

    run_app(app, scenario, size)
    r = quote(str(base / "r"))
    shown = seen["all"]
    title = shown.pop("title")
    assert title.startswith(f"pydfm {pydfm.__version__} · differences · marked: ")
    assert shows(title.partition("· marked: ")[2], f"{r}/v1/")
    sides = [
        ["A", "2.9 KiB", "4", "yes", "incomplete", f"{r}/v1/"],
        ["B", "2.9 KiB", "4", "yes", "", f"{r}/v2/"],
    ]
    assert uncropped(shown.pop("sides"), sides) == sides
    assert shown == {
        "summary": "In common: 2.0 KiB (2 files), 66% of A and 66% of B (49% alike); identical "
        "at the same paths: 1000 B (1 file). Some contents are not known (the unknown changes).",
        "change": "all (5)",
        "labels": ["Change", "Size", "In A•", "In B"],
        "rows": V1_V2_ROWS,
        "detail": f"B: {r}/v2/added: only in B: its contents are found nowhere in A; a file, "
        "1000 B",
    }
    names = {"only-a": "only in A", "only-b": "only in B"}
    expected = changes_of(analyzed(catalog), base / "r" / "v1", base / "r" / "v2")
    assert [[names.get(change, change), *paths] for change, *paths in expected] == [
        [row[0], row[2].removesuffix("/"), row[3]] for row in V1_V2_ROWS
    ]
    for change in CHANGES:
        assert seen[change] == [row for row in V1_V2_ROWS if row[0] == names.get(change, change)]


@skip_if_root
def test_differences_keys(tree: TreeBuilder) -> None:
    """On the differences, the keys of an entry act on its path in A, or in B after ``b``
    (the column marked), Enter opens it; Escape leaves the field of the change, then closes
    the screen."""
    base = tree(SIMILAR).resolve()
    app = TuiApp(str(scanned(base, ["r"])))
    seen: dict[str, Any] = {}

    async def scenario(pilot: Pilot[Any]) -> None:
        await tree_view(pilot)
        differences = await diff_v1_v2(pilot, app, base)
        differences.query_one("#differences", PagedTable).go(4)  # The file renamed and moved.
        await pilot.press("b")
        seen["b"] = differences_shown(differences)
        await pilot.press("t")
        seen["t"] = tree_shown(await showing(pilot, TreeScreen))
        differences = await diff_v1_v2(pilot, app, base)
        differences.query_one("#differences", PagedTable).go(2)
        await pilot.press("enter")  # gone/, only in A: opened in the tree.
        seen["enter"] = tree_shown(await showing(pilot, TreeScreen))
        differences = await diff_v1_v2(pilot, app, base)
        differences.query_one("#change", Select).focus()
        await pilot.press("escape")
        seen["escape"] = (type(pilot.app.screen).__name__, differences.focused)
        await pilot.press("escape")
        seen["closed"] = type(await showing(pilot, TreeScreen)).__name__
        await pilot.press("q")

    run_app(app, scenario, (120, 40))
    r = quote(str(base / "r"))
    assert seen["b"]["labels"] == ["Change", "Size", "In A", "In B•"]
    assert seen["b"]["detail"] == (
        f"B: {r}/v2/sub/new.txt: renamed: the same contents at old.txt in A (renamed, moved, or "
        "another copy); a file, 1000 B"
    )
    assert seen["t"]["path"] == f"{r}/v2/sub/"
    assert seen["t"]["rows"][seen["t"]["position"]][5] == "new.txt"
    assert seen["enter"]["path"] == f"{r}/v1/gone/"
    assert seen["escape"][0] == "DifferencesScreen" and seen["escape"][1].id == "differences"
    assert seen["closed"] == "TreeScreen"


def test_marks(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """``m`` marks a directory only, shown in the title of every view; ``d`` refuses without
    mark, on anything but a directory, on the marked directory, and on a directory inside the
    marked one or holding it; ``M`` clears the mark."""
    base = tree(SIMILAR).resolve()
    app = TuiApp(str(scanned(base, ["r"])))
    notices: list[str] = []
    monkeypatch.setattr(app, "notify", lambda message, **_: notices.append(message))
    seen: list[tuple[str, str, int]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await tree_view(pilot)
        browser = screen.browser
        for path, key in [
            ("a", "d"),
            ("a/x", "m"),
            ("v1", "m"),
            ("v1", "d"),
            ("v1/conf", "d"),
            ("v1/gone", "d"),
            ("", "d"),
            ("b", "M"),
            ("b", "M"),
        ]:
            await app.show_in_tree(entry_at(browser, base / "r" / path))
            await pilot.pause()
            await pilot.press(key)
            await pilot.pause()
            seen.append((notices[-1], title_of(pilot.app.screen), len(pilot.app.screen_stack)))
            if path == "v1" and key == "m":
                await pilot.press("1")
                seen.append(("overview", title_of(await showing(pilot, OverviewScreen)), 1))
                await pilot.press("2")
                await showing(pilot, TreeScreen)
        await pilot.press("q")

    run_app(app, scenario, (120, 40))
    r = quote(str(base / "r"))
    version = pydfm.__version__
    tree_title, marked = f"pydfm {version} · tree", f"pydfm {version} · tree · marked: {r}/v1/"
    assert seen == [
        (
            "No diff: no directory is marked: m marks one, then d on another one shows what "
            "differs.",
            tree_title,
            1,
        ),
        ("Not marked: only a directory can be marked for a diff.", tree_title, 1),
        (
            "Marked for a diff: d on another directory shows what differs (M: unmark).",
            marked,
            1,
        ),
        ("overview", f"pydfm {version} · overview · marked: {r}/v1/", 1),
        ("No diff: this is the marked directory: d on another one shows what differs.", marked, 1),
        ("No diff: d compares the marked directory with another directory.", marked, 1),
        ("No diff: one of the two directories is inside the other.", marked, 1),
        ("No diff: one of the two directories is inside the other.", marked, 1),
        ("The mark is cleared.", tree_title, 1),
        ("No directory is marked for a diff.", tree_title, 1),
    ]


def test_differences_cancelled(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    """A comparison shows its progress; closing its screen cancels it (its worker ends), and
    so does quitting: the application ends within a second."""
    base = tree(SIMILAR).resolve()
    raised: list[BaseException] = []
    monkeypatch.setattr(Browser, "compare", until_cancelled("compare", raised))
    shown: list[tuple[str, list[list[str]]]] = []

    async def scenario(pilot: Pilot[Any]) -> None:
        screen = await tree_view(pilot)
        await app.show_in_tree(entry_at(screen.browser, base / "r" / "a"))
        await pilot.press("m", "down")  # b, the next one by size.
        for _ in range(2):
            await pilot.press("d")
            differences = await showing(pilot, DifferencesScreen)
            summary = differences.query_one("#diff-summary", Static)
            await until(pilot, lambda: "12 of 34" in text_of(summary))  # pylint: disable=W0640
            shown.append(
                (text_of(summary), cells(differences.query_one("#differences", PagedTable)))
            )
            if not raised:
                await pilot.press("escape")  # Closing the screen cancels its comparison.
                await until(pilot, lambda: len(raised) == 1)
                await showing(pilot, TreeScreen)
        await pilot.press("q")

    app = TuiApp(str(scanned(base, ["r"])))
    assert run_app(app, scenario) < 1  # Quitting cancels the second one.
    assert [type(error).__name__ for error in raised] == ["_Cancelled", "_Cancelled"]
    assert shown == [("Comparing the two directories: pass 2: 12 of 34…", [])] * 2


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
        await pilot.press("w", "t", "g", "c", "o")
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


def test_footers_fit_80_columns(tree: TreeBuilder) -> None:
    """The keys shown at the bottom of every view, and of every screen pushed on a view, fit in
    80 columns (the keys of the views ``2`` to ``5`` are shown as one, ``1-5``, and so are
    ``m`` and ``d``)."""
    base = tree(GROUPS).resolve()
    catalog = scanned(base, ["r"])
    app = TuiApp(str(catalog), rules=GROUPS_RULES)
    seen: dict[str, tuple[int, list[str]]] = {}

    def footer(name: str, screen: Screen[Any]) -> None:
        keys = list(screen.query("FooterKey"))
        seen[name] = (max(key.region.right for key in keys), [str(key.region) for key in keys])

    views: list[tuple[str, type[Screen[Any]]]] = [
        ("2", TreeScreen),
        ("w", WhereScreen),
        ("3", GroupsScreen),
        ("enter", GroupScreen),
        ("4", RedundantScreen),
        ("enter", RedundantDirectoryScreen),
        ("5", SimilarScreen),
    ]

    async def scenario(pilot: Pilot[Any]) -> None:
        footer("overview", await loaded(pilot))
        for key, kind in views:
            await pilot.press(key)
            footer(kind.__name__, await showing(pilot, kind))
        await pilot.press("3", "escape", "tab")  # A field of the groups.
        await pilot.pause()
        footer("field", pilot.app.screen)
        await pilot.press("escape", "2", "escape")  # The tree, "where else" closed.
        await pilot.press("m", "down", "d")  # B marked, compared with A.
        footer("DifferencesScreen", await compared(pilot))
        await pilot.press("q")

    run_app(app, scenario)
    assert len(seen) == 10
    assert all(right <= 80 for right, _ in seen.values()), seen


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
