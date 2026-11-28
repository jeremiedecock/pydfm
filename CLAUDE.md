# Agent Instructions for the PyDFM Project

## General Guidelines

- **Language:** All code, comments, identifiers and documentation must be written in English.
  Some legacy docstrings and comments of `pydfm/core.py` are in French: translate them when you
  rewrite that code.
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
  user-approved or reversible actions, central catalog in `~` remembering unplugged disks, an
  three analysis levels, an independent core library with CLI/JSON first, a single `pydfm`
  command, **native Debian 13: Python 3.13 and Debian packages only, no PyPI**). New code must
  therefore run with `/usr/bin/python3.13` and the `python3-*` packages of Debian 13. Read it before any change and keep it up to date (mark items done, add findings).

## Project Overview

PyDuplicateFileManager (**pydfm**) finds duplicated files, duplicated directory **subtrees**
(directories whose recursive content is identical) and pairs of similar directories in one or
several directory trees. Its distinctive feature, compared with usual duplicate-file finders, is
reporting the top-most duplicated subtrees instead of thousands of individual files.

- Author: Jérémie Decock. Started in December 2010 as `clonefinder`, renamed `pydfm` in 2015,
  last commit in May 2017, version `3.0.dev3` (beta). Published on PyPI as `pydfm`, source on
  GitHub (`jeremiedecock/pydfm`, branch `master`). MIT license.
- Pure Python 3, standard library only (no third-party dependency).
- Dormant since 2017; the developer wants to revive and upgrade it. Target platform: Linux
  (Debian 13); Windows/macOS are explicitly out of scope and must not drive technical choices.
- Not a pyscaff-generated app: there is no `.pyscaff-conf.toml`, and the meta repository's sync
  skills (`sync-*`, `port-*`) do not apply to it (`just status` and `scripts/pyscaff-drift.sh`
  only print "No .pyscaff-conf.toml" for it).

## Project Structure

| Path | Role |
|---|---|
| `pydfm/core.py` | The whole algorithm: tree walk and hashing, grouping, redundancy filter, directory likeness, text report. |
| `pydfm/file_hash.py` | `md5sum`, `sha1sum`, `sha256sum`, `sha512sum` of a file (`DEFAULT_CHUNK_SIZE` = 4 KiB reads). |
| `pydfm/database.py` | Hash-cache helpers on a `dbm.dumb` database: default path (`~/.pydfm`), print, clear. |
| `pydfm/__init__.py` | `__version__`, the single source of the version (read by `setup.py` and `docs/conf.py`). |
| `scripts/pydfm-nox` | The CLI (argparse): runs the whole pipeline and prints the report. |
| `scripts/pydfm` | Minimal Tkinter GUI: a path entry, "Select" and "Analyze" buttons. The analysis runs in the GUI thread and the report is still printed on stdout. |
| `tests/test_file_hash.py` | The only unit tests: the four hash functions against known digests of `tests/data/test_file.{txt,bin,empty}`. |
| `tests/data/test1` … `test6` | Hand-made trees for manual checks of the directory features (`test6`: non-ASCII UTF-8 names). No automated test uses them. |
| `setup.py`, `MANIFEST.in` | Legacy setuptools packaging (`scripts=`, no entry points, no `pyproject.toml`, classifiers for Python 3.0–3.4). |
| `docs/` | Sphinx skeleton (introduction, developer notes); no API page, no usage example. |
| `man/pydfm.1` | Outdated man page (documents `-h` and `-v` only). |
| `misc/debian/`, `debian8-dist.sh` | Obsolete Debian packaging attempts (debhelper 7, `dh_pysupport`, wrong paths and dependencies). |
| `misc/tools/check` | Shell sanity check meant to compare the total and unique MD5 counts of a tree (its UNIQ count is wrong: it deduplicates `md5sum` lines that include the path). |
| `TODO.md`, `CHANGES.rst` | Legacy TODO list (v3.0/v3.1) and changelog, superseded by `PLAN.md`. |

## How It Works (current code)

The same pipeline is copied in `scripts/pydfm-nox` and `scripts/pydfm` (and in the module
docstring of `core.py`):

1. `number_of_files(root_paths)`: a first, complete `os.walk` only to print a rough count of
   non-directory entries (symlinks and FIFOs included, overlapping roots counted twice).
2. `build_path_dictionary(root_paths, db_path)` calls `walk(root, db)` for each root:
   - a bottom-up `os.walk(topdown=False, followlinks=False)`; paths are made absolute with
     `os.path.abspath` (symlinks are **not** resolved);
   - each non-symlink entry of `file_names` gets `getmtime`, `getsize` and the MD5 of its whole
     content; non-regular files (FIFOs, sockets, devices) get the MD5 of the empty string;
   - each directory gets `md5(concatenation of the sorted hex digests of its child files and
     child directories)`: content only (no names, no type tag, no metadata). Symlinks are
     ignored, and a child directory that could not be listed is skipped with a warning;
   - result: `file_dict` and `dir_dict` (`{abs_path: md5_hex}`), merged over the roots with
     `dict.update`.
3. `reverse_dictionary` builds `{md5: [paths]}`; `remove_unique_items` keeps the groups of at
   least two paths. Files and directories are grouped separately.
4. `remove_redundant_entries(reversed_dict, dir_dict)` drops a group when all its members'
   parents have the same hash and there are at least two distinct parents (the group is
   "explained" by duplicated parents), so that only the top-most duplicated subtrees are
   reported. Partly explained groups are kept whole (docstring examples EXAMPLE1–3; EXAMPLE2 is
   a TODO). Roots' parents are not in `dir_dict` and trigger a `root directory ?` warning.
5. `compute_directory_likeness(reversed_file_dict, file_dict, dir_dict)`: for every pair
   (`itertools.combinations`, O(k²)) of directories containing a remaining duplicated file, it
   re-lists both directories with `os.listdir` and computes the multiset Jaccard index
   (`collections.Counter`) of the hashes of their immediate children, in percent.
6. `report(...)` returns plain text: the duplicated directory groups, the likeness pairs with
   `0 < likeness < 100` (`LIKENESS_THRESHOLD = 0`) sorted by decreasing likeness, then the
   duplicated file groups. One absolute path per line, groups separated by a blank line, in
   dictionary order; no sizes, no ordering by wasted space.

**Hash cache.** Enabled by default: `~/.pydfm` (`dbm.dumb`, i.e. the files `~/.pydfm.dat`,
`.dir` and `.bak`). Key: absolute path; value: `"<mtime as float> <size> <md5 hex>"`. As written
it **never hits** (`dbm.dumb` returns `bytes`, compared with a float and an int), so every run
rehashes everything, and it only grows (entries of deleted files are never removed). A naive fix
of the comparison would then feed `bytes` digests to the directory hash and crash.

**CLI.** `pydfm-nox [--db PATH | --nodb] [--printdb] [--cleardb] [--version] DIRECTORY...`.
`--db` requires that `PATH` already exists as a file (dbm.dumb then creates `PATH.dat`, `.dir`
and `.bak` next to it). Exit status: 0 when the analysis completes (whatever it found), 2 on
usage errors; any I/O error (unreadable file, file vanished during the scan, symlink or
unreadable directory where the likeness phase looks) aborts the whole run with a traceback.

## Running and Testing in This Devcontainer

- Run from the source tree (from `apps/pydfm`), never `pip install --user` nor `pip install -e`
  it (the home directory is shared with other devcontainers):
  `PYTHONPATH=. python3 scripts/pydfm-nox --nodb <dir>`.
- **Always pass `--nodb`**, or `--db` pointing to a pre-created file in a scratch directory, or
  set `HOME` to a scratch directory: otherwise pydfm writes its cache to `~/.pydfm*` in the
  shared home.
- Unit tests: `python3 -m unittest discover -s tests`, or
  `python3 -m pytest -p no:cacheprovider tests` (so that no `.pytest_cache` lands in the repo).
  They pass with Python 3.14 (`python3`) and with Debian 13's Python 3.13
  (`/usr/bin/python3.13`).
- Lint: `ruff check --no-cache .` (no ruff configuration in the repo yet; it reports style
  issues only, and skips the extension-less `scripts/*`). **Never run `ruff --fix` blindly:**
  F401 would remove the `pydfm.database` imports of `core.py`, which `scripts/pydfm-nox` uses
  through `pydfm.core` (`dfm.get_default_db_path`, `dfm.print_db`, `dfm.clear_db`).
- The Tk GUI (`scripts/pydfm`) cannot run here: `libtk8.6` is not installed.
- Experiments: build trees in a scratch directory. Permission cases (`chmod 000`) work because
  the agent is not root; bind mounts can be tested in a user namespace
  (`unshare -Urm sh -c 'mount --bind A B && ...'`); a non-UTF-8 name can be created with
  `open(b'caf\xe9.txt', 'wb')`.
- Packaging: `pip install .` (legacy `setup.py` path) still works in a venv. Run it on a copy of
  the tree (e.g. `git archive HEAD | tar -x -C <scratch>`): an in-tree build creates `build/`
  and `*.egg-info/`.

## Known Limitations (summary)

Reproduced or measured, unless `PLAN.md` tags them *[code]*; details, reproduction steps and
priorities are there.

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

## Git

Follow the meta repository rules (`../../CLAUDE.md`): the agent never commits; the developer
commits in this submodule, then bumps the submodule pointer in the meta repository.
