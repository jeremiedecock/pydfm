"""Synthetic scale tests: they fail on accidental quadratic behavior.

Each test runs under a time limit far above what a linear algorithm needs at its size (a few
hundredths of a second here) and far below what a quadratic one needs.

``test_analysis_at_scale`` analyzes a synthetic tree of ``PYDFM_SCALE_FILES`` files (10⁵ by
default): ``PYDFM_SCALE_FILES=10000000 just test tests/test_scale.py -k analysis_at_scale -s``
is the 10⁷-file test of PLAN.md (phases 3 and 4), about 2 minutes and 5 GiB of RAM here; it
prints its times and memory. ``test_rules_at_scale`` measures what the rules of PLAN.md
2.3.10 cost on such a tree holding caches and repositories (phase 4b).
"""

import contextlib
import functools
import gc
import os
import random
import resource
import signal
import time
from collections import Counter
from collections.abc import Callable, Iterator
from types import FrameType

import pytest
from conftest import TreeBuilder
from support import run_analysis

from pydfm.browse import ORDERS, PAGE, SECTIONS, Browser
from pydfm.compare import similar
from pydfm.contents import read_contents
from pydfm.core import analyze_tree
from pydfm.report import format_text, to_json
from pydfm.rules import Masks, Rules
from pydfm.scan import Kind, Tree

pytestmark = pytest.mark.scale

N = 100_000


@contextlib.contextmanager
def time_limit(seconds: float) -> Iterator[None]:
    """Raise TimeoutError if the block lasts more than ``seconds`` (main thread only)."""

    def timeout(signum: int, frame: FrameType | None) -> None:  # pylint: disable=unused-argument
        raise TimeoutError(f"more than {seconds} s")

    previous = signal.signal(signal.SIGALRM, timeout)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def synthetic_tree(directories: int, files_per_directory: int) -> Tree:
    """A root holding ``directories`` directories of files, every content twice.

    Directory ``j`` holds the files ``i = j * files_per_directory + k``, file ``i`` the content
    number ``i`` modulo half the number of files: directories ``j`` and ``j + directories // 2``
    are copies.
    """
    tree = Tree()
    root = tree.append(-1, "/s", Kind.DIRECTORY)
    contents = directories * files_per_directory // 2
    for j in range(directories):
        directory = tree.append(root, f"d{j}", Kind.DIRECTORY)
        for k in range(files_per_directory):
            i = j * files_per_directory + k
            index = tree.append(directory, f"f{i}", Kind.FILE)
            tree.size[index] = 100
            tree.ino[index] = index
            tree.digest[index] = (i % contents).to_bytes(32)
        tree.close(directory)
    tree.close(root)
    return tree


def test_analysis_and_report_in_memory() -> None:
    """10⁵ files in 10⁴ directories, every directory twice: classes, groups and report."""
    tree = synthetic_tree(10_000, N // 10_000)
    with time_limit(10):
        analysis = analyze_tree(tree)
        text = format_text(analysis)
    assert len(analysis.groups) == 5_000
    assert all(group.kind == "directory" for group in analysis.groups)
    assert text.count("\n") > 3 * 5_000


def test_many_directories_sharing_a_file(tree: TreeBuilder) -> None:
    """1,500 directories sharing one file: about 10⁶ pairs for the likeness phase of 3.0 (E1)."""
    base = tree({f"d{i}": {"shared": b"shared", "own": f"own {i}"} for i in range(1_500)})
    with time_limit(5):
        result = run_analysis(base, ["."])
    assert len(result.file_groups) == 1


def test_many_similar_directories(tree: TreeBuilder) -> None:
    """60 directories sharing 100 files each: every pair similar, about 2·10⁵ pair updates."""
    shared = {f"s{number}": f"shared {number}" * 10 for number in range(100)}
    base = tree({f"d{i}": {**shared, "own": f"own {i}"} for i in range(60)})
    with time_limit(10):
        result = run_analysis(base, ["."])
    assert len(result.likeness) == 60 * 59 // 2


def _rss() -> int:
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    return 0


def realistic_tree(  # pylint: disable=too-many-locals
    files: int, per_directory: int = 30, generated: bool = False
) -> Tree:
    """``files`` files with names of real lengths in directories of ``per_directory``: about
    10 % copies (some of whole directories, some of directories with a tenth of their files
    changed: similar directories); the files of a content met once have a unique size (never
    read) or share their size with others (told apart by their partial digests, some of them
    hashed in full), the copies are hashed.

    With ``generated``, one directory in 50 also holds a ``__pycache__`` of 3 files (of
    unique sizes), and one in 500 a ``.git`` (a ``HEAD`` the same in all, a pack of its own):
    about 0.3 % more entries."""
    rnd = random.Random(1)
    contents: list[int] = []
    for number in range(files - files % per_directory):
        if (number // per_directory) % 50 == 49:  # A copy of the previous directory.
            contents.append(contents[number - per_directory])
        elif (number // per_directory) % 50 == 24 and number % 10:  # A near copy.
            contents.append(contents[number - per_directory])
        elif rnd.random() < 0.08 and number:  # A scattered copy.
            contents.append(contents[rnd.randrange(number)])
        else:
            contents.append(number)
    copies = Counter(contents)
    tree = Tree()
    root = tree.append(-1, "/data/photos and music", Kind.DIRECTORY)
    directory = -1
    for number, content in enumerate(contents):
        if number % per_directory == 0:
            if directory >= 0:
                if generated:
                    _generated(tree, directory, number // per_directory - 1)
                tree.close(directory)
            name = f"2019-07-14 holidays {number // per_directory:07}"
            directory = tree.append(root, name, Kind.DIRECTORY)
        index = tree.append(directory, f"IMG_{number:09}.jpg", Kind.FILE)
        tree.ino[index] = index
        if copies[content] == 1 and content % 4:  # Unique sizes: never read.
            tree.size[index] = 10_000_000 + content
            continue
        tree.size[index] = 4096 * (1 + content % 1000)  # Shared sizes.
        tree.partial[index] = (content % 3_000_017).to_bytes(16)
        if copies[content] > 1 or content % 3_000_017 != content:
            tree.digest[index] = content.to_bytes(32)
    tree.close(directory)
    tree.close(root)
    return tree


def _generated(tree: Tree, directory: int, number: int) -> None:
    """Add the generated files of :func:`realistic_tree` to the directory ``directory``."""

    def add(parent: int, name: str, size: int, digest: bytes | None = None) -> None:
        index = tree.append(parent, name, Kind.FILE)
        tree.ino[index], tree.size[index] = index, size
        if digest is not None:  # Known: never read.
            tree.partial[index], tree.digest[index] = digest[:16], digest

    if number % 50 == 7:  # Not among the copies (24, 25, 48 and 49).
        cache = tree.append(directory, "__pycache__", Kind.DIRECTORY)
        for module in range(3):
            add(cache, f"module{module}.cpython-313.pyc", 5_000_000 + 3 * number + module)
        tree.close(cache)
    if number % 500 == 13:
        git = tree.append(directory, ".git", Kind.DIRECTORY)
        add(git, "HEAD", 21, b"HEAD".ljust(32, b"\0"))
        pack = tree.append(tree.append(git, "objects", Kind.DIRECTORY), "pack", Kind.DIRECTORY)
        add(pack, "pack-4f1c.pack", 20_000_000 + number)
        tree.close(pack)
        tree.close(pack - 1)
        tree.close(git)


RECOMMENDED = ["__pycache__/", "*.py[co]", ".mypy_cache/", ".pytest_cache/", ".ruff_cache/"]
"""The Python caches of the recommended list (PLAN.md 2.3.10)."""


def test_rules_at_scale() -> None:
    """What the rules cost (PLAN.md 2.3.10: at most 5 % of the analysis at 10⁷ entries): the
    analysis of a tree holding caches and repositories, with and without ignore rules (the
    atomic units are built in), and the masks alone. Each analysis is timed alone in memory
    (the garbage collector slows down with the objects of another one)."""
    files = int(os.environ.get("PYDFM_SCALE_FILES", N))
    tree = realistic_tree(files, generated=True)
    read_contents(tree, mounts=[])
    rules = Rules(tuple(RECOMMENDED))
    with time_limit(40 * len(tree) / 1e6 + 5):
        start = time.perf_counter()
        masks = Masks(tree, rules)
        masked = time.perf_counter()
        hidden = analyze_tree(tree).groups_inside_units
        without = time.perf_counter() - masked
        gc.collect()
        start_ruled = time.perf_counter()
        ruled = analyze_tree(tree, rules)
        with_rules = time.perf_counter() - start_ruled
    print(
        f"\n{len(tree):,} entries: masks {masked - start:.2f} s, analysis without ignore rules "
        f"{without:.1f} s, with them {with_rules:.1f} s ({(with_rules / without - 1) * 100:+.1f} %)"
    )
    directories = files // 30
    assert len(masks.units) == len(range(13, directories, 500))
    totals = {total.pattern: total.entries for total in ruled.ignored_totals}
    assert totals["__pycache__/"] == len(range(7, directories, 50)) and not totals["*.py[co]"]
    assert hidden == ruled.groups_inside_units == 1  # The HEAD files.
    assert ruled.stats.unverified_files == 0 and not ruled.partial
    assert with_rules < 1.2 * without + 1  # Loose: noise at small sizes.


def test_browser_at_scale() -> None:  # pylint: disable=too-many-locals
    """The browsing layer of the TUI over the analysis of ``PYDFM_SCALE_FILES`` files (PLAN.md
    2.10, phase 5a): the time and memory of ``Browser()``, then of each query of a view
    (at 10⁷ files, each under 90 ms for the exit criterion of 5a)."""
    files = int(os.environ.get("PYDFM_SCALE_FILES", N))
    tree = realistic_tree(files)
    read_contents(tree, mounts=[])
    analysis = analyze_tree(tree)
    gc.collect()
    before = _rss()
    with time_limit(10 * len(tree) / 1e6 + 5):
        start = time.perf_counter()
        browser = Browser(analysis)
        built = time.perf_counter() - start
    added = (_rss() - before) / len(tree)
    root = browser.roots()[0].entry
    deep = root + 2  # The first file of the first directory.
    under = browser.children(root, order="name").page.rows[24].entry  # A near copy.
    last = (len(list(tree.children(root))) - 1) // PAGE * PAGE
    queries: dict[str, Callable[[], object]] = {}
    for order in ORDERS:
        for offset, page in ((0, "first"), (PAGE, "2"), (last, "last")):
            queries[f"children {order} {page}"] = functools.partial(
                browser.children, root, order=order, offset=offset
            )
    for section in SECTIONS:
        queries[f"groups {section}"] = functools.partial(browser.groups, section)
        queries[f"groups {section} page 2"] = functools.partial(
            browser.groups, section, offset=PAGE
        )
        queries[f"groups {section} filtered"] = functools.partial(
            browser.groups, section, min_size=100_000, names="identical"
        )
        queries[f"groups {section} under"] = functools.partial(browser.groups, section, under=root)
        queries[f"groups {section} under a directory"] = functools.partial(
            browser.groups, section, under=under
        )
    queries["where file"] = functools.partial(browser.where, deep)
    queries["where root"] = functools.partial(browser.where, root)
    queries["copies"] = functools.partial(browser.copies, deep, offset=PAGE)
    # The position of the last child of the root in each order (a jump to it, a change of
    # order), its figures known (the first page of each order costs them).
    youngest = browser.children(root, order="name", offset=last).page.rows[-1].entry
    for order in ORDERS:
        queries[f"position {order}"] = functools.partial(browser.position, youngest, order=order)
    queries["roots"] = functools.partial(browser.roots, order="size")
    queries["redundant"] = browser.redundant
    queries["redundant under"] = functools.partial(browser.redundant, under=root)
    queries["group_of"] = functools.partial(browser.group_of, deep)
    queries["entry_of"] = functools.partial(browser.entry_of, browser.path(deep))
    timings = {}
    for name, query in queries.items():
        start = time.perf_counter()
        query()
        timings[name] = time.perf_counter() - start
    slowest = sorted(timings.items(), key=lambda item: -item[1])
    print(
        f"\n{len(tree):,} entries: Browser() {built:.2f} s, +{added:.1f} B/entry; slowest "
        "queries: " + ", ".join(f"{name} {seconds * 1e3:.1f} ms" for name, seconds in slowest[:8])
    )
    assert added < 100, "bytes of RAM per entry"  # About 13: 8 (sizes) + 4 (groups) + 1.
    if files <= N:  # Margins: about 10 times what they take here.
        assert built < 2 and slowest[0][1] < 0.1, slowest[:3]


def test_analysis_at_scale() -> None:  # pylint: disable=too-many-locals
    """The analysis of ``PYDFM_SCALE_FILES`` files: linear, and a bounded memory per entry."""
    files = int(os.environ.get("PYDFM_SCALE_FILES", N))
    before = _rss()
    start = time.perf_counter()
    tree = realistic_tree(files)
    built = time.perf_counter()
    tree_bytes = (_rss() - before) / len(tree)
    with time_limit(40 * len(tree) / 1e6 + 5):  # 40 µs per entry: about 10 times the need.
        read_contents(tree, mounts=[])  # Everything is known: the funnel reads nothing.
        funnel = time.perf_counter()
        analysis = analyze_tree(tree)
        analyzed = time.perf_counter()
        text = format_text(analysis)
        to_json(analysis)
        reported = time.perf_counter()
        pairs = similar(analysis)
        compared = time.perf_counter()
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    entries = len(tree)
    print(
        f"\n{entries:,} entries: tree {built - start:.1f} s ({tree_bytes:.0f} B/entry), funnel "
        f"{funnel - built:.1f} s, analysis {analyzed - funnel:.1f} s "
        f"({(analyzed - funnel) / entries * 1e6:.2f} µs/entry), reports {reported - analyzed:.1f} s,"
        f" similar {compared - reported:.1f} s, peak RSS {peak / 2**30:.2f} GiB "
        f"({(peak - before) / entries:.0f} B/entry), {len(analysis.groups):,} groups, "
        f"{len(analysis.redundant):,} redundant directories, {len(pairs):,} similar pairs"
    )
    assert tree.read_files == 0
    assert analysis.stats.unverified_files == 0 and not analysis.partial
    assert any(group.kind == "directory" for group in analysis.groups)
    assert text.count("\n") > len(analysis.groups)
    assert analysis.redundant and pairs
    for pair in pairs:  # The near copies (by bytes: the files changed are large).
        first, second = (int(side.path[-7:]) for side in (pair.a, pair.b))
        assert (first + 1, second % 50) == (second, 24) and pair.similarity >= 0.5
    assert (peak - before) / entries < 1200, "bytes of RAM per entry"
