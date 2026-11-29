"""Tests of the ``pydfm`` command line (``python3 -m pydfm``)."""

from pathlib import Path

import pytest
from conftest import TreeBuilder
from support import run_cli

from pydfm import __version__
from pydfm.cli import main

COMMON = {"common.txt": "common content\n", "other.txt": "other content\n"}


def test_version(tmp_path: Path, home: Path) -> None:
    completed = run_cli(["--version"], cwd=tmp_path, home=home)
    assert completed.returncode == 0
    assert completed.stdout == f"pydfm {__version__}\n".encode()


def test_help(tmp_path: Path, home: Path) -> None:
    completed = run_cli(["--help"], cwd=tmp_path, home=home)
    assert completed.returncode == 0
    assert completed.stdout.startswith(b"usage: pydfm ")


@pytest.mark.parametrize(
    "args, message",
    [([], b"too few arguments"), (["missing"], b"missing is not a directory")],
    ids=["no-directory", "missing-directory"],
)
def test_usage_errors(tmp_path: Path, home: Path, args: list[str], message: bytes) -> None:
    completed = run_cli(["--nodb", *args], cwd=tmp_path, home=home)
    assert completed.returncode == 2
    assert message in completed.stderr


def test_analysis_without_database(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON, "P2": COMMON, "P3": {"x.txt": "x\n"}})
    completed = run_cli(["--nodb", "."], cwd=base, home=home)
    assert completed.returncode == 0, completed.stderr
    assert b"*** 1 DUPLICATED DIRECTORY ***" in completed.stdout
    assert f"{base}/P1\n".encode() in completed.stdout
    assert f"{base}/P2\n".encode() in completed.stdout
    assert not list(home.iterdir()), "--nodb must not write anything in HOME"


def test_analysis_with_database(tree: TreeBuilder, home: Path) -> None:
    """The database is created next to ``--db PATH`` (PATH must exist: D3)."""
    base = tree({"P1": COMMON, "P2": COMMON})
    db_path = base.parent / "db"
    db_path.touch()
    completed = run_cli(["--db", db_path, "."], cwd=base, home=home)
    assert completed.returncode == 0, completed.stderr
    assert f"Using {db_path} database".encode() in completed.stdout
    assert (base.parent / "db.dat").is_file()
    completed = run_cli(["--db", db_path, "--printdb"], cwd=base, home=home)
    assert b"4 files are recorded in" in completed.stdout
    completed = run_cli(["--db", db_path, "--cleardb"], cwd=base, home=home)
    assert completed.returncode == 0
    completed = run_cli(["--db", db_path, "--printdb"], cwd=base, home=home)
    assert completed.stdout == b"Empty database.\n"


def test_main_returns_the_exit_status(
    tree: TreeBuilder, capsys: pytest.CaptureFixture[str]
) -> None:
    """The console entry point (pydfm.cli:main) returns the status instead of exiting."""
    base = tree({"P1": COMMON, "P2": COMMON})
    assert main(["--nodb", str(base)]) == 0
    assert "DUPLICATED DIRECTORY" in capsys.readouterr().out
