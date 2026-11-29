# Agent Instructions for the PyDFM Project

## General Guidelines

- **Language:** All code, comments, identifiers and documentation must be written in English.
  Some legacy docstrings and comments of `src/pydfm/core.py` are in French: translate them when
  you rewrite that code. The conversation with the developer is in French.
- **Scope:** Only make changes that are explicitly requested. Do not introduce unsolicited
  modifications.
- **Data safety first.** pydfm is meant to run on the developer's real data (terabytes of
  photos, music and documents). Never run it, nor any experiment, on real user data: build test
  trees in a scratch directory (`mktemp -d`). The current code never modifies the analyzed files
  (it still updates their atime, and its default cache `~/.pydfm*` lands inside the scanned
  tree when `~` is analyzed), but its reports contain verified false positives (see
  `PLAN.md`): never treat its output as proof that something can be deleted.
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
  (`4.0.dev0`, phase 0 of `PLAN.md` done: safety net and modernization; the analysis itself
  is still the 3.0 one). Published on PyPI as `pydfm`, source on GitHub
  (`jeremiedecock/pydfm`, branch `master`). MIT license.
- Pure Python ≥ 3.13, standard library only at runtime.
- Target platform: Linux (Debian 13); Windows/macOS are explicitly out of scope and must not
  drive technical choices.

## Project Structure

| Path | Role |
|---|---|
| `src/pydfm/core.py` | The whole algorithm: tree walk and hashing, grouping, redundancy filter, directory likeness, text report; `analyze()` (the library API) runs the pipeline and returns an `Analysis`, `report()` formats it. |
| `src/pydfm/cli.py` | The `pydfm` command (argparse, `main(argv) -> int`, console entry point). `python3 -m pydfm` runs it too (`__main__.py`). |
| `src/pydfm/file_hash.py` | `md5sum`, `sha1sum`, `sha256sum`, `sha512sum` of a file (4 KiB reads). |
| `src/pydfm/database.py` | Hash-cache helpers on a `dbm.dumb` database: default path (`~/.pydfm`), print, clear. |
| `src/pydfm/__init__.py` | `__version__`, the single source of the version (read by `pyproject.toml` and `docs/conf.py`). |
| `tests/` | The test suite (see below); `tests/data/` holds the hand-made trees `test1` … `test6` and the files of the hash tests. |
| `pyproject.toml` | Packaging (setuptools, `src/` layout, `pydfm` entry point) and the configuration of pytest, coverage, black, isort, mypy (strict) and pylint. |
| `justfile` | Development recipes (`just` lists them). |
| `debian/` | Debian packaging (dh-python + pybuild-plugin-pyproject, native format `4.0~dev0`); the tests run during the build, scale tests excluded. |
| `.devcontainer/` | The development container: `debian:trixie`, Debian packages only, plus the reference duplicate finders and benchmark tools. |
| `.github/workflows/ci.yml` | CI: lint, mypy, tests and `.deb` build in `debian:trixie` (and `debian:testing`, non-blocking). |
| `docs/` | Sphinx skeleton (introduction from the README, developer notes); not built anywhere yet. |
| `man/pydfm.1` | The man page, installed by the `.deb`. |

## How It Works (current code)

`analyze(root_paths, db_path)` in `core.py`:

1. `build_path_dictionary(root_paths, db_path)` calls `walk(root, db)` for each root:
   - a bottom-up `os.walk(topdown=False, followlinks=False)`; paths are made absolute with
     `os.path.abspath` (symlinks are **not** resolved);
   - each non-symlink entry of `file_names` gets `getmtime`, `getsize` and the MD5 of its whole
     content; non-regular files (FIFOs, sockets, devices) get the MD5 of the empty string;
   - each directory gets `md5(concatenation of the sorted hex digests of its child files and
     child directories)`: content only (no names, no type tag, no metadata). Symlinks are
     ignored, and a child directory that could not be listed is skipped with a warning;
   - result: `file_dict` and `dir_dict` (`{abs_path: md5_hex}`), merged over the roots with
     `dict.update`.
2. `reverse_dictionary` builds `{md5: [paths]}`; `remove_unique_items` keeps the groups of at
   least two paths. Files and directories are grouped separately.
3. `remove_redundant_entries(reversed_dict, dir_dict)` drops a group when all its members'
   parents have the same hash and there are at least two distinct parents (the group is
   "explained" by duplicated parents), so that only the top-most duplicated subtrees are
   reported. Partly explained groups are kept whole (docstring examples EXAMPLE1–3; EXAMPLE2 is
   a TODO). Roots' parents are not in `dir_dict` and trigger a `root directory ?` warning.
4. `compute_directory_likeness(reversed_file_dict, file_dict, dir_dict)`: for every pair
   (`itertools.combinations`, O(k²)) of directories containing a remaining duplicated file, it
   re-lists both directories with `os.listdir` and computes the multiset Jaccard index
   (`collections.Counter`) of the hashes of their immediate children, in percent.

`report(analysis)` returns plain text: the duplicated directory groups, the likeness pairs with
`0 < likeness < 100` (`LIKENESS_THRESHOLD = 0`) sorted by decreasing likeness, then the
duplicated file groups. One absolute path per line, groups separated by a blank line, in
dictionary order (it depends on the directory listing order and, for the likeness pairs of
equal value, on Python's string hash seed); no sizes, no ordering by wasted space.

**Hash cache.** Enabled by default: `~/.pydfm` (`dbm.dumb`, i.e. the files `~/.pydfm.dat`,
`.dir` and `.bak`). Key: absolute path; value: `"<mtime as float> <size> <md5 hex>"`. As written
it **never hits** (`dbm.dumb` returns `bytes`, compared with a float and an int: mypy flags it,
see the `type: ignore` comments), so every run rehashes everything, and it only grows. A naive
fix of the comparison would then feed `bytes` digests to the directory hash and crash.

**CLI.** `pydfm [--db PATH | --nodb] [--printdb] [--cleardb] [--version] DIRECTORY...`.
`--db` requires that `PATH` already exists as a file (dbm.dumb then creates `PATH.dat`, `.dir`
and `.bak` next to it). Exit status: 0 when the analysis completes (whatever it found), 2 on
usage errors; any I/O error (unreadable file, file vanished during the scan, symlink or
unreadable directory where the likeness phase looks) aborts the whole run with a traceback.

## Running and Testing

- Everything runs with Debian's `/usr/bin/python3` (3.13) and Debian packages. Never
  `pip install` anything (no `--user`, no `-e`): the home directory is shared with other
  devcontainers, and decision 8 excludes PyPI.
- Run from the source tree: `just run --nodb <dir>` (i.e. `PYTHONPATH=src python3 -m pydfm`).
  **Always pass `--nodb`**, or `--db` pointing to a pre-created file in a scratch directory, or
  set `HOME` to a scratch directory: otherwise pydfm writes its cache to `~/.pydfm*`.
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
| `support.py` | Tree builder (`make_tree`: files, dirs, `Symlink`, `HardLink`, `Fifo`, `Socket`, `Unreadable`), `run_analysis()` returning a `Result` (claimed groups as relative paths, errors, labels, sizes...), injection points (`before_stat`, `before_read`, `record_content_reads`), `run_cli()` (always with a scratch `HOME`). |
| `test_regressions.py` | One test per verified defect of `PLAN.md` (A1 … F7), asserting the *correct* behavior, marked `xfail(strict=True)` with the defect id. |
| `oracle.py`, `test_oracle.py` | A brute-force oracle (content classes, collapsed positions of 2.3.4, containment of 2.3.5) and Hypothesis properties against it, the failing ones `xfail` with an explicit `@example` of the defect. |
| `test_golden.py`, `golden/` | Golden reports of `tests/data/test1` … `test6` (characterization of the current output, canonical order). |
| `test_scale.py` | Synthetic scale tests under time limits (marker `scale`). |
| `test_cli.py`, `test_file_hash.py` | Command line and hash functions. |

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

Reproduced or measured, unless `PLAN.md` tags them *[code]*; details, reproduction steps and
priorities are there, and each verified one has its `xfail` test.

- **False "duplicated directories"** (risk of deleting the only copy): the same tree reached
  through a symlinked or bind-mounted root, unreadable subdirectories and symlinks left out of
  directory hashes, special files hashed as empty files, empty directory vs empty file,
  file/directory hash confusion, MD5 collisions; unreadable roots are skipped silently, and
  hard-linked copies (`cp -al`) are reported as duplicates although deleting them frees nothing.
- **Crashes with no report**: any unreadable file, a file moved or deleted during the scan, a
  symlink or an unreadable subdirectory in a directory holding duplicates, a non-UTF-8 file name
  (with the cache, or when stdout's encoding is strict).
- **Cache**: never hits; `--db` unusable without pre-creating the file; `clear_db` is
  quadratic (`dbm.dumb` rewrites its index on every deletion).
- **Performance**: quadratic likeness phase, two full tree walks, every file fully hashed
  (even files whose size is unique) with 4 KiB reads, everything held in memory as `str` paths.
- **Hidden duplicates**: the redundancy filter drops real groups (copies inside duplicated
  directories, groups with a member that is a root, cascades of false parent equalities).
- **Report**: no sizes and no ordering, noise from empty files and directories, ambiguous
  output for file names containing newlines.
