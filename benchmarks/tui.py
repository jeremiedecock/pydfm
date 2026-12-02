#!/usr/bin/python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock
# pylint: disable=protected-access

"""Time the TUI (``pydfm tui``) over a catalog: its load, its memory and its browsing
interactions, for the exit criterion of phase 5a (PLAN.md 2.10: every browsing interaction
answered in under 0.1 s once the analysis is loaded; the computations of the similar
directories and of a diff in a worker, cancellable, the UI answering meanwhile).

Run it on the host over the largest catalog. It only reads it, as ``pydfm tui`` does, with the
same configuration (its catalog, its rules and its minimum size; the paths select a part of the
catalog)::

    PYTHONPATH=src python3 benchmarks/tui.py [--catalog PATH] [--min-size SIZE] [PATH...]

or over a synthetic catalog: the realistic tree of ``tests/test_scale.py`` (``FILES`` files)
written into a new catalog at ``PATH`` first, when there is none (about 1 GB at 10⁷ files)::

    PYTHONPATH=src:tests python3 benchmarks/tui.py --catalog PATH --synthetic FILES

``--quit-at SECONDS`` quits that many seconds into the load instead, and times the exit (the
load is cancelled at its next progress report).

The application runs headless (``App.run_test()``, 120 × 40 by default: ``--size``), driven by
its keys as a user would. Each interaction is timed from its key to the screen updated: every
message handled and the changes rendered, but not written to a terminal (in a terminal, the
screen is also updated at most 60 times a second). The output is meant to be pasted into
PLAN.md (the status of step 5a.6).

The headless pilot of Textual waits about 20 ms after each key (``Pilot.press()``): the keys
are posted to the application instead, and its message queues watched (Textual 2.1.2).
"""

import argparse
import asyncio
import os
import resource
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import textual
from textual import events
from textual.dom import DOMNode
from textual.pilot import Pilot
from textual.screen import Screen

import pydfm
from pydfm.browse import ORDERS, PAGE, SECTIONS
from pydfm.catalog import Catalog
from pydfm.config import load_config, parse_size
from pydfm.rules import NO_RULES, Rules
from pydfm.scan import Hooks, Progress
from pydfm.tui import (
    DifferencesScreen,
    GroupScreen,
    OverviewScreen,
    PagedTable,
    RedundantDirectoryScreen,
    SimilarScreen,
    TuiApp,
    WhereScreen,
)

BUDGET = 0.1
"""The time of a browsing interaction, at most (seconds)."""

_CHARS = {
    "enter": "\r",
    "tab": "\t",
    "escape": "\x1b",
    "space": " ",
    "backspace": "\x7f",
    "left_square_bracket": "[",
    "right_square_bracket": "]",
}
"""The characters of the named keys used (the other keys are their own character, or none)."""


def _rss() -> int:
    """The resident memory of the process now (bytes)."""
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    return 0


def _peak() -> int:
    """The peak resident memory of the process (bytes)."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024


def _gib(size: int) -> str:
    return f"{size / 2**30:.2f} GiB"


# THE SYNTHETIC CATALOG ##########################################################


class _OneVolume:  # pylint: disable=too-few-public-methods
    """Every entry on the volume 1 (what ``catalog._node_rows()`` reads of the volumes)."""

    id = 1

    def __getitem__(self, _: int) -> "_OneVolume":
        return self


def write_synthetic(path: str, files: int) -> None:
    """Write the realistic tree of ``tests/test_scale.py`` of ``files`` files into a new
    catalog at ``path``, as one snapshot scanned in the analysis mode (its root is not
    mounted)."""
    # pylint: disable=import-outside-toplevel
    from test_scale import realistic_tree

    from pydfm.catalog import _NODE_COLUMNS, _node_rows, _rules_json

    start = time.perf_counter()
    tree = realistic_tree(files)
    for index in range(len(tree)):  # The catalog tells the directories apart by inode.
        tree.ino[index] = index
    now = time.time_ns()
    root = os.fsencode(tree.name[0])
    with Catalog(path) as catalog:
        with catalog._transaction() as db:
            db.execute(
                "INSERT INTO volume (id, key, uuid, fstype, source, mount_point, mount_root,"
                " stable_inodes, seen_ns) VALUES (1, 'synthetic', NULL, 'ext4', 'synthetic',"
                " '/nonexistent', '/', 1, ?)",
                (now,),
            )
            db.execute(
                "INSERT INTO scan (id, started_ns, finished_ns, status, roots, options, version)"
                " VALUES (1, ?, ?, 'complete', '[]', '{}', ?)",
                (now, now, pydfm.__version__),
            )
            db.execute(
                "INSERT INTO root (id, volume_id, fs_path, path, scan_id, scanned_ns, issues,"
                " mode, rules) VALUES (1, 1, ?, ?, 1, ?, '[]', 'analysis', ?)",
                (root, root, now, _rules_json(NO_RULES)),
            )
            db.executemany(
                f"INSERT INTO node (root_id, {_NODE_COLUMNS}) VALUES ({', '.join('?' * 13)})",
                _node_rows(tree, 0, 1, b"", _OneVolume()),  # type: ignore[arg-type]
            )
    print(
        f"Synthetic catalog: {len(tree):,} entries ({files:,} files) written in "
        f"{time.perf_counter() - start:.0f} s, {os.path.getsize(path) / 1e9:.2f} GB",
        flush=True,
    )


# THE APPLICATION, TIMED #########################################################


@dataclass
class _Computation:
    """A computation in a worker: the times of its start and of its progress reports."""

    phase: str = ""
    times: list[float] = field(default_factory=list)


class TimedApp(TuiApp):
    """The application of ``pydfm tui``, the times of the progress reports of its load and of
    its computations recorded (a cancellation waits for the next one)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.reports: list[tuple[float, str]] = []
        """The progress reports of the load: their times and phases."""
        self.loaded_at = 0.0
        """When the load ended (its worker returned)."""
        self.computations: list[_Computation] = []

    def _load(self) -> Any:
        self.reports.append((time.perf_counter(), "open"))
        browser = super()._load()
        self.loaded_at = time.perf_counter()
        return browser

    def _report(self, progress: Progress) -> None:
        self.reports.append((time.perf_counter(), progress.phase))
        super()._report(progress)

    def hooks(self, cancelled: Any, report: Callable[[Progress], None]) -> Hooks:
        computation = _Computation(times=[time.perf_counter()])
        self.computations.append(computation)

        def timed(progress: Progress) -> None:
            computation.phase = progress.phase
            computation.times.append(time.perf_counter())
            report(progress)

        return super().hooks(cancelled, timed)


def _longest_gap(times: Sequence[float]) -> float:
    return max((b - a for a, b in zip(times, times[1:])), default=0.0)


class Driver:
    """Drives the application by its keys, and times what they do."""

    def __init__(self, pilot: Pilot[Any]) -> None:
        self.pilot = pilot
        self.app = pilot.app
        self.times: list[tuple[str, float]] = []

    def post(self, *keys: str) -> None:
        """Post ``keys`` to the application, as its driver does."""
        for key in keys:
            event = events.Key(key, _CHARS.get(key, key if len(key) == 1 else None))
            event.set_sender(self.app)
            self.app.post_message(event)

    async def settle(self, until: Callable[[], bool] | None = None, poll: float = 0.005) -> None:
        """Wait until ``until`` holds (checked every ``poll`` seconds, the application left to
        itself meanwhile: a busy wait would take the GIL from its workers), then until the
        screen has handled every message, its changes rendered."""
        app = self.app
        while until is not None and not until():
            await asyncio.sleep(poll)
        while True:
            await self.pilot.pause(0)  # Every message queued handled, then the changes rendered.
            nodes: tuple[DOMNode, ...] = (app, *app.screen.walk_children(with_self=True))
            if not any(node.message_queue_size for node in nodes):
                return

    async def keys(self, *keys: str) -> None:
        """Press ``keys``, untimed."""
        self.post(*keys)
        await self.settle()

    async def time(self, *keys: str, until: Callable[[], bool] | None = None) -> float:
        """Press ``keys``; return the time until the screen is updated (and ``until``
        holds)."""
        start = time.perf_counter()
        self.post(*keys)
        await self.settle(until)
        return time.perf_counter() - start

    async def timed(self, label: str, *keys: str, until: Callable[[], bool] | None = None) -> float:
        """Press ``keys``, and record the time until the screen is updated as ``label``."""
        elapsed = await self.time(*keys, until=until)
        self.times.append((label, elapsed))
        return elapsed

    @property
    def screen(self) -> Screen[Any]:
        """The screen shown."""
        return self.app.screen

    def table(self, name: str) -> PagedTable[Any]:
        """The list ``name`` of the screen shown."""
        return self.screen.query_one(f"#{name}", PagedTable)

    async def focus(self, name: str) -> bool:
        """Move the focus to the widget ``name`` with Tab; whether it is focused."""
        for _ in range(12):
            focused = self.app.focused
            if focused is not None and focused.id == name:
                return True
            await self.keys("tab")
        return False

    async def next_page(self, label: str, table: PagedTable[Any]) -> None:
        """Page Down until the next page of ``table`` (the longest Page Down within the page,
        then the one loading the next page)."""
        offset, within = table.page.offset, []
        for _ in range(PAGE):
            position = table.position
            elapsed = await self.time("pagedown")
            if table.page.offset != offset:
                self.times.append((f"{label}: Page Down to the next page", elapsed))
                break
            if table.position == position:
                break  # One page only.
            within.append(elapsed)
        if within:
            self.times.append((f"{label}: Page Down within a page (longest)", max(within)))

    async def highlight(
        self, table: PagedTable[Any], wanted: Callable[[Any], bool], start: int = 0
    ) -> bool:
        """Move down the page of ``table`` to its first row from ``start`` for which ``wanted``
        holds."""
        for number, row in enumerate(table.page.rows):
            if number >= start and wanted(row):
                moves = number - table.cursor_row
                await self.keys(*(["down"] * moves if moves > 0 else ["up"] * -moves))
                return True
        return False

    async def quit(self) -> float:
        """Press ``q``; return when, once the application is quitting (it ends when its
        workers do)."""
        start = time.perf_counter()
        self.post("q")
        app = self.app
        assert isinstance(app, TimedApp)
        while not app._quitting.is_set():
            await asyncio.sleep(0.001)
        return start


def _is_directory(item: Any) -> bool:
    return getattr(item, "kind", None) == "directory"


def _is_file(item: Any) -> bool:
    return getattr(item, "kind", None) == "file"


async def _tree(drive: Driver) -> None:
    await drive.timed("tree: shown (2)", "2")
    table = drive.table("tree")
    await drive.timed("tree: Down", "down")
    await drive.next_page("tree", table)
    await drive.timed("tree: the last page (Ctrl-End)", "ctrl+end")
    await drive.timed("tree: the first page (Ctrl-Home)", "ctrl+home")
    for order in (*ORDERS[1:], ORDERS[0]):
        await drive.timed(f"tree: order {order} (s)", "s")
    if not await drive.highlight(table, _is_directory):
        return
    await drive.timed("tree: into a directory (Right)", "right")
    await drive.timed("tree: up (Left)", "left")
    await drive.keys("right")
    if await drive.highlight(table, _is_file):

        def counted() -> bool:
            return isinstance(drive.screen, WhereScreen) and drive.screen.where is not None

        await drive.timed("tree: where else (Enter on a file)", "enter", until=counted)
        await drive.timed("where else: back (Escape)", "escape")
        await drive.timed("tree: its group (g)", "g")
        if isinstance(drive.screen, GroupScreen):
            await drive.timed("group: back (Escape)", "escape")
    await drive.keys("left")


async def _groups(drive: Driver) -> None:
    await drive.timed("groups: shown (3)", "3")
    table = drive.table("groups")
    await drive.next_page("groups", table)
    if table.page.rows:
        await drive.timed("groups: a group (Enter)", "enter")
        if isinstance(drive.screen, GroupScreen):
            # A jump into the middle of the order of the directory holding the copy.
            await drive.timed("group: its first copy in the tree (t)", "t")
            await drive.keys("3")
            await drive.timed("group: back (Escape)", "escape")
    for section in (*SECTIONS[1:], SECTIONS[0]):
        await drive.timed(f"groups: section {section} (])", "right_square_bracket")
    if await drive.focus("min-size"):
        await drive.keys("1", "M", "i", "B")
        await drive.timed("groups: minimum size 1 MiB (Enter)", "enter")
        await drive.keys(*["backspace"] * 4)
        await drive.timed("groups: any size (Enter)", "enter")
    if await drive.focus("names"):
        await drive.keys("enter", "down")
        await drive.timed("groups: names identical (Enter)", "enter")
    if await drive.focus("under"):
        await drive.timed("groups: under the directory of the tree (Space)", "space")
        await drive.timed("groups: every group (Space)", "space")
    await drive.keys("escape")


async def _redundant(drive: Driver) -> None:
    await drive.timed("redundant: shown (4)", "4")
    if drive.table("redundant").page.rows:
        await drive.timed("redundant: a directory (Enter)", "enter")
        if isinstance(drive.screen, RedundantDirectoryScreen):
            await drive.timed("redundant directory: back (Escape)", "escape")


async def _similar(drive: Driver) -> dict[str, float]:
    """The similar directories and the differences of a pair; return the times of the search
    and of a search cancelled."""
    found: dict[str, float] = {}
    start = time.perf_counter()
    await drive.timed("similar: shown (5), the search started", "5")
    screen = drive.screen
    assert isinstance(screen, SimilarScreen)
    await drive.settle(until=lambda: screen.running is None)
    found["search"] = time.perf_counter() - start
    if screen.pairs:

        def compared() -> bool:
            return (
                isinstance(drive.screen, DifferencesScreen) and drive.screen.comparison is not None
            )

        await drive.timed("similar: the differences of a pair (Enter)", "enter", until=compared)
        await drive.timed("differences: the other side (b)", "b")
        await drive.keys("escape")
    if await drive.focus("similarity"):  # Another search, then cancelled.
        await drive.keys("6", "0", "enter")
        running = screen.running
        if running is not None and running.worker is not None:
            worker = running.worker
            await asyncio.sleep(0.3)
            answers = []
            for _ in range(3):  # The UI during the search.
                if not worker.is_finished:
                    answers.append(await drive.time("tab"))
                    await asyncio.sleep(0.1)
            if answers:
                drive.times.append(("similar: Tab during a search (longest)", max(answers)))
            if not worker.is_finished:
                start = time.perf_counter()
                await drive.time("escape", until=lambda: worker.is_finished)
                found["cancel"] = time.perf_counter() - start
        await drive.keys("escape")  # Leave the field.
    return found


async def _marks(drive: Driver) -> None:
    await drive.keys("2", "ctrl+home")
    table = drive.table("tree")
    if not await drive.highlight(table, _is_directory):
        return
    await drive.timed("tree: mark for a diff (m)", "m")
    if not await drive.highlight(table, _is_directory, start=table.cursor_row + 1):
        return

    def compared() -> bool:
        return isinstance(drive.screen, DifferencesScreen) and drive.screen.comparison is not None

    await drive.timed("tree: diff with the mark (d)", "d", until=compared)
    await drive.keys("escape", "M")


async def _overview(drive: Driver) -> None:
    await drive.timed("overview: shown again (1)", "1")
    if await drive.focus("findings"):
        await drive.timed("overview: Enter on a finding", "enter")


async def scenario(drive: Driver, quit_at: float | None) -> dict[str, float]:
    """Load, then browse every view; return the times of the load and of the computations."""
    app = drive.app
    assert isinstance(app, TimedApp)
    start = time.perf_counter()
    if quit_at is not None:
        await asyncio.sleep(quit_at)
        found = {"quit_at": time.perf_counter() - start}
        found["quit"] = await drive.quit()
        return found
    await drive.settle(until=lambda: isinstance(drive.screen, OverviewScreen), poll=0.05)
    found = {"load": time.perf_counter() - start, "loaded_rss": _rss(), "loaded_peak": _peak()}
    baseline = []
    for _ in range(5):  # Nothing to do: the cost of the measurement itself.
        baseline.append(await drive.time())
    found["baseline"] = min(baseline)
    await drive.timed("overview: Down", "down")
    await _tree(drive)
    await _groups(drive)
    await _redundant(drive)
    found |= await _similar(drive)
    await _marks(drive)
    await _overview(drive)
    found["quit"] = await drive.quit()
    return found


def _load_lines(app: TimedApp, found: dict[str, float]) -> list[str]:
    reports = app.reports
    times = [moment for moment, _ in reports] + [app.loaded_at]
    phases: dict[str, float] = {}
    for (moment, phase), (after, _) in zip(reports, reports[1:] + [(app.loaded_at, "")]):
        phases[phase] = phases.get(phase, 0.0) + after - moment
    shown = found["load"] - (app.loaded_at - reports[0][0])
    words = ", ".join(f"{phase} {seconds:.1f} s" for phase, seconds in phases.items())
    return [
        f"Load: the overview shown after {found['load']:.1f} s ({words}, the overview "
        f"{shown:.2f} s); the longest time between two progress reports {_longest_gap(times):.2f} s"
        " (a quit waits for the next one)",
        f"Memory: {_gib(int(found['loaded_rss']))} resident once loaded, peak "
        f"{_gib(int(found['loaded_peak']))} during the load, {_gib(_peak())} at the end",
    ]


def _report(app: TimedApp, drive: Driver, found: dict[str, float], quit_time: float) -> None:
    for line in _load_lines(app, found):
        print(line)
    print(
        f"Interactions (from the key to the screen updated; over {BUDGET * 1e3:.0f} ms: *; the "
        f"measurement itself: {found['baseline'] * 1e3:.1f} ms):"
    )
    for label, seconds in drive.times:
        print(f"  {'*' if seconds > BUDGET else ' '} {label}: {seconds * 1e3:.0f} ms")
    slow = [label for label, seconds in drive.times if seconds > BUDGET]
    print(f"Over {BUDGET * 1e3:.0f} ms: {len(slow)} of {len(drive.times)} interactions")
    for computation in app.computations:
        print(
            f"Computation {computation.phase or '(no report)'}: "
            f"{computation.times[-1] - computation.times[0]:.2f} s to its last report, the "
            f"longest time between two reports {_longest_gap(computation.times):.2f} s"
        )
    if "search" in found:
        print(f"Similar directories: shown {found['search']:.2f} s after 5")
    if "cancel" in found:
        print(f"A search cancelled (Escape): its worker ended {found['cancel']:.2f} s later")
    print(f"Quit (q): the application ended {quit_time:.2f} s later")


def main(argv: Sequence[str] | None = None) -> int:  # pylint: disable=too-many-locals
    """Measure, and print the measurements; return the exit status."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", maxsplit=1)[0])
    parser.add_argument("--catalog", metavar="PATH", help="the catalog (default: pydfm's)")
    parser.add_argument("--config", metavar="PATH", help="the configuration file")
    parser.add_argument("--min-size", type=parse_size, metavar="SIZE")
    parser.add_argument("--synthetic", type=int, metavar="FILES", help="a synthetic catalog")
    parser.add_argument("--quit-at", type=float, metavar="SECONDS")
    parser.add_argument("--size", default="120x40", metavar="WxH")
    parser.add_argument("paths", nargs="*", metavar="PATH")
    args = parser.parse_args(argv)
    config = load_config(args.config)
    rules = Rules(config.ignore, config.atomic, config.ignore_cache_tags)
    min_size = config.min_size if args.min_size is None else args.min_size
    catalog = args.catalog or config.catalog or Catalog.default_path()
    if args.synthetic:
        if args.catalog is None:
            parser.error("--synthetic needs --catalog (a new catalog)")
        if not os.path.exists(catalog):
            write_synthetic(catalog, args.synthetic)
        rules, min_size = NO_RULES, 0
    Catalog(catalog, readonly=True).close()  # It exists, and is a catalog.
    width, height = (int(number) for number in args.size.split("x"))
    print(
        f"pydfm {pydfm.__version__}, Textual {textual.__version__}, Python "
        f"{sys.version.split()[0]}, {width} × {height}; catalog {catalog} "
        f"({os.path.getsize(catalog) / 1e9:.2f} GB), {len(args.paths) or 'every'} path(s)",
        flush=True,
    )
    app = TimedApp(catalog, args.paths or None, rules=rules, min_size=min_size)
    before = _rss()
    found: dict[str, float] = {}
    drive: Driver | None = None

    async def run() -> None:
        nonlocal found, drive
        async with app.run_test(size=(width, height)) as pilot:
            drive = Driver(pilot)
            found = await scenario(drive, args.quit_at)

    asyncio.run(run())
    quit_time = time.perf_counter() - found["quit"]
    if app.error is not None:
        print(app.error, file=sys.stderr)
        return 1
    if args.quit_at is not None:
        phase = app.reports[-1][1] if app.reports else "start"
        print(
            f"Quit (q) {found['quit_at']:.1f} s into the load (phase {phase}, "
            f"{'loaded' if app.browser is not None else 'loading'}): the application ended "
            f"{quit_time:.2f} s later (resident before the load {_gib(before)})"
        )
        return 0
    assert drive is not None
    _report(app, drive, found, quit_time)
    return 0


if __name__ == "__main__":
    sys.exit(main())
