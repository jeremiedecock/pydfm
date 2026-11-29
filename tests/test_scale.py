"""Synthetic scale tests: they fail on accidental quadratic behavior.

Each test runs under a time limit far above what a linear algorithm needs at its size (a few
hundredths of a second here) and far below what a quadratic one needs.
"""

import contextlib
import dbm.dumb
import signal
from collections.abc import Iterator
from pathlib import Path
from types import FrameType

import pytest
from conftest import TreeBuilder
from support import run_analysis

from pydfm.core import (
    Analysis,
    remove_redundant_entries,
    remove_unique_items,
    report,
    reverse_dictionary,
)
from pydfm.database import clear_db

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


def test_grouping_and_report_in_memory() -> None:
    """10⁵ files in 10⁴ directories, every content twice: grouping and report."""
    file_dict = {f"/s/d{i % 10_000}/f{i}": f"{i % (N // 2):032x}" for i in range(N)}
    dir_dict = {f"/s/d{j}": f"{j:032x}" for j in range(10_000)} | {"/s": "0" * 32}
    with time_limit(10):
        file_groups = remove_unique_items(reverse_dictionary(file_dict))
        remove_redundant_entries(file_groups, dir_dict)
        text = report(Analysis(file_dict, dir_dict, file_groups, {}, {}))
    assert len(file_groups) == N // 2
    assert text.count("\n") > N


@pytest.mark.xfail(reason="E1: the likeness phase is quadratic (PLAN.md)", strict=True)
def test_likeness_phase(tree: TreeBuilder) -> None:
    """1,500 directories sharing one file: about 10⁶ pairs for the current likeness phase."""
    base = tree({f"d{i}": {"shared": b"shared", "own": f"own {i}"} for i in range(1_500)})
    with time_limit(5):
        run_analysis(base, ["."])


@pytest.mark.xfail(reason="D5: --cleardb is quadratic (PLAN.md)", strict=True)
def test_clear_database(tmp_path: Path) -> None:
    """Clear a database of 10⁴ entries."""
    db_path = tmp_path / "db"
    with dbm.dumb.open(str(db_path), "c") as db:
        for i in range(10_000):
            db[f"/some/path/{i}"] = f"1.0 {i} {i:032x}"
    with time_limit(5):
        clear_db(str(db_path))
