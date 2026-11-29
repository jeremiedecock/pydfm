"""Tests of the ``pydfm`` command line (``python3 -m pydfm``)."""

import json
from pathlib import Path

import pytest
from conftest import TreeBuilder
from support import run_cli, skip_if_root

from pydfm import __version__
from pydfm.cli import EXIT_DUPLICATES, EXIT_ERROR, EXIT_NOTHING, EXIT_PARTIAL, main

COMMON = {"common.txt": "common content\n", "other.txt": "other content\n"}


def test_version(tmp_path: Path, home: Path) -> None:
    completed = run_cli(["--version"], cwd=tmp_path, home=home)
    assert completed.returncode == 0
    assert completed.stdout == f"pydfm {__version__}\n".encode()


def test_help(tmp_path: Path, home: Path) -> None:
    completed = run_cli(["--help"], cwd=tmp_path, home=home)
    assert completed.returncode == 0
    assert completed.stdout.startswith(b"usage: pydfm ")
    assert b"exit status:" in completed.stdout


@pytest.mark.parametrize(
    "args, message",
    [
        ([], b"the following arguments are required: DIRECTORY"),
        (["missing"], b"missing is not a directory"),
        (["--nodb", "."], b"unrecognized arguments: --nodb"),
    ],
    ids=["no-directory", "missing-directory", "removed-option"],
)
def test_usage_errors(tmp_path: Path, home: Path, args: list[str], message: bytes) -> None:
    completed = run_cli(args, cwd=tmp_path, home=home)
    assert completed.returncode == EXIT_ERROR
    assert message in completed.stderr


def test_text_report(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON, "P2": COMMON, "P3": {"x.txt": "x\n"}})
    completed = run_cli(["."], cwd=base, home=home)
    assert completed.returncode == EXIT_DUPLICATES, completed.stderr
    assert b"*** 1 GROUP OF DUPLICATED DIRECTORIES, UP TO 29 B RECOVERABLE ***" in completed.stdout
    assert b"2 copies of 29 B (2 files each), names identical:\n" in completed.stdout
    assert f"  {base}/P1\n  {base}/P2\n".encode() in completed.stdout
    assert b"*** NO DUPLICATED FILES ***" in completed.stdout
    assert completed.stderr == b"", "no progress when stderr is not a terminal"
    assert not list(home.iterdir()), "nothing written in HOME"


def test_json_report(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON, "P2": COMMON, "P3": {"x.txt": "x\n"}})
    completed = run_cli(["--json", "P1", "P2", "P3", "P1/"], cwd=base, home=home)
    assert completed.returncode == EXIT_DUPLICATES, completed.stderr
    report = json.loads(completed.stdout)
    assert report["pydfm"] == __version__
    assert report["hash"] == "sha256"
    assert report["partial"] is False
    assert [root["status"] for root in report["roots"]] == [
        "scanned",
        "scanned",
        "scanned",
        "same-directory",
    ]
    assert report["roots"][3]["other"] == str(base / "P1")
    assert report["stats"]["files"] == 5
    [group] = report["groups"]
    assert group["kind"] == "directory"
    assert group["size"] == 29
    assert group["recoverable"] == 29
    assert [member["path"] for member in group["members"]] == [str(base / "P1"), str(base / "P2")]
    assert report["issues"] == []


def test_nothing_found(tree: TreeBuilder, home: Path) -> None:
    base = tree({"x": "x\n", "y": "y\n", "empty1": b"", "empty2": b""})
    completed = run_cli(["."], cwd=base, home=home)
    assert completed.returncode == EXIT_NOTHING, completed.stderr
    assert b"*** NO DUPLICATED DIRECTORIES ***" in completed.stdout
    assert b"2 empty files and 0 empty directories" in completed.stdout


@skip_if_root
def test_partial_analysis(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON, "P2": {**COMMON, "locked.txt": "locked\n"}, "P3": COMMON})
    (base / "P2" / "locked.txt").chmod(0)
    completed = run_cli(["."], cwd=base, home=home)
    assert completed.returncode == EXIT_PARTIAL, completed.stderr
    assert b"*** 1 ERROR: PARTIAL ANALYSIS ***" in completed.stdout
    assert f"unreadable: {base}/P2/locked.txt: Permission denied\n".encode() in completed.stdout
    assert f"  {base}/P1\n  {base}/P3\n".encode() in completed.stdout


def test_main_returns_the_exit_status(
    tree: TreeBuilder, capsys: pytest.CaptureFixture[str]
) -> None:
    """The console entry point (pydfm.cli:main) returns the status instead of exiting."""
    base = tree({"P1": COMMON, "P2": COMMON})
    assert main([str(base)]) == EXIT_DUPLICATES
    assert "DUPLICATED DIRECTORIES" in capsys.readouterr().out


def test_internal_error(
    tree: TreeBuilder, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash never reads as "duplicates found" (PLAN.md I9)."""
    base = tree({"P1": COMMON})

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("pydfm.cli.analyze", crash)
    assert main([str(base)]) == EXIT_ERROR
    assert "pydfm: internal error" in capsys.readouterr().err
