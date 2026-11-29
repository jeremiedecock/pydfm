# Agent Instructions for the PyDFM Project

## General Guidelines

- **Language:** All code, comments, identifiers and documentation must be written in English.
  The conversation with the developer is in French.
- **Scope:** Only make changes that are explicitly requested. Do not introduce unsolicited
  modifications.
- **Data safety first.** pydfm is meant to run on the developer's real data (terabytes of
  photos, music and documents). Never run it, nor any experiment, on real user data: build test
  trees in a scratch directory (`mktemp -d`). The analysis only reads the analyzed trees (files
  and directories opened with `O_NOATIME` when allowed) and writes nothing anywhere, and its
  duplicate claims are exact as of the scan; still, a report is never a proof that something
  can be deleted (the trees may change afterwards: `PLAN.md`, I8).
- **Roadmap:** `PLAN.md` holds the verified defects and the evolution plan discussed with the
  developer. Its section 4 records the developer's decisions (contents-only duplicates,
  user-approved or reversible actions, central catalog in `~` remembering unplugged disks,
  three analysis levels, an independent core library with CLI/JSON first, a single `pydfm`
  command, **native Debian 13: Python 3.13 and Debian packages only, no PyPI**). New code must
  therefore run with `/usr/bin/python3` (3.13) and the `python3-*` packages of Debian 13. Read
  it before any change and keep it up to date (mark items done, add findings).
- **Git:** never commit, push, stage or stash: the developer commits. Read-only commands
  (`status`, `diff`, `log`, `show`) are fine. `/git-commit-message` proposes a message.

## Project Overview

PyDuplicateFileManager (**pydfm**) finds duplicated files, duplicated directory **subtrees**
(directories whose recursive content is identical) and pairs of similar directories in one or
several directory trees. Its distinctive feature, compared with usual duplicate-file finders, is
reporting the top-most duplicated subtrees instead of thousands of individual files.

- Author: Jérémie Decock. Started in December 2010 as `clonefinder`, renamed `pydfm` in 2015,
  dormant from 2017 (version `3.0.dev3`) to 2026, now being revived as version `4.0`
  (`4.0.dev0`; phases 0 and 1 of `PLAN.md` done: safety net and modernization, then a correct
  read-only analyzer). Published on PyPI as `pydfm`, source on GitHub
  (`jeremiedecock/pydfm`, branch `master`). MIT license.
- Pure Python ≥ 3.13, standard library only at runtime.
- Target platform: Linux (Debian 13); Windows/macOS are explicitly out of scope and must not
  drive technical choices.

## Project Structure

| Path | Role |
|---|---|
| `src/pydfm/scan.py` | The facts: `scan()` walks the trees into a `Tree` (parallel arrays, one entry per path in preorder), `read_contents()` hashes the files (I5 protocol, `read_digest()`); roots, aliases, mount points (`/proc/self/mountinfo`), statuses and `Issue`s. |
| `src/pydfm/core.py` | The analysis: `analyze()` (the library API: scan, read, `analyze_tree()`) returns an `Analysis` (plain data): exact classes, groups at their distinct positions, hard links, empty items, statistics. |
| `src/pydfm/report.py` | `format_text()` (paths escaped by `quote()`) and `to_json()` of an `Analysis`. |
| `src/pydfm/cli.py` | The `pydfm` command (argparse, `main(argv) -> int`, console entry point, exit statuses, progress on stderr). `python3 -m pydfm` runs it too (`__main__.py`). |
| `src/pydfm/__init__.py` | `__version__`, the single source of the version (read by `pyproject.toml` and `docs/conf.py`). |
| `tests/` | The test suite (see below); `tests/data/` holds the hand-made trees `test1` … `test6` and the files of the hash tests. |
| `pyproject.toml` | Packaging (setuptools, `src/` layout, `pydfm` entry point) and the configuration of pytest, coverage, black, isort, mypy (strict) and pylint. |
| `justfile` | Development recipes (`just` lists them). |
| `debian/` | Debian packaging (dh-python + pybuild-plugin-pyproject, native format `4.0~dev0`); the tests run during the build, scale tests excluded. |
| `.devcontainer/` | The development container: `debian:trixie`, Debian packages only, plus the reference duplicate finders and benchmark tools. |
| `.github/workflows/ci.yml` | CI: lint, mypy, tests and `.deb` build in `debian:trixie` (and `debian:testing`, non-blocking). |
| `docs/` | Sphinx skeleton (introduction from the README, developer notes); not built anywhere yet. |
| `man/pydfm.1` | The man page, installed by the `.deb`. |

## How It Works

`analyze(roots, cross_mounts=False, hooks=Hooks())` in `core.py` (details in `PLAN.md`, 2.1,
2.3 and the status of phase 1 in 2.10):

1. `scan()` (`scan.py`): each root is resolved with `os.path.realpath`; a root equal to or
   inside another one (by path) is not scanned again, nor a root that is the same directory
   (`(st_dev, st_ino)`) as one already scanned (bind mount). Each directory is opened with
   `O_DIRECTORY | O_NOFOLLOW | O_NOATIME`, checked against its `lstat`, listed with
   `os.scandir(fd)` and one `lstat` per entry (`fstatat`), its entries sorted by name, then
   re-`lstat`'ed once its subtree is done ("changed" if its times moved). Symbolic links are
   recorded with their target, never followed; special files with their type, never opened.
   Mount points below a root (from `/proc/self/mountinfo`) are not entered unless
   `cross_mounts`; a directory met twice is an `alias`; network or FUSE mounts with related
   sources get a `possible-alias` issue. The result is a `Tree`: entries in preorder (the
   subtree of `i` is `i` to `end[i]`), with kind, status, identity, size, times.
2. `read_contents()`: every non-empty regular file, once per inode (hard links share the first
   entry), is hashed with SHA-256 by `read_digest()`: `open(O_NOFOLLOW | O_NONBLOCK |
   O_NOATIME)`, `fstat` equal to the `lstat` (inode, size, `mtime_ns`, `ctime_ns`), 1 MiB reads,
   `fstat` again and a byte count. Failures set the status of all the links (`unreadable`,
   `vanished`, `changed`); nothing is fatal. Empty files are never read.
3. `analyze_tree()`: one bottom-up pass gives every entry three exact classes (AHU naming,
   interned tuples, no hash at the directory level): *content* (relation C: names ignored),
   *layout* (relation N: names included, for the `names_differ` label) and *physical* (inodes of
   the non-empty files: hard-linked copies are the same data). Any entry whose status is not OK
   gets a class of its own, and so does every directory holding one (incomplete: never a
   duplicate). Members of a content class are one entry per physical class (the others are
   `same_data`); a class is reported when its members have two distinct *positions* or more
   (2.3.4: a root is a position of its own; otherwise one per parent class, with the children
   of one parent of that class standing for all of them), showing one member per position and
   counting the others as `implied_copies`. Empty items (only empty files and directories) are
   never groups, only counted; symbolic links and special files only count within their
   directories.

`format_text()` prints the roots and counts, the duplicated directories, the duplicated files,
the duplicates inside duplicated directories, each by decreasing recoverable bytes (`size ×
(members − 1)`), then the hard links, the empty items, the errors (partial analysis) and the
mount points not entered. Every path is escaped by `quote()` (backslashes, control and
invisible characters, undecodable bytes as `\xNN`). The order is deterministic.
`to_json()` gives the same data (format 1; paths as decoded by `os.fsdecode`, ASCII output).

**CLI.** `pydfm [--json] [--cross-mounts] [--version] DIRECTORY...`. Exit status: 0 nothing
found, 1 duplicates found, 2 usage or internal error (a top-level handler prints the
traceback), 3 partial analysis (some issue other than a mount point not entered), 130 on
Ctrl-C. Live progress on stderr only when it is a terminal. Nothing is written anywhere.

## Running and Testing

- Everything runs with Debian's `/usr/bin/python3` (3.13) and Debian packages. Never
  `pip install` anything (no `--user`, no `-e`): the home directory is shared with other
  devcontainers, and decision 8 excludes PyPI.
- Run from the source tree: `just run <dir>` (i.e. `PYTHONPATH=src python3 -m pydfm`). There
  is no cache any more (removed in phase 1; the catalog of phase 2, in `$XDG_DATA_HOME/pydfm/`,
  will need a scratch `HOME` or an explicit path in experiments).
- Checks (the CI runs `just lint`, `just mypy`, `just test` and `just deb`):
  - `just test` (pytest, about 20 s), `just test-quick` (without the scale tests),
    `just coverage`;
  - `just lint` (isort and black checks, pylint), `just format` (isort and black), `just mypy`
    (strict, on `src` and `tests`);
  - `just deb` builds the `.deb` in a temporary copy of the tree (output in `dist/`).
- Experiments: build trees in a scratch directory. Permission cases (`chmod 000`) work because
  the agent is not root; bind mounts can be tested in a user namespace
  (`unshare -Urm sh -c 'mount --bind A B && ...'`); a non-UTF-8 name can be created with
  `open(b'caf\xe9.txt', 'wb')`.

## Tests (`tests/`)

| File | Content |
|---|---|
| `support.py` | Tree builder (`make_tree`: files, dirs, `Symlink`, `HardLink`, `Fifo`, `Socket`, `Unreadable`), `run_analysis()` returning a `Result` (claimed groups as relative paths, errors, labels, sizes...), injection points (`before_stat`, `before_read`, `record_content_reads`: they set the `Hooks` of the analysis), `run_cli()` (always with a scratch `HOME`). |
| `test_regressions.py` | One test per verified defect of `PLAN.md` (A1 … F7), asserting the *correct* behavior; the defects not fixed yet are marked `xfail(strict=True)` with the defect id (only D1/E9, phase 2). |
| `oracle.py`, `test_oracle.py` | A brute-force oracle (content classes, collapsed positions of 2.3.4, containment of 2.3.5) and Hypothesis properties against it (all hold but containment, phase 4: `xfail` with an explicit `@example`). |
| `test_golden.py`, `golden/` | Golden text reports of `tests/data/test1` … `test6` (paths relative to `tests/data`). |
| `test_scale.py` | Synthetic scale tests under time limits (marker `scale`). |
| `test_scan.py`, `test_analysis.py`, `test_cli.py` | The scan and the reads (I5, mounts, roots), the analysis and its reports, the command line. |

- **Fixing a defect:** its regression test then passes and, being strict, fails the run
  (XPASS): remove its `xfail` marker in the same change, and update `PLAN.md`.
- **Expectations go through `support.Result`**, never through the report text, so that they
  survive the rewrite of the analysis: when the API changes (phase 1), adapt
  `run_analysis()` and the injection points, not the tests.
- **Golden reports** change only with a deliberate change of the analysis or of the report:
  regenerate them with `PYDFM_UPDATE_GOLDEN=1 just test tests/test_golden.py` and review the
  diff.
- Hypothesis profiles: `dev` (default) and `ci` (derandomized, used by the CI and the `.deb`
  build), selected by `HYPOTHESIS_PROFILE`.

## Known Limitations (summary)

Details in `PLAN.md` (the defects left, and the residual limits in the status of phase 1).

- **Nothing is incremental**: every run rescans and rehashes everything (the catalog, phase 2),
  and every non-empty file is read in full, by one thread (the funnel and device-aware
  concurrency, phase 3); about 1.1 KB of RAM per entry.
- **Changes within a clock tick are invisible**: Linux 6.12 timestamps are coarse (a few ms),
  so that a file rewritten with the same size right after its `lstat` keeps its times; the
  claims are exact as of the scan, and must be re-verified before any action (phase 6).
- **Order of the roots with bind mounts**: a directory that is the same as a root scanned
  earlier is an alias, which makes its parents incomplete: give the outer root first.
- **Recoverable bytes** ignore hard links leaving a group (exact per-inode accounting is the
  planner's, phase 6).
- **No similar directories nor containment** yet (phase 4), no subcommands nor options beyond
  `--json` and `--cross-mounts` (phase 2), no actions (phase 6).
