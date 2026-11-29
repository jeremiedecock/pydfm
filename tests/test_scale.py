"""Synthetic scale tests: they fail on accidental quadratic behavior.

Each test runs under a time limit far above what a linear algorithm needs at its size (a few
hundredths of a second here) and far below what a quadratic one needs.
"""

import contextlib
import signal
from collections.abc import Iterator
from types import FrameType

import pytest
from conftest import TreeBuilder
from support import run_analysis

from pydfm.core import analyze_tree
from pydfm.report import format_text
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
