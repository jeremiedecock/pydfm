"""Regression tests: one test per verified defect of PLAN.md (section 1 and appendix).

Each test asserts the *correct* behavior and is marked ``xfail`` (strict, see pyproject.toml)
while the defect exists: when a fix lands, the test passes, the run fails on the unexpected
pass, and the marker must be removed. The reason of each marker names the defect.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from conftest import TreeBuilder
from support import (
    MD5_COLLISION,
    MD5_EMPTY,
    TESTS_DIR,
    Entry,
    Fifo,
    HardLink,
    Socket,
    Symlink,
    Unreadable,
    before_read,
    before_stat,
    child_env,
    record_content_reads,
    run_analysis,
    run_cli,
    skip_if_root,
)


def xfail(defect: str) -> pytest.MarkDecorator:
    """Mark a test as failing because of ``defect`` (an item of PLAN.md)."""
    return pytest.mark.xfail(reason=f"{defect} (PLAN.md)", strict=True)


def assert_completed(completed: subprocess.CompletedProcess[bytes]) -> None:
    """Assert that a command line run completed (0 or 1, PLAN.md I9) without crashing."""
    assert b"Traceback" not in completed.stderr, completed.stderr.decode(errors="replace")
    assert completed.returncode in (0, 1)


COMMON: dict[str, Entry] = {"common.txt": "common content\n", "other.txt": "other content\n"}


# A. FALSE DUPLICATES ##########################################################


@xfail("A1: aliases reported as duplicates")
def test_symlinked_root_is_not_a_duplicate(tree: TreeBuilder) -> None:
    base = tree({"data": {**COMMON, "sub": {"g.txt": "g\n"}}, "data_link": Symlink("data")})
    result = run_analysis(base, ["data", "data_link"])
    assert not result.claimed("data", "data_link")


def _bind_mounts_available() -> bool:
    """Whether an unprivileged user namespace can bind-mount a directory."""
    if shutil.which("unshare") is None:
        return False
    with tempfile.TemporaryDirectory() as tmp:
        command = ["unshare", "-Urm", "mount", "--bind", tmp, tmp]
        return subprocess.run(command, capture_output=True, check=False).returncode == 0


@pytest.mark.skipif(not _bind_mounts_available(), reason="no bind mount in a user namespace")
@xfail("A1: aliases reported as duplicates")
def test_bind_mounted_root_is_not_a_duplicate(tree: TreeBuilder) -> None:
    base = tree({"data": {**COMMON, "sub": {"g.txt": "g\n"}}, "data_bind": {}})
    script = 'mount --bind data data_bind && exec "$@"'
    command = ["unshare", "-Urm", "sh", "-c", script, "sh"]
    command += [sys.executable, str(TESTS_DIR / "support.py"), str(base), "data", "data_bind"]
    completed = subprocess.run(command, cwd=base, env=child_env(), capture_output=True, check=True)
    groups = [set(group) for group in json.loads(completed.stdout)["groups"]]
    assert {"data", "data_bind"} not in groups


@xfail("A1: a root spelled through link/.. names files that were never read")
def test_root_through_symlink_and_dotdot(tree: TreeBuilder) -> None:
    # The kernel resolves "link/.." from the link's target (real/), abspath lexically (base).
    base = tree({"real": {"sub": COMMON, "copy": COMMON}, "link": Symlink("real/sub")})
    result = run_analysis(base, ["link/.."])
    assert result.claimed_paths()
    assert all((base / path).exists() for path in result.claimed_paths())


@xfail("A1: overlapping roots are walked and hashed twice")
def test_overlapping_roots_are_read_once(
    tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tree({"data": {"album": COMMON, "x.txt": "x\n"}})
    reads = record_content_reads(monkeypatch)
    run_analysis(base, ["data", "data/album"])
    assert sorted(reads) == sorted(set(reads))


@skip_if_root
@xfail("A2: an unreadable subdirectory vanishes from its parent's hash")
def test_unreadable_subdirectory(tree: TreeBuilder) -> None:
    base = tree({"P1": {**COMMON, "secret": Unreadable({"unique.txt": "u\n"})}, "P2": COMMON})
    result = run_analysis(base, ["."])
    assert not result.claimed("P1", "P2")


@skip_if_root
@xfail("A2, B2: an unreadable root is skipped silently")
def test_unreadable_root(tree: TreeBuilder, home: Path) -> None:
    base = tree({"u1": COMMON, "u2": COMMON, "ur": Unreadable({"unique.txt": "u\n"})})
    result = run_analysis(base, ["u1", "u2", "ur"])
    assert any("ur" in error for error in result.errors)
    completed = run_cli(["--nodb", "u1", "u2", "ur"], cwd=base, home=home)
    assert completed.returncode not in (0, 1)


@xfail("A3: symlinks are ignored in directory hashes")
def test_symlink_is_part_of_its_directory(tree: TreeBuilder) -> None:
    base = tree({"P1": {**COMMON, "link": Symlink("common.txt")}, "P2": COMMON})
    result = run_analysis(base, ["."])
    assert not result.claimed("P1", "P2")


@xfail("A4: special files are hashed as empty files")
def test_special_files_are_not_empty_files(tree: TreeBuilder) -> None:
    base = tree({"P1": {"fifo": Fifo(), "socket": Socket()}, "P2": {"e1": b"", "e2": b""}})
    result = run_analysis(base, ["."])
    assert not result.claimed("P1", "P2")


@xfail("A5: an empty directory and an empty file have the same hash")
def test_empty_directory_is_not_an_empty_file(tree: TreeBuilder) -> None:
    base = tree({"P1": {**COMMON, "x": {}}, "P2": {**COMMON, "x": b""}})
    result = run_analysis(base, ["."])
    assert not result.claimed("P1", "P2")


@pytest.mark.parametrize(
    "subdir, digest",
    [({"empty": b""}, MD5_EMPTY), ({"g": b"hello"}, "5d41402abc4b2a76b9719d911017c592")],
    ids=["empty-file", "hello"],
)
@xfail("A6: no domain separation between file and directory digests")
def test_file_holding_a_digest_is_not_a_directory(
    tree: TreeBuilder, subdir: dict[str, bytes], digest: str
) -> None:
    base = tree({"P1": {"S": subdir}, "P2": {"F": digest}})
    result = run_analysis(base, ["."])
    assert not result.claimed("P1", "P2")


@xfail("A7: MD5 collisions are accepted without verification")
def test_md5_collision_is_not_a_duplicate(tree: TreeBuilder) -> None:
    base = tree({"A": {"data.bin": MD5_COLLISION[0]}, "B": {"data.bin": MD5_COLLISION[1]}})
    result = run_analysis(base, ["."])
    assert not result.claimed("A", "B")
    assert not result.claimed("A/data.bin", "B/data.bin")


@xfail("A10: duplicated directories ignore names without saying so")
def test_names_that_differ_are_reported(tree: TreeBuilder) -> None:
    base = tree(
        {
            "P1": {"IMG_0001.jpg": b"picture 1", "IMG_0002.jpg": b"picture 2"},
            "P2": {"birthday.jpg": b"picture 1", "holidays.jpg": b"picture 2"},
            "P3": {"IMG_0001.jpg": b"picture 1", "IMG_0002.jpg": b"picture 2"},
        }
    )
    result = run_analysis(base, ["."])
    group = next(group for group in result.dir_groups if {"P1", "P2", "P3"} <= group)
    assert "names-differ" in result.labels.get(group, frozenset())


@xfail("A11: hard links are reported as duplicates")
def test_hard_links_are_not_duplicates(tree: TreeBuilder) -> None:
    base = tree({"a": {"song.mp3": b"music", "x": b"x"}, "b": {"song.mp3": HardLink("a/song.mp3")}})
    result = run_analysis(base, ["."])
    assert not result.claimed("a/song.mp3", "b/song.mp3")


@xfail("A11: a hard-linked copy of a tree is reported as a duplicated directory")
def test_hard_linked_tree_is_not_a_duplicate(tree: TreeBuilder) -> None:
    base = tree({"snap": {"x": b"x", "y": b"y", "sub": {"z": b"z"}}})
    tree(
        {
            "snap_copy": {
                "x": HardLink("snap/x"),
                "y": HardLink("snap/y"),
                "sub": {"z": HardLink("snap/sub/z")},
            }
        }
    )
    result = run_analysis(base, ["."])
    assert not result.claimed("snap", "snap_copy")


# B. HIDDEN OR MISSING INFORMATION #############################################


@xfail("B1: copies inside duplicated parents are hidden")
def test_internal_duplicates_are_reported(tree: TreeBuilder) -> None:
    project: dict[str, Entry] = {
        "f.txt": "f\n",
        "g.txt": "f\n",
        "sub1": {"h": "h\n"},
        "sub2": {"h": "h\n"},
    }
    base = tree({"P": project, "Q": project})
    result = run_analysis(base, ["."])
    assert result.claimed("P", "Q")
    assert result.claimed("P/f.txt", "P/g.txt") or result.claimed("Q/f.txt", "Q/g.txt")
    assert result.claimed("P/sub1", "P/sub2") or result.claimed("Q/sub1", "Q/sub2")


@xfail("B1: a member that is a root hides its group")
def test_root_member_is_reported(tree: TreeBuilder) -> None:
    sub = {"s1.txt": "s1\n", "s2.txt": "s2\n"}
    base = tree({"R1": {"sub": sub, "r.txt": "r\n"}, "R2": {"sub": sub, "r.txt": "r\n"}, "R3": sub})
    result = run_analysis(base, ["R1", "R2", "R3"])
    assert result.claimed("R1", "R2")
    assert result.claimed("R1/sub", "R3") or result.claimed("R2/sub", "R3")


@skip_if_root
@xfail("B2: the report never says what was not analyzed")
def test_partial_analysis_is_reported(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": {**COMMON, "secret": Unreadable({"unique.txt": "u\n"})}, "P2": COMMON})
    result = run_analysis(base, ["."])
    assert any("secret" in error for error in result.errors)
    completed = run_cli(["--nodb", "."], cwd=base, home=home)
    assert completed.returncode not in (0, 1)


@xfail("B3: groups are not collapsed (EXAMPLE2 of remove_redundant_entries)")
def test_example2_groups_are_collapsed(tree: TreeBuilder) -> None:
    d_dir = {"1": "one\n", "2": "two\n"}
    e_dir = {"1": "one\n", "2": "two\n", "3": "three\n"}
    base = tree({"A": {"D": d_dir}, "B": {"E": e_dir}, "C": {"E": e_dir}, "H": {"D": d_dir}})
    result = run_analysis(base, ["A", "B", "C", "H"])
    assert result.claimed("A", "H")  # Hence A/D == H/D (implied).
    assert result.claimed("B", "C")
    assert result.claimed("A/D/1", "B/E/1") or result.claimed("H/D/1", "C/E/1")
    # Members inside distinct copies of a claimed directory are implied by it: at most one.
    for group in result.groups:
        for dir_group in result.dir_groups:
            holders = {d for d in dir_group for member in group if member.startswith(d + "/")}
            assert len(holders) <= 1, f"{sorted(group)} not collapsed under {sorted(dir_group)}"


# C. ROBUSTNESS ##############################################################


@skip_if_root
@xfail("C1: any unreadable file aborts the run")
def test_unreadable_file(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON, "P2": {**COMMON, "locked.txt": "locked\n"}})
    (base / "P2" / "locked.txt").chmod(0)
    result = run_analysis(base, ["."])
    assert any("locked.txt" in error for error in result.errors)
    completed = run_cli(["--nodb", "."], cwd=base, home=home)
    assert b"Traceback" not in completed.stderr


@xfail("C2: a file moved during the scan aborts the run")
def test_file_moved_before_stat(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tree({"P1": COMMON, "P2": {**COMMON, "moving.txt": "moving\n"}})
    moving = base / "P2" / "moving.txt"

    def move(path: str) -> None:
        if path == str(moving) and moving.exists():
            moving.rename(base / "moved.txt")

    before_stat(monkeypatch, move)
    result = run_analysis(base, ["P1", "P2"])
    assert any("moving.txt" in error for error in result.errors)


@xfail("C2, A8: a file vanishing between stat and read is hashed as an empty file")
def test_file_moved_before_read(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tree({"P1": {"empty": b""}, "P2": {"moving.txt": "moving\n"}})
    moving = base / "P2" / "moving.txt"

    def move(path: str) -> None:
        if path == str(moving) and moving.exists():
            moving.rename(base / "moved.txt")

    before_read(monkeypatch, move)
    result = run_analysis(base, ["P1", "P2"])
    assert not result.claimed("P1", "P2")
    assert not result.claimed("P1/empty", "P2/moving.txt")
    assert any("moving.txt" in error for error in result.errors)


@xfail("C3: a symlink in a directory holding a duplicated file crashes the likeness phase")
def test_symlink_next_to_a_duplicate(tree: TreeBuilder) -> None:
    base = tree(
        {
            "P1": {"own1": "own1\n", "shared": "shared\n", "link_to_own1": Symlink("own1")},
            "P2": {"own2": "own2\n", "shared": "shared\n"},
        }
    )
    result = run_analysis(base, ["."])
    assert result.claimed("P1/shared", "P2/shared")


@skip_if_root
@xfail("C4: an unreadable subdirectory next to a duplicate crashes the likeness phase")
def test_unreadable_subdirectory_next_to_a_duplicate(tree: TreeBuilder) -> None:
    base = tree(
        {
            "P1": {"own1": "own1\n", "shared": "shared\n", "secret": Unreadable({"s": "s\n"})},
            "P2": {"own2": "own2\n", "shared": "shared\n"},
        }
    )
    result = run_analysis(base, ["."])
    assert result.claimed("P1/shared", "P2/shared")


NON_UTF8_NAME = os.fsdecode(b"caf\xe9.txt")


def _make_non_utf8_tree(base: Path) -> None:
    """Create a/caf\xe9.txt and b/caf\xe9.txt (same content) in different directories."""
    for directory in ("a", "b"):
        (base / directory).mkdir()
        (base / directory / NON_UTF8_NAME).write_bytes(b"same content")
        (base / directory / "other.txt").write_text(directory)


@xfail("C5: non-UTF-8 file names crash the cache")
def test_non_utf8_name_with_cache(tmp_path: Path) -> None:
    _make_non_utf8_tree(tmp_path)
    (tmp_path / "db").touch()
    result = run_analysis(tmp_path, ["a", "b"], db_path=tmp_path / "db")
    assert result.claimed(f"a/{NON_UTF8_NAME}", f"b/{NON_UTF8_NAME}")


@xfail("C5: non-UTF-8 file names crash the report when stdout is strict")
def test_non_utf8_name_with_strict_stdout(tmp_path: Path, home: Path) -> None:
    _make_non_utf8_tree(tmp_path)
    completed = run_cli(
        ["--nodb", "a", "b"], cwd=tmp_path, home=home, env={"PYTHONIOENCODING": "utf-8:strict"}
    )
    assert_completed(completed)


def test_non_utf8_name_with_surrogateescape_stdout(tmp_path: Path, home: Path) -> None:
    """Characterization: the report works when stdout escapes the undecodable bytes."""
    _make_non_utf8_tree(tmp_path)
    completed = run_cli(["--nodb", "a", "b"], cwd=tmp_path, home=home)
    assert completed.returncode == 0, completed.stderr
    assert b"caf\xe9.txt" in completed.stdout


# D. HASH CACHE ##############################################################


@xfail("D1: the cache never hits")
def test_cache_hits_on_second_run(tree: TreeBuilder, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tree({"P1": COMMON, "P2": {"x.txt": "x\n"}})
    db_path = base.parent / "db"
    run_analysis(base, ["."], db_path=db_path)
    reads = record_content_reads(monkeypatch)
    run_analysis(base, ["."], db_path=db_path)
    assert not reads


@xfail("D3: --db PATH requires PATH to exist")
def test_db_option_creates_the_database(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON, "P2": COMMON})
    completed = run_cli(["--db", base.parent / "new-db", "."], cwd=base, home=home)
    assert_completed(completed)


@xfail("D4: the cache is created by default in ~/.pydfm*")
def test_default_cache_is_not_in_home(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON, "P2": COMMON})
    run_cli(["."], cwd=base, home=home)
    run_cli(["--printdb"], cwd=base, home=home)
    assert not list(home.glob(".pydfm*"))


@xfail("D7: --printdb prints raw bytes reprs")
def test_printdb_prints_plain_values(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON})
    db_path = base.parent / "db"
    db_path.touch()  # D3
    run_cli(["--db", db_path, "."], cwd=base, home=home)
    completed = run_cli(["--db", db_path, "--printdb"], cwd=base, home=home)
    assert b"common.txt" in completed.stdout
    assert b"b'" not in completed.stdout


# E. PERFORMANCE (see also test_scale.py) ##########################################


def _atime_is_updated_by_reads(directory: Path) -> bool:
    probe = directory / "atime-probe"
    probe.write_bytes(b"probe")
    old = time.time_ns() - 3 * 24 * 3600 * 10**9
    os.utime(probe, ns=(old, old))
    probe.read_bytes()
    return probe.stat().st_atime_ns != old


@xfail("E10: the scan updates the atime of the analyzed files")
def test_scan_keeps_atime(tree: TreeBuilder) -> None:
    base = tree({"P1": COMMON, "P2": COMMON})
    if not _atime_is_updated_by_reads(base.parent):
        pytest.skip("this file system does not update atimes on read (noatime?)")
    old = time.time_ns() - 3 * 24 * 3600 * 10**9
    for path in base.rglob("*.txt"):
        os.utime(path, ns=(old, path.stat().st_mtime_ns))
    run_analysis(base, ["."])
    assert all(path.stat().st_atime_ns == old for path in base.rglob("*.txt"))


# F. REPORT AND USABILITY ####################################################


@xfail("F1: no sizes, no order")
def test_groups_have_sizes_and_are_ordered_by_size(tree: TreeBuilder) -> None:
    base = tree(
        {
            "a": {"small": b"s", "big": b"b" * 100_000},
            "b": {"small": b"s", "big": b"b" * 100_000, "x": b"x"},
        }
    )
    result = run_analysis(base, ["."])
    assert set(result.sizes) == set(result.groups)
    sizes = [result.sizes[group] * (len(group) - 1) for group in result.file_groups]
    assert sizes == sorted(sizes, reverse=True)


@xfail("F2: noise from empty files and directories")
def test_empty_items_are_not_duplicates(tree: TreeBuilder) -> None:
    project: dict[str, Entry] = {".keep": b"", "build": {"cache": {}}}
    base = tree({f"project{i}": {**project, "main.c": f"main {i}\n"} for i in range(4)})
    result = run_analysis(base, ["."])
    assert not result.claimed("project0/build", "project1/build")
    assert not result.claimed("project0/.keep", "project1/.keep")
    assert frozenset({"project0", "project1"}) not in result.likeness


@xfail("F3: the likeness list is unbounded and noisy")
def test_likeness_is_bounded(home: Path) -> None:
    data = TESTS_DIR / "data"
    result = run_analysis(data, ["test1"])
    assert frozenset({"test1/a", "test1/a/e"}) not in result.likeness
    completed = run_cli(["--nodb", "test1"], cwd=data, home=home)
    assert b"33.333333333333336%" not in completed.stdout


@xfail("F4: a name containing a newline reads as two paths")
def test_newline_in_name_is_unambiguous(tree: TreeBuilder) -> None:
    base = tree(
        {"a": {"report.txt": "report\n", "a.txt": "a\n"}, "b": {"x\nc": {"report.txt": "report\n"}}}
    )
    result = run_analysis(base, ["."])
    assert result.claimed("a/report.txt", "b/x\nc/report.txt")
    assert f"{base}/b/x" not in result.report.splitlines()


@xfail("F6: the exit status is 0 whatever was found")
def test_exit_status_tells_whether_duplicates_were_found(tree: TreeBuilder, home: Path) -> None:
    base = tree({"dups": {"P1": COMMON, "P2": COMMON}, "unique": {"x": "x\n", "y": "y\n"}})
    with_duplicates = run_cli(["--nodb", "dups"], cwd=base, home=home)
    without_duplicates = run_cli(["--nodb", "unique"], cwd=base, home=home)
    assert with_duplicates.returncode != without_duplicates.returncode


@xfail("F7: misleading or noisy messages")
def test_no_misleading_messages(tree: TreeBuilder, home: Path) -> None:
    base = tree({"P1": COMMON, "P2": COMMON})
    completed = run_cli(["--nodb", "P1", "P2"], cwd=base, home=home)
    assert b"Using None database" not in completed.stdout
    assert b"root directory ?" not in completed.stderr
