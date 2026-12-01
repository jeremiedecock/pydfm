"""Tests of the ``pydfm`` command line (``python3 -m pydfm``)."""

import json
from pathlib import Path

import pytest
from conftest import TreeBuilder
from support import Entry, run_cli, scan_and_report, skip_if_root

from pydfm import __version__
from pydfm.cli import (
    EXIT_DUPLICATES,
    EXIT_ERROR,
    EXIT_INTERRUPTED,
    EXIT_NOTHING,
    EXIT_PARTIAL,
    main,
)

COMMON = {"common.txt": "common content\n", "other.txt": "other content\n"}

RULES = "Rules: ignoring nothing; atomic units: '*.git', '.hg', '.svn', '.bzr'."
"""The rules line of the reports without rules of the user."""


def catalog_of(home: Path) -> Path:
    """The default catalog for ``HOME=home``."""
    return home / ".local" / "share" / "pydfm" / "catalog.sqlite"


def test_version(tmp_path: Path, home: Path) -> None:
    completed = run_cli(["--version"], cwd=tmp_path, home=home)
    assert completed.returncode == 0
    assert completed.stdout == f"pydfm {__version__}\n".encode()


@pytest.mark.parametrize(
    "command", [[], ["scan"], ["report"], ["similar"], ["diff"], ["where"], ["forget"]]
)
def test_help(tmp_path: Path, home: Path, command: list[str]) -> None:
    completed = run_cli([*command, "--help"], cwd=tmp_path, home=home)
    assert completed.returncode == 0
    assert completed.stdout.startswith(b"usage: pydfm ")


@pytest.mark.parametrize(
    "args, message",
    [
        ([], b"the following arguments are required: COMMAND"),
        (["."], b"invalid choice: '.'"),
        (["scan"], b"the following arguments are required: ROOT"),
        (["scan", "missing"], b"missing is not a directory"),
        (["scan", "--nodb", "."], b"unrecognized arguments: --nodb"),
        (["report", "--min-size", "lots", "."], b"invalid size: 'lots'"),
        (["report"], b"no catalog at "),
        (["where", "."], b"no catalog at "),
        (["scan", "--config", "missing.toml", "."], b"no configuration file at missing.toml"),
        (["scan", "--mode", "quick", "."], b"invalid choice: 'quick'"),
        (["scan", "--readers", "0", "."], b"must be at least 1"),
        (["scan", "--device-type", "usb", "."], b"invalid choice: 'usb'"),
        (["similar", "--min-similarity", "0"], b"must be more than 0 and at most 100"),
        (["similar", "--min-similarity", "half"], b"invalid percentage: 'half'"),
        (["similar", "--limit", "-1"], b"must be 0 (all) or more"),
        (["similar"], b"no catalog at "),
        (["diff", "a"], b"the following arguments are required: DIR_B"),
        (["diff", "a", "b"], b"no catalog at "),
    ],
    ids=[
        "no-command",
        "old-form",
        "no-root",
        "missing-directory",
        "removed-option",
        "bad-size",
        "no-catalog",
        "where-no-catalog",
        "missing-config",
        "bad-mode",
        "no-reader",
        "bad-device-type",
        "zero-similarity",
        "bad-similarity",
        "bad-limit",
        "similar-no-catalog",
        "diff-one-directory",
        "diff-no-catalog",
    ],
)
def test_usage_errors(tmp_path: Path, home: Path, args: list[str], message: bytes) -> None:
    completed = run_cli(args, cwd=tmp_path, home=home)
    assert completed.returncode == EXIT_ERROR
    assert message in completed.stderr
    assert b"Traceback" not in completed.stderr
    assert not catalog_of(home).exists()


def test_scan_summary(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON, "P2": COMMON, "P3": {"x.txt": "x\n"}})
    completed = run_cli(["scan", "."], cwd=base, home=home)
    assert completed.returncode == EXIT_NOTHING, completed.stderr
    assert f"Catalog: {catalog_of(home)}\n".encode() in completed.stdout
    assert b"Scanned: 4 directories, 5 files (60 B)" in completed.stdout
    assert b"Read and hashed with SHA-256: 4 files (58 B)" in completed.stdout
    assert b"Not read, no other file of the same size: 1 file (2 B).\n" in completed.stdout
    assert completed.stderr == b"", "no progress when stderr is not a terminal"
    assert catalog_of(home).is_file()
    again = run_cli(["scan", "."], cwd=base, home=home)
    assert b"not read again: " in again.stdout


def test_text_report(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON, "P2": COMMON, "P3": {"x.txt": "x\n"}})
    completed = scan_and_report(["."], cwd=base, home=home)
    assert completed.returncode == EXIT_DUPLICATES, completed.stderr
    assert b"*** 1 GROUP OF DUPLICATED DIRECTORIES, UP TO 29 B RECOVERABLE ***" in completed.stdout
    assert b"2 copies of 29 B (2 files each), names identical:\n" in completed.stdout
    assert f"  {base}/P1\n  {base}/P2\n".encode() in completed.stdout
    assert f"  {base} (scanned ".encode() in completed.stdout
    assert b"*** NO DUPLICATED FILES ***" in completed.stdout
    assert completed.stderr == b""


def test_report_of_the_whole_catalog(tree: TreeBuilder, home: Path) -> None:
    base = tree({"A": {"P1": COMMON, "a": "a"}, "B": {"P2": COMMON, "b": "b"}})
    run_cli(["scan", "A"], cwd=base, home=home)
    run_cli(["scan", "B"], cwd=base, home=home)
    completed = run_cli(["report"], cwd=base, home=home)
    assert completed.returncode == EXIT_DUPLICATES, completed.stderr
    assert f"  {base}/A/P1\n  {base}/B/P2\n".encode() in completed.stdout
    only_a = run_cli(["report", "A"], cwd=base, home=home)
    assert only_a.returncode == EXIT_NOTHING, only_a.stderr


def test_json_report(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON, "P2": COMMON, "P3": {"x.txt": "x\n"}})
    run_cli(["scan", "."], cwd=base, home=home)
    completed = run_cli(["report", "--json", "P1", "P2", "P3", "P1/"], cwd=base, home=home)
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
    assert isinstance(report["roots"][0]["scanned_ns"], int)
    assert report["stats"]["files"] == 5
    [group] = report["groups"]
    assert group["kind"] == "directory"
    assert group["size"] == 29
    assert group["recoverable"] == 29
    assert [member["path"] for member in group["members"]] == [str(base / "P1"), str(base / "P2")]
    assert report["issues"] == []


def test_min_size(tree: TreeBuilder, home: Path) -> None:
    base = tree({"a": {"small": "s", "big": b"b" * 2000}, "b": {"small": "s", "big": b"b" * 2000}})
    (base / "b" / "extra").write_text("e")
    run_cli(["scan", "."], cwd=base, home=home)
    everything = run_cli(["report", "--json", "."], cwd=base, home=home)
    assert [group["size"] for group in json.loads(everything.stdout)["groups"]] == [2000, 1]
    big = run_cli(["report", "--min-size", "1KiB", "."], cwd=base, home=home)
    assert big.returncode == EXIT_DUPLICATES
    assert b"Groups of less than 1.0 KiB per copy not shown." in big.stdout
    assert b"1 GROUP OF DUPLICATED FILES" in big.stdout
    nothing = run_cli(["report", "--min-size", "1MiB", "."], cwd=base, home=home)
    assert nothing.returncode == EXIT_NOTHING


def test_nothing_found(tree: TreeBuilder, home: Path) -> None:
    base = tree({"x": "x\n", "y": "y\n", "empty1": b"", "empty2": b""})
    completed = scan_and_report(["."], cwd=base, home=home)
    assert completed.returncode == EXIT_NOTHING, completed.stderr
    assert b"*** NO DUPLICATED DIRECTORIES ***" in completed.stdout
    assert b"2 empty files and 0 empty directories" in completed.stdout


@skip_if_root
def test_partial_scan_and_analysis(tree: TreeBuilder, home: Path) -> None:
    locked = "locked content\n"  # The size of a file of COMMON: it needs to be read.
    base = tree({"P1": COMMON, "P2": {**COMMON, "locked.txt": locked}, "P3": COMMON})
    (base / "P2" / "locked.txt").chmod(0)
    scanned = run_cli(["scan", "."], cwd=base, home=home)
    assert scanned.returncode == EXIT_PARTIAL, scanned.stderr
    assert b"*** 1 ERROR: PARTIAL SCAN ***" in scanned.stdout
    completed = run_cli(["report", "."], cwd=base, home=home)
    assert completed.returncode == EXIT_PARTIAL, completed.stderr
    assert b"*** 1 ERROR: PARTIAL ANALYSIS ***" in completed.stdout
    assert f"unreadable: {base}/P2/locked.txt: Permission denied\n".encode() in completed.stdout
    assert f"  {base}/P1\n  {base}/P3\n".encode() in completed.stdout


def test_path_not_in_the_catalog(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON, "P2": COMMON, "other": {}})
    run_cli(["scan", "P1", "P2"], cwd=base, home=home)
    completed = run_cli(["report", "P1", "P2", "other"], cwd=base, home=home)
    assert completed.returncode == EXIT_PARTIAL, completed.stderr
    assert f"not-in-catalog: {base}/other: not in the catalog".encode() in completed.stdout
    where = run_cli(["where", "other"], cwd=base, home=home)
    assert where.returncode == EXIT_ERROR
    assert b"other is not in the catalog" in where.stderr


def test_excludes(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": {**COMMON, "x.tmp": "1"}, "P2": {**COMMON, "x.tmp": "2"}, "cache": COMMON})
    completed = run_cli(
        ["scan", "--exclude", "*.tmp", "--exclude", f"{base}/cache", "."], cwd=base, home=home
    )
    assert completed.returncode == EXIT_NOTHING, completed.stderr
    assert b"*** 3 EXCLUDED ENTRIES, NOT SCANNED ***" in completed.stdout
    assert f"{base}/P1/x.tmp: matches '*.tmp'\n".encode() in completed.stdout
    report = run_cli(["report", "--json", "."], cwd=base, home=home)
    assert report.returncode == EXIT_DUPLICATES, "excluded entries do not make it partial"
    groups = json.loads(report.stdout)["groups"]
    assert [group["kind"] for group in groups] == ["file", "file"], "P1, P2 hold excluded files"


def test_configuration_file(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": {**COMMON, "x.tmp": "1"}, "P2": {**COMMON, "x.tmp": "2"}})
    config = home / ".config" / "pydfm" / "config.toml"
    config.parent.mkdir(parents=True)
    catalog = home / "my-catalog.sqlite"
    config.write_text(
        f'catalog = "{catalog}"\n[scan]\nexclude = ["*.tmp"]\n[report]\nmin_size = "20 B"\n'
    )
    scanned = run_cli(["scan", "."], cwd=base, home=home)
    assert scanned.returncode == EXIT_NOTHING, scanned.stderr
    assert catalog.is_file() and not catalog_of(home).exists()
    report = run_cli(["report", "--json", "."], cwd=base, home=home)
    assert json.loads(report.stdout)["min_size"] == 20
    assert [group["size"] for group in json.loads(report.stdout)["groups"]] == []
    config.write_text("[scan]\nexclude = '*.tmp'\n")
    bad = run_cli(["report", "."], cwd=base, home=home)
    assert bad.returncode == EXIT_ERROR
    assert b"exclude must be a list of strings" in bad.stderr


def test_rules(tree: TreeBuilder, home: Path) -> None:
    """The ignore rules of the configuration and of the options, in the scan summary and the
    reports (PLAN.md 2.3.10)."""
    pkg: dict[str, Entry] = {"m.py": "m = 1\n"}
    generated: dict[str, Entry] = {
        "pkg": {**pkg, "__pycache__": {"m.cpython-313.pyc": "compiled code\n"}},
        ".mypy_cache": {"m.data.json": "{}\n"},
    }
    base = tree({"c1": {**COMMON, **generated}, "c2": {**COMMON, "pkg": pkg}})
    config = home / ".config" / "pydfm" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[rules]\nignore = ["__pycache__/"]\n')
    scanned = run_cli(["scan", "--ignore", ".mypy_cache/", "."], cwd=base, home=home)
    assert scanned.returncode == EXIT_NOTHING, scanned.stderr
    assert b"Read and hashed with SHA-256: 6 files (70 B)" in scanned.stdout
    assert b"Not read, ignored by the rules: 2 files (17 B).\n" in scanned.stdout
    rules = "Rules: ignoring '__pycache__/', '.mypy_cache/'; atomic units: '*.git', '.hg', "
    assert f"{rules}'.svn', '.bzr'.\n".encode() in scanned.stdout

    report = run_cli(["report", "--ignore", ".mypy_cache/", "."], cwd=base, home=home)
    assert report.returncode == EXIT_DUPLICATES, report.stderr
    assert f"  {base} (scanned ".encode() in report.stdout
    assert b"other rules" not in report.stdout
    assert f"{rules}'.svn', '.bzr'.\n".encode() in report.stdout
    assert (
        "2 copies of 35 B (3 files each), identical except ignored entries, names identical:\n"
        f"  {base}/c1 (+ 2 ignored entries of 17 B)\n"
        f"  {base}/c2\n"
    ).encode() in report.stdout
    assert (
        "*** 2 IGNORED ENTRIES OF 17 B, ANALYZED AS IF DELETED ***\n\n"
        "By rule (the top-most entries matching it, with what they hold):\n"
        "  '__pycache__/': 1 entry of 14 B\n"
        "  '.mypy_cache/': 1 entry of 3 B\n\n"
        "The directories holding the most of them:\n"
        f"  {base}/c1/pkg: 1 entry of 14 B\n"
        f"  {base}/c1: 1 entry of 3 B\n"
    ).encode() in report.stdout
    as_json = json.loads(
        run_cli(["report", "--json", "--ignore", ".mypy_cache/", "."], cwd=base, home=home).stdout
    )
    assert as_json["rules"]["ignore"] == as_json["roots"][0]["rules"]["ignore"]
    assert as_json["rules"]["ignore"] == ["__pycache__/", ".mypy_cache/"]
    assert [(m["ignored"], m["ignored_bytes"]) for m in as_json["groups"][0]["members"]] == [
        (2, 17),
        (0, 0),
    ]
    assert as_json["ignored_totals"] == [
        {"pattern": "__pycache__/", "entries": 1, "bytes": 14},
        {"pattern": ".mypy_cache/", "entries": 1, "bytes": 3},
    ]
    assert [item["path"] for item in as_json["ignored_directories"]] == [
        str(base / "c1" / "pkg"),
        str(base / "c1"),
    ]

    where = run_cli(["where", "--ignore", ".mypy_cache/", "c1"], cwd=base, home=home)
    assert where.returncode == EXIT_DUPLICATES, where.stderr
    assert (
        f"{base}/c1: directory of 35 B (3 files) + 2 ignored entries of 17 B, 1 other copy\n"
    ).encode() in where.stdout
    diff = run_cli(["diff", "--json", "--ignore", ".mypy_cache/", "c1", "c2"], cwd=base, home=home)
    assert diff.returncode == EXIT_NOTHING, diff.stderr
    assert json.loads(diff.stdout)["a"]["ignored"] == 2

    # The configuration only: .mypy_cache is compared, its file never hashed (a unique size).
    other = run_cli(["report", "."], cwd=base, home=home)
    assert other.returncode == EXIT_DUPLICATES, other.stderr
    assert (
        f"  {base} (scanned ".encode() in other.stdout
        and b", scanned with other rules: ignoring '__pycache__/', '.mypy_cache/')\n"
        in other.stdout
    )
    assert f"  {base}/c1/pkg (+ 1 ignored entry of 14 B)\n  {base}/c2/pkg\n".encode() in (
        other.stdout
    )
    # The rule of the configuration dropped: the .pyc file is compared, never hashed although
    # other.txt has its size.
    unverified = run_cli(
        ["report", "--no-ignore", "--ignore", ".mypy_cache/", "."], cwd=base, home=home
    )
    assert unverified.returncode == EXIT_PARTIAL, unverified.stderr
    assert b"Rules: ignoring '.mypy_cache/'; atomic units" in unverified.stdout
    assert b"the other rules of its scan, which ignored '__pycache__/', '.mypy_cache/'" in (
        unverified.stdout
    )


def test_cache_tag_rule(tree: TreeBuilder, home: Path) -> None:
    """The rule of the cache directories, from the options or the configuration (PLAN.md
    2.3.10), in the scan summary and the reports."""
    tag = "Signature: 8a477f597d28d172789f06886806bc55\n"
    target: dict[str, Entry] = {"CACHEDIR.TAG": tag, "x.o": "object\n"}
    base = tree({"c1": {**COMMON, "target": target}, "c2": COMMON})
    scanned = run_cli(["scan", "--ignore-cache-tags", "."], cwd=base, home=home)
    assert scanned.returncode == EXIT_NOTHING, scanned.stderr
    rules = b"Rules: ignoring cache directories (CACHEDIR.TAG); atomic units: '*.git', '.hg'"
    assert rules in scanned.stdout
    size = len(tag) + len("object\n")
    report = run_cli(["report", "--ignore-cache-tags", "."], cwd=base, home=home)
    assert report.returncode == EXIT_DUPLICATES, report.stderr
    assert rules in report.stdout and b"other rules" not in report.stdout
    assert f"  {base}/c1 (+ 1 ignored entry of {size} B)\n".encode() in report.stdout
    assert f"  cache directories (CACHEDIR.TAG): 1 entry of {size} B\n".encode() in report.stdout
    as_json = json.loads(
        run_cli(["report", "--json", "--ignore-cache-tags", "."], cwd=base, home=home).stdout
    )
    assert as_json["rules"]["ignore_cache_tags"] is True
    assert as_json["roots"][0]["rules"]["ignore_cache_tags"] is True
    assert as_json["ignored_totals"] == [{"pattern": None, "entries": 1, "bytes": size}]

    config = home / ".config" / "pydfm" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[rules]\nignore_cache_tags = true\n")
    assert rules in run_cli(["report", "."], cwd=base, home=home).stdout
    dropped = run_cli(["report", "--no-ignore", "."], cwd=base, home=home)
    assert dropped.returncode == EXIT_DUPLICATES, dropped.stderr
    assert b"Rules: ignoring nothing; atomic units" in dropped.stdout
    assert b", scanned with other rules: ignoring cache directories (CACHEDIR.TAG))\n" in (
        dropped.stdout
    )
    assert (
        rules
        in run_cli(
            ["report", "--no-ignore", "--ignore-cache-tags", "."], cwd=base, home=home
        ).stdout
    )


def test_atomic_units_in_the_reports(tree: TreeBuilder, home: Path) -> None:
    """Units and the entries inside them are flagged, the groups only inside units counted."""
    library = {"x.jpg": "picture 1\n", "y.jpg": "picture 2\n"}
    base = tree(
        {
            "a": {"Photos.lib": library, "x.jpg": "picture 1\n"},
            "b": {"Photos.lib": library},
            "c": {"Other.lib": {"y.jpg": "picture 2\n"}},
        }
    )
    run_cli(["scan", "."], cwd=base, home=home)
    completed = run_cli(["report", "--atomic", "*.lib/", "."], cwd=base, home=home)
    assert completed.returncode == EXIT_DUPLICATES, completed.stderr
    assert b"atomic units: '*.git', '.hg', '.svn', '.bzr', '*.lib/'.\n" in completed.stdout
    assert b"Duplicates only inside atomic units, not listed: 1 group.\n" in completed.stdout
    assert f"  {base}/a/Photos.lib (atomic unit)\n".encode() in completed.stdout
    assert f"  {base}/b/Photos.lib (atomic unit)\n".encode() in completed.stdout
    assert f"  {base}/a/Photos.lib/x.jpg (inside an atomic unit)\n".encode() in completed.stdout
    assert f"{base}/c/Other.lib/y.jpg".encode() not in completed.stdout
    as_json = json.loads(
        run_cli(["report", "--json", "--atomic", "*.lib/", "."], cwd=base, home=home).stdout
    )
    assert as_json["groups_inside_units"] == 1
    flags = {
        member["path"]: (member["unit"], member["inside_unit"])
        for group in as_json["groups"]
        for member in group["members"]
    }
    assert flags[str(base / "a" / "Photos.lib")] == (True, False)
    assert flags[str(base / "a" / "Photos.lib" / "x.jpg")] == (False, True)
    plain = run_cli(["report", "."], cwd=base, home=home)
    assert b"(atomic unit)" not in plain.stdout
    assert b"(inside an atomic unit)" not in plain.stdout
    assert f"  {base}/c/Other.lib/y.jpg\n".encode() in plain.stdout


def test_explicit_catalog(tree: TreeBuilder, home: Path) -> None:
    base = tree({"data": {"P1": COMMON, "P2": COMMON}})
    catalog = base / "data" / "catalog.sqlite"
    completed = run_cli(["scan", "--catalog", str(catalog), "data"], cwd=base, home=home)
    assert completed.returncode == EXIT_NOTHING, completed.stderr
    assert f"{catalog}: the pydfm catalog".encode() in completed.stdout, "never scanned"
    report = run_cli(
        ["report", "--catalog", str(catalog), "data/P1", "data/P2"], cwd=base, home=home
    )
    assert report.returncode == EXIT_DUPLICATES, report.stderr
    assert not list(home.iterdir())


def test_where(tree: TreeBuilder, home: Path) -> None:
    base = tree(
        {
            "photos": {"a.jpg": "a" * 10, "b.jpg": "b" * 10},
            "backup": {"photos": {"a.jpg": "a" * 10, "b.jpg": "b" * 10}},
            "renamed": {"one.jpg": "a" * 10, "two.jpg": "b" * 10},
            "unique": {"c.jpg": "c"},
        }
    )
    run_cli(["scan", "."], cwd=base, home=home)
    completed = run_cli(["where", "photos", "unique/c.jpg"], cwd=base, home=home)
    assert completed.returncode == EXIT_DUPLICATES, completed.stderr
    assert completed.stdout.decode() == (
        f"{RULES}\n"
        "\n"
        f"{base}/photos: directory of 20 B (2 files), 2 other copies\n"
        f"  {base}/backup/photos\n"
        f"  {base}/renamed (names differ)\n"
        "\n"
        f"{base}/unique/c.jpg: file of 1 B, no copy\n"
    )
    unique = run_cli(["where", "--json", "unique"], cwd=base, home=home)
    assert unique.returncode == EXIT_NOTHING
    [location] = json.loads(unique.stdout)["locations"]
    assert (location["kind"], location["state"], location["copies"]) == ("directory", "ok", [])


def test_similar(tree: TreeBuilder, home: Path) -> None:
    files = {f"{number}.jpg": str(number) * 100 for number in range(4)}
    base = tree(
        {
            "photos": {**files, "notes.txt": "notes\n"},
            "backup": {
                "2019": dict(list(files.items())[:2]),
                "2020": dict(list(files.items())[2:]),
            },
            "other": {"a": "a" * 50, "b": "b" * 50},
            "again": {"a": "a" * 50, "c": "c" * 60},
        }
    )
    run_cli(["scan", "."], cwd=base, home=home)
    completed = run_cli(["similar"], cwd=base, home=home)
    assert completed.returncode == EXIT_DUPLICATES, completed.stderr
    lines = completed.stdout.decode().split("\n")
    assert lines[2:6] == [
        RULES,
        "",
        "*** 1 PAIR OF SIMILAR DIRECTORIES (AT LEAST 50% ALIKE), BY BYTES IN COMMON ***",
        "",
    ]
    assert lines[8:11] == [
        "98% alike, 400 B in common (4 files):",
        f"  {base}/backup: 400 B (4 files), 100% in the other",
        f"  {base}/photos: 406 B (5 files), 98% in the other",
    ]
    data = json.loads(
        run_cli(["similar", "--json", "--min-similarity", "30%"], cwd=base, home=home).stdout
    )
    assert [(pair["a"]["path"], pair["b"]["path"]) for pair in data["pairs"]] == [
        (str(base / "backup"), str(base / "photos")),
        (str(base / "again"), str(base / "other")),
    ]
    assert data["total"] == 2 and not data["partial"]
    limited = run_cli(["similar", "--min-similarity", "30", "--limit", "1"], cwd=base, home=home)
    assert b"*** 2 PAIRS OF SIMILAR" in limited.stdout
    assert b"Only the first 1 are shown (--limit)." in limited.stdout
    nothing = run_cli(["similar", "--min-size", "1KiB"], cwd=base, home=home)
    assert nothing.returncode == EXIT_NOTHING
    assert b"*** NO SIMILAR DIRECTORIES (AT LEAST 50% ALIKE) ***" in nothing.stdout


def test_diff(tree: TreeBuilder, home: Path) -> None:
    base = tree(
        {
            "a": {"same.txt": "same\n", "moved.txt": "moved\n", "only.txt": "only\n"},
            "b": {"same.txt": "same\n", "sub": {"moved.txt": "moved\n"}},
            "c": {"same.txt": "same\n", "moved.txt": "moved\n", "only.txt": "only\n"},
        }
    )
    run_cli(["scan", "."], cwd=base, home=home)
    completed = run_cli(["diff", "a", "b"], cwd=base, home=home)
    assert completed.returncode == EXIT_DUPLICATES, completed.stderr
    assert completed.stdout.decode().split("\n")[:8] == [
        f"A: {base}/a: 16 B (3 files)",
        f"B: {base}/b: 11 B (2 files)",
        RULES,
        "In common: 11 B (2 files), 68% of A and 100% of B (68% alike); identical at the same "
        "paths: 5 B (1 file).",
        "",
        "R  moved.txt -> sub/moved.txt (6 B)",
        "-  only.txt (5 B)",
        "",
    ]
    same = run_cli(["diff", "--json", "a", "c"], cwd=base, home=home)
    assert same.returncode == EXIT_NOTHING
    assert json.loads(same.stdout)["differences"] == []
    overlap = run_cli(["diff", "a", "."], cwd=base, home=home)
    assert overlap.returncode == EXIT_ERROR
    assert b"overlap: nothing to compare" in overlap.stderr
    missing = run_cli(["diff", "a", "/"], cwd=base, home=home)
    assert missing.returncode == EXIT_ERROR
    assert b"/ is not in the catalog (scan it first)" in missing.stderr
    a_file = run_cli(["diff", "a/only.txt", "b"], cwd=base, home=home)
    assert a_file.returncode == EXIT_ERROR
    assert b"a/only.txt is not a directory" in a_file.stderr


@skip_if_root
def test_partial_diff(tree: TreeBuilder, home: Path) -> None:
    base = tree({"a": {"x": "x\n", "locked": {"y": "y\n"}}, "b": {"x": "x\n"}})
    (base / "a" / "locked").chmod(0)
    try:
        run_cli(["scan", "."], cwd=base, home=home)
        completed = run_cli(["diff", "a", "b"], cwd=base, home=home)
    finally:
        (base / "a" / "locked").chmod(0o700)
    assert completed.returncode == EXIT_PARTIAL, completed.stderr
    assert b"?  locked (in A: " in completed.stdout
    assert b"incomplete: only its known part is compared" in completed.stdout


def test_forget(tree: TreeBuilder, home: Path) -> None:
    base = tree({"A": {"P1": COMMON}, "B": {"P2": COMMON}})
    run_cli(["scan", "A", "B"], cwd=base, home=home)
    inside = run_cli(["forget", "A/P1"], cwd=base, home=home)
    assert inside.returncode == EXIT_ERROR
    assert b"only whole roots can be forgotten" in inside.stderr
    completed = run_cli(["forget", "B"], cwd=base, home=home)
    assert completed.returncode == EXIT_NOTHING, completed.stderr
    assert completed.stdout == f"Forgotten: {base}/B\n".encode()
    report = run_cli(["report"], cwd=base, home=home)
    assert report.returncode == EXIT_NOTHING
    assert f"{base}/B" not in report.stdout.decode()


def test_main_returns_the_exit_status(
    tree: TreeBuilder, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The console entry point (pydfm.cli:main) returns the status instead of exiting."""
    base = tree({"P1": COMMON, "P2": COMMON})
    monkeypatch.setenv("XDG_DATA_HOME", str(base.parent / f"{base.name}-data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(base.parent / f"{base.name}-config"))
    assert main(["scan", str(base)]) == EXIT_NOTHING
    assert main(["report", str(base)]) == EXIT_DUPLICATES
    assert "DUPLICATED DIRECTORIES" in capsys.readouterr().out


def test_internal_error(
    tree: TreeBuilder, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash never reads as "duplicates found" (PLAN.md I9)."""
    base = tree({"P1": COMMON})
    monkeypatch.setenv("XDG_DATA_HOME", str(base.parent / f"{base.name}-data"))

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("pydfm.catalog.Catalog.scan", crash)
    assert main(["scan", str(base)]) == EXIT_ERROR
    assert "pydfm: internal error" in capsys.readouterr().err


def test_interrupted_scan(
    tree: TreeBuilder, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tree({"P1": COMMON})
    monkeypatch.setenv("XDG_DATA_HOME", str(base.parent / f"{base.name}-data"))

    def interrupt(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("pydfm.catalog.read_contents", interrupt)
    assert main(["scan", str(base)]) == EXIT_INTERRUPTED
    assert "run the same command again to resume" in capsys.readouterr().err


def test_preview_then_analysis(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON, "P2": COMMON, "P3": {"x.txt": "x\n"}})
    scanned = run_cli(["scan", "--mode", "preview", "."], cwd=base, home=home)
    assert scanned.returncode == EXIT_NOTHING, scanned.stderr
    assert b"(preview: contents not read)" in scanned.stdout
    assert b"Not read, preview: 5 files (60 B).\n" in scanned.stdout
    report = run_cli(["report", "."], cwd=base, home=home)
    assert report.returncode == EXIT_PARTIAL, "candidates only"
    assert b"*** 1 GROUP OF CANDIDATES, NOT VERIFIED" in report.stdout
    assert b"*** NO DUPLICATED DIRECTORIES ***" in report.stdout
    assert b"not-hashed: " in report.stdout
    as_json = json.loads(run_cli(["report", "--json", "."], cwd=base, home=home).stdout)
    assert [group["verified"] for group in as_json["groups"]] == [False]
    assert as_json["stats"]["unverified_files"] == 4
    where = run_cli(["where", "P1"], cwd=base, home=home)
    assert where.returncode == EXIT_PARTIAL
    assert b"only candidates with the same sizes and names" in where.stdout
    scanned = run_cli(["scan", "--readers", "2", "--device-type", "ssd", "."], cwd=base, home=home)
    assert b"Read and hashed with SHA-256: 4 files (58 B)" in scanned.stdout
    report = run_cli(["report", "."], cwd=base, home=home)
    assert report.returncode == EXIT_DUPLICATES
    assert b"*** 1 GROUP OF DUPLICATED DIRECTORIES" in report.stdout
