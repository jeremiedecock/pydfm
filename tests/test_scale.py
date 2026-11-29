"""Synthetic scale tests: they fail on accidental quadratic behavior.

Each test runs under a time limit far above what a linear algorithm needs at its size (a few
hundredths of a second here) and far below what a quadratic one needs.

``test_analysis_at_scale`` analyzes a synthetic tree of ``PYDFM_SCALE_FILES`` files (10⁵ by
default): ``PYDFM_SCALE_FILES=10000000 just test tests/test_scale.py -k at_scale -s`` is the
10⁷-file test of PLAN.md (phase 3), about 90 s and 5 GiB of RAM here; it prints its
times and memory.
"""

import contextlib
import os
import random
import resource
import signal
import time
from collections import Counter
from collections.abc import Iterator
from types import FrameType

import pytest
from conftest import TreeBuilder
from support import run_analysis

from pydfm.contents import read_contents
from pydfm.core import analyze_tree
from pydfm.report import format_text, to_json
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


def _rss() -> int:
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    return 0


def realistic_tree(files: int, per_directory: int = 30) -> Tree:
    """``files`` files with names of real lengths in directories of ``per_directory``: about
    10 % copies (some of whole directories); the files of a content met once have a unique
    size (never read) or share their size with others (told apart by their partial digests,
    some of them hashed in full), the copies are hashed."""
    rnd = random.Random(1)
    contents: list[int] = []
    for number in range(files - files % per_directory):
        if (number // per_directory) % 50 == 49:  # A copy of the previous directory.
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


def test_analysis_at_scale() -> None:
    """The analysis of ``PYDFM_SCALE_FILES`` files: linear, and a bounded memory per entry."""
    files = int(os.environ.get("PYDFM_SCALE_FILES", N))
    before = _rss()
    start = time.perf_counter()
    tree = realistic_tree(files)
    built = time.perf_counter()
    tree_bytes = (_rss() - before) / len(tree)
    with time_limit(30 * len(tree) / 1e6 + 5):  # 30 µs per entry: about 10 times the need.
        read_contents(tree, mounts=[])  # Everything is known: the funnel reads nothing.
        funnel = time.perf_counter()
        analysis = analyze_tree(tree)
        analyzed = time.perf_counter()
        text = format_text(analysis)
        to_json(analysis)
        reported = time.perf_counter()
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    entries = len(tree)
    print(
        f"\n{entries:,} entries: tree {built - start:.1f} s ({tree_bytes:.0f} B/entry), funnel "
        f"{funnel - built:.1f} s, analysis {analyzed - funnel:.1f} s "
        f"({(analyzed - funnel) / entries * 1e6:.2f} µs/entry), reports {reported - analyzed:.1f} s,"
        f" peak RSS {peak / 2**30:.2f} GiB ({(peak - before) / entries:.0f} B/entry), "
        f"{len(analysis.groups):,} groups"
    )
    assert tree.read_files == 0
    assert analysis.stats.unverified_files == 0 and not analysis.partial
    assert any(group.kind == "directory" for group in analysis.groups)
    assert text.count("\n") > len(analysis.groups)
    assert (peak - before) / entries < 1200, "bytes of RAM per entry"
