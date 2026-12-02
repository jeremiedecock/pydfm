# Agent Instructions for the PyDFM Project

## General Guidelines

- **Language:** All code, comments, identifiers and documentation must be written in English.
  The conversation with the developer is in French.
- **Scope:** Only make changes that are explicitly requested. Do not introduce unsolicited
  modifications.
- **Data safety first.** pydfm is meant to run on the developer's real data (terabytes of
  photos, music and documents). Never run it, nor any experiment, on real user data: build test
  trees in a scratch directory (`mktemp -d`), and use a scratch catalog (`--catalog`, or
  `XDG_DATA_HOME`), never the developer's. The scan only reads the scanned trees (files and
  directories opened with `O_NOATIME` when allowed) and writes only its catalog, and its
  duplicate claims are exact as of the scans; still, a report is never a proof that something
  can be deleted (the trees may change afterwards: `PLAN.md`, I8).
- **Roadmap:** `PLAN.md` holds the verified defects and the evolution plan discussed with the
  developer. Its section 4 records the developer's decisions (contents-only duplicates,
  user-approved or reversible actions, central catalog in `~` remembering unplugged disks,
  three analysis levels, an independent core library with CLI/JSON first, a single `pydfm`
  command, **native Debian 13: Python 3.13, and Debian 13 packages provide every requirement
  at the version required, so that nothing is ever required from PyPI**). New code must
  therefore run with `/usr/bin/python3` (3.13) and the `python3-*` packages of Debian 13. Read
  it before any change and keep it up to date (mark items done, add findings).
- **Installation: only the developer's procedure, here and on the developer's machine
  (security).** The README puts first the classic installations, for other users and
  developers: pipx or pip from PyPI, and an editable `pip install -e . --group dev`. The
  developer and the agent never use them: pydfm is installed only with Debian 13 packages,
  nothing downloaded from PyPI (README, "With Debian 13 packages only, without root"):
  `/usr/bin/python3 -m venv --system-site-packages DIR`, then
  `DIR/bin/pip install --no-index --no-build-isolation .` (`-e .` for an editable
  installation). Never run `pip` without `--no-index`, not even to try a classic procedure:
  the CI runs them (job `classic`). Here, such a venv goes to a scratch directory (the `run`
  skill), never to the shared home directory.
- **Git:** never commit, push, stage or stash: the developer commits. Read-only commands
  (`status`, `diff`, `log`, `show`) are fine. `/git-commit-message` proposes a message.

## Project Overview

PyDuplicateFileManager (**pydfm**) finds duplicated files, duplicated directory **subtrees**
(directories whose recursive content is identical) and pairs of similar directories in one or
several directory trees. Its distinctive feature, compared with usual duplicate-file finders, is
reporting the top-most duplicated subtrees instead of thousands of individual files.

- Author: Jérémie Decock. Started in December 2010 as `clonefinder`, renamed `pydfm` in 2015,
  dormant from 2017 (version `3.0.dev3`) to 2026, now being revived as version `4.0`
  (`4.0.dev0`; phases 0 to 4 of `PLAN.md` done: safety net and modernization, a correct
  read-only analyzer, the catalog and incremental scans, scale and speed (whose measurements on
  the developer's real disks remain to be made), then similarity and containment, and phase
  4b, ignored entries and atomic units, with the cache directories of `CACHEDIR.TAG`; phase
  5a, the TUI (`pydfm tui`: a browsing layer in the library, then a read-only Textual
  application with its overview, tree, duplicate groups, redundant and similar directories,
  differences and "where else is this?"; steps 5a.1 to 5a.6 done), whose exit criterion is not
  met yet (at 10⁷ files, a few interactions take 0.1 to 0.35 s and a quit during the load up to
  2.6 s: the status of step 5a.6 in `PLAN.md`, with proposals) nor measured on the developer's
  largest catalog (on the host: `benchmarks/tui.py`); next: phase 6, the safe actions (plans
  verified against the catalog, then applied by moving entries to the Trash or a quarantine
  directory after a byte comparison with a surviving copy, journaled and undoable), specified
  in step 6.0 of `PLAN.md` (its answers to be confirmed by the developer), from its step 6.1
  (the tests first), then phase 5b, the web UI (decision 15 of `PLAN.md`), the developer's
  decisions on the open points of phase 5a remaining open meanwhile). Published on PyPI as `pydfm`
  (only the 3.0 development versions of 2016 so far; release procedure in `docs/developer.rst`),
  source on GitHub
  (`jeremiedecock/pydfm`, branch `master`). MIT license.
- Pure Python ≥ 3.13, standard library only at runtime, but for the TUI (`pydfm tui`), which
  needs Textual (`python3-textual`, imported by that subcommand only: the `tui` extra, and a
  `Recommends` of the `.deb`).
- Target platform: Linux (Debian 13); Windows/macOS are explicitly out of scope and must not
  drive technical choices.

## Project Structure

| Path | Role |
|---|---|
| `src/pydfm/scan.py` | The facts: `scan()` walks the trees into a `Tree` (parallel arrays, one entry per path in preorder; digests in `Digests` buffers), `read_digests()` and `read_partial()` read a file (I5 protocol), `read_cache_tag()` the head of a `CACHEDIR.TAG` (with `cache_tags`: the directories holding a valid one are `Tree.tagged`); roots, aliases, mount points (`/proc/self/mountinfo`), statuses and `Issue`s; the shell `Patterns` (by name or absolute path, a trailing `/` for directories) of the `Excludes` and of the rules; `Progress`, `Hooks` and `Steps` (the progress of a computation by passes, reported every `PROGRESS_STEP` items: a callback may raise to cancel). |
| `src/pydfm/rules.py` | The rules of PLAN.md 2.3.10: `Rules` (ignore and atomic patterns, `ignore_cache_tags`, `BUILTIN_ATOMIC`), and the `Masks` of a `Tree`: the ignored entries (the tagged directories too, with `ignore_cache_tags`) and the atomic units, as ranges of the preorder (`ranges()`), the ignored entries counted by rule (`totals()`, `ignored_in()`) and the directories holding them (`holders()`); the names matched together (joined by NUL, searched for a literal fragment of each pattern). |
| `src/pydfm/contents.py` | Which files are read, and how: `read_contents()` (the I/O funnel: size groups, heads and tails, full hashes; the modes `preview`, `analysis`, `inventory`; the *externals*, files of other snapshots compared too; `files`, the files classified), reader processes per physical device, FIEMAP order on hard disks. |
| `src/pydfm/devices.py` | The storage of a file system (`device_of()`: hdd, ssd, nvme or unknown, from mountinfo and sysfs), the `PROFILES` (readers, whole-read limit) and `ReadPolicy` (overrides). |
| `src/pydfm/core.py` | The analysis: `analyze_tree(tree, rules)` returns an `Analysis` (plain data): exact classes, groups at their distinct positions, hard links, empty items, statistics, the containment (`Containment`, and the `Redundant` directories whose contents all, or almost all, exist elsewhere), the entries of every class (`ClassIndex`), the ignored entries as if deleted and the atomic units as single contents (2.3.10); `analyze()` scans and reads in memory first (no catalog); `locate()` lists every copy of one entry (from `ClassIndex`; `state_of()`, `copy_of()`). The objects of an analysis hold the index of their entries in `Analysis.tree` (`entry`, and `Member.same_data_entries`; never compared: they compare by paths). |
| `src/pydfm/browse.py` | The browsing layer of the TUI (phase 5a, no UI import): a `Browser` built once per analysis (prefix sums of the sizes, the group of every class, the members of each section sorted by entry) answers the queries of the views as plain data, paged (`Page`, `PAGE` rows): the figures of any entry (`Item`: size, files, unknown, unique, lost, freed, ignored, dup, copied, group, flags), the children of a directory in each of `ORDERS` (`Listing`, the others totalled in `Total`), the roots in each order, the `position()` of an entry in the list holding it (the jumps of the views), the `SECTIONS` of groups filtered by size, names and directory, the members, `group_of()`, the redundant directories, `where()` (the files never hashed of its sizes counted, phase `where`) and `copies()` (paged), the issues, whether the root of an entry is `mounted()`, `similar()` and `compare()` kept, `differences()`. |
| `src/pydfm/tui.py` | The TUI (`pydfm tui`, phase 5a, Textual): `TuiApp` loads the analysis and its `Browser` in a thread worker (its own read-only catalog connection; the garbage collector disabled meanwhile, the objects loaded then frozen), behind `LoadingScreen` (phase, work done, a bar, time elapsed; quitting cancels the load through its progress hook), then shows the views (Textual modes, keys `1` to `5`, one entry `1-5` of the footer; the title names the directory marked for a diff): `OverviewScreen` (the roots, the head of the report, the findings, the directories holding ignored entries, the issues; Enter opens a root in the tree, a finding in its view, the entry of an issue shown in the tree), `TreeScreen` (in the manner of `ncdu`: the children of a directory, above the roots the roots, with Size, Unique, Freed, Dup, the flags at fixed positions `=*R!?eiUu` and the names; the path and the figures of the directory above them; `s` the order, Right and Left or Backspace into and up, the row left highlighted), `GroupsScreen` (the groups of a section of the report, fields above the list: the section, also `[` and `]`, the names, the minimum size of a copy, "under the directory of the tree", followed when the tree moves; Enter opens a group) and `RedundantScreen` (the redundant directories, "under the directory of the tree"; Enter opens one), both on `_Filtered` (on `_Fields`: Tab between the fields and the lists, Escape leaves a field, the line under the list describing the field), and `SimilarScreen` (on `_Fields`: the pairs of similar directories, each on two lines, A then B, searched in a worker when first shown and whenever Enter applies its fields, the minimum similarity, the minimum size and the limit; Escape cancels a search; Enter shows the differences of a pair), and the screens pushed on them (`WhereScreen`: every copy of an entry, the files never hashed of its sizes counted in a worker that closing the screen cancels; `GroupScreen`: a group, its members each followed by the other paths of its data, with their mounted state and notes, or the paths of a set of hard links; `RedundantDirectoryScreen`: its witnesses and its contents found nowhere else; `DifferencesScreen`: what differs between two directories, compared in a worker that closing the screen cancels: the two sides, the bytes in common and identical, the differences of the kind of change chosen, the keys of an entry acting on a path in A, or in B after `b`); on any row naming an entry (`PagedTable(entry=...)`), Enter opens it (a directory in the tree, anything else in `WhereScreen`), `t` shows it in the tree, `w` where else, `g` its group (or that of the duplicated directory holding it: `TuiApp.show_group()`), `c` copies its path (OSC 52, only when printable), `o` opens its directory with `xdg-open` (a graphical session, the root mounted, still a directory), `m` marks a directory for a diff (`TuiApp.mark`), `d` shows what differs between the marked directory and this one (neither inside the other: `TuiApp.diff_with_mark()`), `M` clears the mark; `PagedTable`, a `DataTable` holding one page of a query (`Column`s, the flexible ones for the paths sharing the width left, cropped by their beginning line by line; rows of `row_height` lines; string cells always escaped by `quote()`, never markup); a notice below 80 × 24; `run()`. |
| `src/pydfm/compare.py` | `similar()`: the pairs of similar directories (byte-weighted Jaccard of their recursive contents; candidates from an inverted index, then their pairs of ancestors); `compare()`: what differs between two directories (renamed, modified, only in one, unknown). |
| `src/pydfm/catalog.py` | The catalog (SQLite, schema version 3): `Catalog.scan()` (walk, reuse the valid digests, find the externals, read what the funnel needs with checkpoints but what the rules ignore, store the snapshots with their rules and the directories tagged as caches), `load()`, `analyze()` and `locate()` (load snapshots into a `Tree`, analyze them under the rules; progress phases `load` and `analyze`), `forget()`. |
| `src/pydfm/volumes.py` | Volume identification: `identify_volume()` (file-system UUID by `FS_IOC_GETFSUUID` or udev, path inside the file system, whether inode numbers are stable). |
| `src/pydfm/config.py` | The TOML configuration file (`$XDG_CONFIG_HOME/pydfm/config.toml`: `catalog`, `[scan]`, `[report]`, `[rules]`) and `parse_size()`. |
| `src/pydfm/report.py` | Every report states the rules in effect. `format_text()` (paths escaped by `quote()`; its head shared with the TUI: `root_notes()`, `summary_lines()`) and `to_json()` of an `Analysis`; `format_scan()`; `format_similar()` and `similar_to_json()`; `format_comparison()` and `comparison_to_json()` (diff); `format_locations()` and `locations_to_json()` (where). |
| `src/pydfm/cli.py` | The `pydfm` command: subcommands `scan`, `report`, `similar`, `diff`, `where`, `tui` (imports `pydfm.tui`, hence Textual, only when run), `forget` (the rules for all but `forget`; argparse, `main(argv) -> int`, console entry point, exit statuses, progress on stderr). `python3 -m pydfm` runs it too (`__main__.py`). |
| `src/pydfm/__init__.py` | `__version__`, the single source of the version (read by `pyproject.toml` and `docs/conf.py`). |
| `benchmarks/calibrate.py` | Measurements to run on the host, on each real disk: cold reads by size class and number of readers, and `pydfm scan` times (to calibrate `PROFILES`). |
| `benchmarks/tui.py` | Measurements of the TUI (the exit criterion of phase 5a), to run on the host over the largest catalog (read-only, with the configuration of `pydfm tui`), or here over a synthetic catalog (`--synthetic FILES`: the realistic tree of `test_scale.py` written into a new catalog): the load by phase, the memory, then every view driven headless by its keys (`App.run_test()`, the keys posted to the application rather than through `Pilot.press()`, which waits 20 ms or more), each interaction timed from its key to the screen updated; the longest time between two progress reports (the latency of a cancellation); `--quit-at` times a quit during the load. |
| `tests/` | The test suite (see below); `tests/data/` holds the hand-made trees `test1` … `test6` and the files of the hash tests. |
| `pyproject.toml` | Packaging (setuptools, `src/` layout, `pydfm` entry point), the `tui` extra (Textual), the `dev` dependency group (the development tools and Textual; every requirement `~=` its Debian 13 version) and the configuration of pytest, coverage, black, isort, mypy (strict) and pylint. |
| `justfile` | Development recipes (`just` lists them). |
| `debian/` | Debian packaging (dh-python + pybuild-plugin-pyproject, native format `4.0~dev0`; `Recommends: python3-textual`, also a `<!nocheck>` build dependency for the tests of the TUI); the tests run during the build, scale tests excluded. |
| `.devcontainer/` | The development container: `debian:trixie`, Debian packages only, plus the reference duplicate finders and benchmark tools. |
| `.github/workflows/ci.yml` | CI. Job `check`, in `debian:trixie` (and `debian:testing`, non-blocking), Debian packages only (`python3-textual` included, and `python3-mdit-py-plugins`, which the metadata of Textual requires): lint, mypy, tests, `.deb` build, the installation with Debian 13 packages and `pip install --dry-run --no-index --group dev` (Debian 13 satisfies every requirement). Job `classic`, on GitHub's Ubuntu runner with python.org's Python 3.13 (and 3.14, non-blocking), everything from PyPI: the user installation (with the `tui` extra), then the editable one with the dev group and `just check`. |
| `docs/` | Sphinx skeleton (introduction from the README, developer notes: contributing, release procedure); not built anywhere yet. |
| `man/pydfm.1` | The man page (the views and the keys of the TUI included), installed by the `.deb` (copied by hand in the installation with Debian 13 packages only, see the README). |

## How It Works

`Catalog(path).scan(roots)` then `Catalog(path).analyze(paths)` (the CLI), or
`analyze(roots, cross_mounts=False, mode="analysis", hooks=Hooks())` in memory (details in
`PLAN.md`, 2.1, 2.3, 2.4, 2.5, 2.6 and the status of phases 1 to 3 in 2.10):

1. `scan()` (`scan.py`): each root is resolved with `os.path.realpath`; a root equal to or
   inside another one (by path) is not scanned again, nor a root that is the same directory
   (`(st_dev, st_ino)`) as one already scanned (bind mount). Each directory is opened with
   `O_DIRECTORY | O_NOFOLLOW | O_NOATIME`, checked against its `lstat`, listed with
   `os.scandir(fd)` and one `lstat` per entry (`fstatat`), its entries sorted by name, then
   re-`lstat`'ed once its subtree is done ("changed" if its times moved). Symbolic links are
   recorded with their target, never followed; special files with their type, never opened.
   Mount points below a root (from `/proc/self/mountinfo`) are not entered unless
   `cross_mounts`; a directory met twice is an `alias`; network or FUSE mounts with related
   sources get a `possible-alias` issue; entries matching the `Excludes` (user patterns, and
   the files of the catalog) are recorded as `excluded`, never stat'ed (a directory, as the
   listing says, or of unknown kind, like an entry whose `lstat` fails). The result is a `Tree`:
   entries in preorder, names sorted as bytes (the subtree of `i` is `i` to `end[i]`), with
   kind, status, identity, size, times.
2. `read_contents()` (`contents.py`) reads what the classes need, once per inode (hard links
   share the first entry), among the non-empty regular files that are OK and the externals:
   none of a size that no other file has; of a shared size, the small ones (up to
   `max(8 KiB, whole_max)` of their device) whole, the others by their head and tail first
   (`read_partial()`: 2 × `PARTIAL_BLOCK` bytes, a 128-bit partial digest), then whole if
   their size and partial digest match another file's (`read_digests()`: SHA-256 and the
   partial digest on the way). Mode `inventory` reads every file whole, `preview` nothing.
   Each read follows I5: `open(O_NOFOLLOW | O_NONBLOCK | O_NOATIME)`, `fstat` equal to the
   `lstat` (inode, size, `mtime_ns`, `ctime_ns`), 1 MiB reads (or `pread` of head and tail),
   `fstat` again and a byte count, `posix_fadvise(DONTNEED)` after. Failures set the status of
   all the links (`unreadable`, `vanished`, `changed`); nothing is fatal. Digests already in
   `tree.digest` and `tree.partial` (set by the catalog) are not computed again. From 2,000
   files or 256 MiB, the reads run in reader processes (`forkserver`, by batches, at most
   `readers` batches in flight per physical device; threads are slower than one with small
   files); a hard disk is read by one reader in FIEMAP order; the hooks run in the calling
   process before a file is handed to a reader.
3. `analyze_tree()`: one bottom-up pass gives every entry three exact classes (AHU naming,
   interned byte keys, no hash at the directory level): *content* (relation C: names ignored),
   *layout* (relation N: names included, for the `names_differ` label) and *physical* (inodes of
   the non-empty files: hard-linked copies are the same data). Any entry whose status is not OK
   gets a class of its own, and so does every directory holding one (incomplete: never a
   duplicate). A file without digest is unique when no other file has its size, or its size
   and partial digest; otherwise it is *unverified* (class keyed by size, partial digest and
   name: a candidate, `Group.verified` false, never a duplicate, one `not-hashed` issue per
   root), and so is every directory holding one. Members of a content class are one entry per physical class (the others are
   `same_data`); a class is reported when its members have two distinct *positions* or more
   (2.3.4: a root is a position of its own; otherwise one per parent class, with the children
   of one parent of that class standing for all of them), showing one member per position and
   counting the others as `implied_copies`. Empty items (only empty files and directories) are
   never groups, only counted; symbolic links and special files only count within their
   directories.
4. The containment (`Containment`, PLAN.md 2.3.5): the *contents* are the classes of the leaves
   (files, empty ones included, symbolic links, special files, empty directories; an entry not
   OK or a file never hashed is a content of its own); each is counted at the lowest common
   ancestor of its copies (found with `ClassIndex`: the entries of each class in preorder), and
   the bytes of each inode at the common ancestor of its hard links, then summed up: for every
   directory, `lost` (contents with every copy inside), `lost_bytes`, `freed`. A hard link
   elsewhere is a copy but frees nothing. `Analysis.redundant`: the top-most directories,
   complete, verified and not empty items, whose contents all exist elsewhere without being
   exact copies (those are groups), or all but at most 5 % of their bytes (their contents found
   nowhere else listed), and whose deletion frees something, with up to 3 witnesses (where the
   copies are, each byte credited once). Each directory is judged alone: deleting several can
   lose data.

The rules (`rules.py`, PLAN.md 2.3.10), applied by `analyze_tree()` first: `Masks(tree,
rules)` marks the *ignored* entries (matching an ignore rule, below one, or directories holding
only ignored entries; never a root, never inside a unit; with `ignore_cache_tags`, a rule after
the patterns, the directories of `Tree.tagged` too: a scan with this rule reads the first 43
bytes of every regular file `CACHEDIR.TAG` (I5), and the catalog flags the directories holding
a valid one in `node.extra`) and the *atomic units* (matching an
atomic rule, built in `*.git`, `.hg`, `.svn`, `.bzr`; not ignored, not inside a unit), as
ranges of the preorder; the names are matched together (joined by NUL by chunks, `str.find` of
a literal fragment of each pattern, then `fnmatch` on the candidates), the paths only below the
directories compatible with the literal prefix of a path pattern. The ignored entries are
analyzed as if deleted: each gets a class of its own, the directories are classified without
them, their reads count for nothing (a file whose first link is ignored is compared through its
other links: `Classes.remap`), their issues are dropped; only the physical figures keep them
(`freed`, and their count and bytes apart: `Member.ignored`, `Analysis.ignored_totals`). A
unit is keyed by its layout class (`b"U"` + id: relation N, never equal to anything but an
identical unit), is one content in the containment, while the entries inside it are no
contents but copies of the contents outside (a class first met inside a unit is counted at its
first copy outside); the groups only inside units are counted (`groups_inside_units`), the
members inside units or units flagged, the hard links only inside units, the empty items
inside units and the similar pairs with a side inside a unit left out; units are never
redundant, the witnesses inside one are shown as the unit. A scan does not read the files that
its rules ignore (`files_to_read()`: the files compared, `compared_files()`, or every one in
inventory mode), and leaves the files of the other snapshots that they ignore out of its
externals (`_IgnoredFiles`); its rules are recorded with its snapshots (`Root.rules`, merged
when a scan replaces a part of a snapshot; `ignore_cache_tags` only if both had it, as it also
says that the tags were read), and an analysis with other rules sees the files that they
ignored as never hashed (its `not-hashed` issue and the root name the rules of the scan), or,
with `ignore_cache_tags` over a scan without it, compares its cache directories (the root says
so). The issues of the ignored entries never make a scan nor an analysis partial.

The catalog (`catalog.py`, schema in `_SCHEMA`, `PRAGMA user_version` 3, migrated from 1 and
2 by the first scan) adds, around steps 1 and 2: the volume of every device met (`volumes.py`: key `uuid:UUID`, paths inside the file
system); the reuse of the digests and partial digests of the `content` table (one join with a
temporary table), keyed by inode on ext4/XFS/f2fs and by a digest of the path elsewhere, valid
only with the same inode, size, `mtime_ns`, `ctime_ns` and hash (partial: its parameters), and
if the file was not racy (`max(mtime, ctime) < hashed_ns - RACY_MARGIN_NS`, 3 s); the
*externals*: the files of the other snapshots whose size is that of a file scanned (leaving out
what the scan replaces), read too when their root is mounted at its path (their digests then
stored in their snapshots); the mode of each root (`--mode`, or `inventory` inside a
`[scan] inventory` directory and on removable disks, `analysis` otherwise; a splice keeps the
weakest);
the commit of the new digests every `CHECKPOINT_SECONDS` (and on Ctrl-C); then, in one
transaction, the snapshot of each root in `node` (key: names joined by NUL, so that key order
is preorder and a subtree is a key range), replacing the roots it covers, or spliced into an
outer root of the same volume. Loading builds a `Tree` back (volume id as `dev`): a directory
met twice (same volume and inode) is an alias, a file inode met twice with other times is
`changed` (moved between the scans of two roots), so that stale snapshots never yield a
duplicate of itself. Paths asked are found by volume (`_find`), else by the paths stored;
each root loaded says whether its volume is at its path now (`Root.mounted`).

`similar()` (`compare.py`, PLAN.md 2.3.6): the similarity of two directories is the bytes in
common (the multisets of the contents of their non-empty files, names and organization
ignored; files never hashed and entries not OK never match; an incomplete directory compared on
its known part) over the bytes of either; candidates come from an inverted index of the entries
of each directory (files by content, subdirectories by class, held by at most `MAX_SHARING`
directories), are measured when their smaller side is mostly in the other at the first level,
then their pairs of ancestors (both parents, or one) as long as they can reach the threshold and
stay similar or get closer. Left out: exact copies, nested pairs, a directory with a copy of its
own subdirectory, pairs already shown inside copies, pairs under a similar pair of parents or a
one-sided pair at least as similar, pairs with no more in common than a closer pair below them.
`compare()` walks two directories by name (identical = same layout, collapsed), then matches
what differs by contents: renamed (the same contents elsewhere in the other one), modified (same
path, both contents absent from the other), only-a/only-b (collapsed into directories), unknown.

`Browser(analysis)` (`browse.py`, PLAN.md 2.10, phase 5a): the figures of an entry come from
prefix sums of the sizes (`size`: every regular file at or below it, of every status, ignored
or not), the kinds as bytes (`files`), the sorted files not OK (`unknown`), the masks (`ignored`,
`ignored_bytes`: all the bytes of an ignored entry), and the `Containment`, which gives, for
every entry (files, symbolic links and special files too), what deleting it alone would lose
(`lost`, `lost_bytes` shown as `unique`: none for an ignored entry or one strictly inside a
unit) and free (`freed`); `dup` is the share of the bytes compared (the ignored ones aside)
whose contents have a copy. Children are sorted by decreasing figure, ties in the order of the
tree: the first and last `WINDOW` rows selected with a heap, the pages between them from a sort
kept for the last 8 directories; `position()` ranks an entry among them in one pass over
their figures (a jump to it). The progress of `Catalog.load()`, `analyze_tree()`, `Browser()`,
`similar()`, `compare()` and `Browser.where()` (phases `load`, `analyze`, `browse`, `similar`,
`compare`, `where`) is reported by passes (`Progress.step`, `entries` done of `total`), and a
callback raising an exception cancels them (nothing is written).

`format_text()` prints the roots (with their scan times, and the rules of their scans when
they differ) and counts, the rules in effect, the duplicated directories,
the directories whose contents all (then almost all) exist elsewhere, the duplicated files,
the duplicates inside duplicated directories, each by decreasing recoverable bytes (`size ×
(members − 1)`; members "+ N ignored entries of SIZE", flagged as units or inside one), then
the hard links, the empty items, the ignored entries (by rule, the directories holding the
most), the errors (partial analysis), the mount points not entered and the entries excluded. Every path is escaped by `quote()` (backslashes, control and
invisible characters, undecodable bytes as `\xNN`). The order is deterministic.
`to_json()` gives the same data (format 1; paths as decoded by `os.fsdecode`, ASCII output).

**CLI.** `pydfm scan [--exclude PATTERN]... [--cross-mounts] [--mode MODE] [--rehash]
[--device-type hdd|ssd|nvme] [--readers N] ROOT...`,
`pydfm report [--json] [--min-size SIZE] [PATH...]`,
`pydfm similar [--json] [--min-similarity PERCENT] [--min-size SIZE] [--limit N] [PATH...]`,
`pydfm diff [--json] DIR_A DIR_B`, `pydfm where [--json] PATH...`,
`pydfm tui [--min-size SIZE] [PATH...]`, `pydfm forget ROOT...`, each with `--catalog PATH` and `--config PATH`, all but `forget` with
the rules `--ignore PATTERN`, `--ignore-cache-tags`, `--no-ignore` (drops those of the
configuration) and `--atomic PATTERN` (`[rules]` of the configuration). Exit status: 0 complete
(nothing found), 1 duplicates, similar pairs, differences or copies found, 2 usage or internal
error (a top-level handler prints the traceback), 3 partial (some issue other than a mount point
not entered or an excluded entry, e.g. unverified files; for `where`, also never-hashed files of
the same sizes; for `diff`, contents not known), 130 on Ctrl-C; `tui`: 0 once quit, 2 when
Textual is missing, standard input or output is not a terminal, the catalog cannot be opened
(checked before the screen is taken over), or after an error (its message printed once the
terminal is restored). Live progress on stderr only when it is a terminal. Only `scan` and
`forget` write, and only to the catalog; `report`, `similar`, `diff`, `where` and `tui` open it
with `PRAGMA query_only`.

## Running and Testing

- Everything runs with Debian's `/usr/bin/python3` (3.13) and Debian packages. Never install
  anything into the home directory, shared with other devcontainers (no `pip install --user`,
  no pip cache: `--no-cache-dir`), nor run `pip` without `--no-index`: the only installation
  is the developer's procedure (see General Guidelines), into a scratch venv.
- Run from the source tree: `just run scan <dir>` (i.e. `PYTHONPATH=src python3 -m pydfm`),
  always with a scratch catalog (`--catalog`, or `XDG_DATA_HOME` and `XDG_CONFIG_HOME` set to
  scratch directories): the default one is in the shared home directory.
- Checks (the CI job `check` runs `just lint`, `just mypy`, `just test`, `just deb`, then the
  installation with Debian 13 packages and its `--no-index` check of the dev group; the job
  `classic` runs the classic installations, then `just check` with the dev group from PyPI):
  - `just test` (pytest, about 30 s), `just test-quick` (without the scale tests),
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
| `support.py` | Tree builder (`make_tree`: files, dirs, `Symlink`, `HardLink`, `Fifo`, `Socket`, `Unreadable`), `run_analysis()` returning a `Result` (claimed groups as relative paths, errors, labels, sizes, hard links, ignored entries and unit flags..., `where()` and `diff()`: it scans into an in-memory catalog per base directory, with a clock `SETTLED_NS` ahead so that files are never racy, then analyzes what the catalog loads; `exclude`, `ignore` and `atomic` patterns), injection points (`before_stat`, `before_read`, `record_content_reads`: they set the `Hooks` of the analysis), `run_cli()` (always with a scratch `HOME`) and `scan_and_report()`. |
| `test_regressions.py` | One test per verified defect of `PLAN.md` (A1 … F7), asserting the *correct* behavior; the defects not fixed yet would be marked `xfail(strict=True)` with the defect id (none left since phase 2). |
| `oracle.py`, `test_oracle.py` | A brute-force oracle (content and layout classes, collapsed positions of 2.3.4, containment of 2.3.5, per directory and per entry, contents shared by two directories, ignored entries and atomic units of 2.3.10) and Hypothesis properties against it (claims, completeness, collapsing, containment, redundant directories, similarity, differences, ignored entries analyzed as if deleted, units reported whole: all hold); the analysis loaded from a catalog equals the analysis of the scan in memory. |
| `test_golden.py`, `golden/` | Golden text reports of `tests/data/test1` … `test6` (paths relative to `tests/data`). |
| `test_scale.py` | Synthetic scale tests under time limits (marker `scale`); `test_analysis_at_scale`, `test_rules_at_scale` (the cost of the rules, on a tree holding caches and repositories) and `test_browser_at_scale` (the browsing layer: `Browser()` and the time of each query) take `PYDFM_SCALE_FILES` files (10⁵ by default; 10⁷: about 90 s and 5 GiB each). |
| `test_browse.py` | The browsing layer: the figures and flags of hand-made trees (copies, hard links inside and outside a directory, symbolic links, empty items, entries not known, previews, ignored entries and units, roots not mounted), the pages of children in every order and window, the paths, the entries of the objects of an analysis (`same_data_entries` too); properties against the oracle (figures, sums, pages and positions in every order, the roots, sections and their filters, redundant directories, `where` and `copies` equal to `locate`, `group_of`) on any trees with hard links and on previews under rules; the progress hooks of every phase, `where` included, and their cancellation. |
| `test_tui.py` | The TUI (skipped without Textual), headless through `App.run_test()` at 80 × 24 and 120 × 40, assertions on the data of the widgets: the command (help, Textual missing, no terminal, no catalog, its options and the configuration reaching the analysis, the errors of the load), the load (its progress, quitting with `q`, Ctrl-C and Ctrl-Q during it and after it within a second, the objects frozen), the overview against the library (`to_json()`, `summary_lines()`, the issues paged), names shown literally and escaped, the tree (its rows, figures and flags on hand-made trees, the orders, into and up, the roots, the pages of a directory of 450 children, entries not known, units, previews), where else (the copies of `locate`, the files never hashed counted in a worker, cancelled by closing the screen and by quitting), the jumps (Enter and `t` from the overview and from the copies), the groups (every section against the JSON report, `[` and `]`, the fields of the minimum size, of the names and "under the directory of the tree", the screen of a group with its other paths of the same data, units, ignored entries, candidates and copies not mounted, `g` in each case), the redundant directories (their witnesses and contents found nowhere else, the filter), the similar directories (the pairs of `similar()`, on two lines each, the fields of the minimum similarity, the minimum size and the limit, a search cancelled by Escape and by quitting), the differences (`m` then `d`, as `compare()`, each kind of change, `b`, Enter and Escape, a comparison cancelled by closing the screen and by quitting), the marks and `d` refused when they must be, Enter on the findings, copying and opening refused when they must be (`copy_to_clipboard()` and `subprocess.Popen` replaced), `PagedTable` (page boundaries, an empty list, paths cropped by their beginning), the keys panel, the footers within 80 columns, the notice below 80 × 24. |
| `test_rules.py` | Ignored entries and atomic units (PLAN.md 2.3.10): the two motivating cases (generated files, clones of one repository), the rules, the names matched together as one by one, the scans not reading the ignored files, analyses with other rules than their scans, the cache directories (`CACHEDIR.TAG`). |
| `test_compare.py` | Similar directories (threshold, exclusions, climbing, pairs shown once) and the differences between two directories (each kind of change), with their reports. |
| `test_contents.py` | The funnel (`small_blocks` fixture: heads and tails of 4 bytes), the modes, the externals, unplugged volumes, the migration of version 1, reader processes (`processes` fixture), devices on a fake sysfs. |
| `test_catalog.py` | The catalog with the real clock or `settled()`: digests reused or not (racy rule, A9, moved files by key type), interrupted and crashed scans resuming, snapshots replaced or spliced, moves between scans, volumes mounted elsewhere or unplugged, excludes, the rules of the scans (recorded, merged, the ignored files of other snapshots not read), `locate()`, versions. |
| `test_scan.py`, `test_analysis.py`, `test_config.py`, `test_cli.py` | The scan and the reads (I5, mounts, roots, excludes, patterns and their fragments), the analysis and its reports, the configuration file, the command line. |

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

- **Not calibrated on real disks**: the device profiles (`devices.PROFILES`) come from the
  plan, the devcontainer only sees an NVMe through overlayfs (`benchmarks/calibrate.py` is to
  be run on the host). About 480 bytes of RAM per entry at the peak of an analysis; a rescan
  without change costs about 20 µs per file (walk in one process, digest lookups, snapshot
  rewritten whole), the catalog about 300 bytes per file; finding the files of the other
  snapshots scans the whole `node` table.
- **A moved or renamed file is read again** (Linux updates its `ctime`, which validates the
  digests); the files of a moved directory are not, where inodes are stable (ext4, XFS, f2fs;
  elsewhere digests are keyed by path).
- **Snapshots of different times**: each root shows its scan time; something moved between
  the scans of two roots is incomplete (never its own duplicate), but a file deleted since its
  scan is still claimed: rescan before acting (phase 6 re-checks everything).
- **Changes within a clock tick are invisible**: Linux 6.12 timestamps are coarse (a few ms),
  so that a file rewritten with the same size right after its `lstat` keeps its times; the
  claims are exact as of the scan, and must be re-verified before any action (phase 6).
- **Order of the roots with bind mounts**: a directory that is the same as a root scanned
  earlier is an alias, which makes its parents incomplete: give the outer root first.
- **Recoverable bytes** ignore hard links leaving a group (exact per-inode accounting is the
  planner's, phase 6).
- **Unverified candidates** only among never-hashed files (a preview, a volume not mounted
  when compared): a hashed file of the same size is not shown with them (`where` counts
  them).
- **Similar directories are found from candidates**: two directories whose files are spread
  so that no pair of their subdirectories shares most of its first-level entries are missed;
  entries held by more than 64 directories give no candidate.
- **Redundant directories are judged one at a time**: deleting several of them can lose data
  (see their witnesses); a copy in the Trash, a cache or a snapshot counts like any other (A12,
  phase 6). No actions yet (phase 6).
- **The TUI loads the whole analysis first** (no cache): at 10⁷ synthetic files, 100 s and
  6.4 GiB resident. Then, at 120 × 40, most interactions take under 0.09 s, but the first show
  of each view, the screen of a diff, the order dup, a jump into the middle of a directory of
  3·10⁵ entries and any key during a search of the similar directories take 0.12 to 0.33 s, and
  a larger terminal renders more (at 200 × 60, pages and orders 0.1 to 0.17 s); a quit during
  the loading of the snapshots takes up to 2.6 s (measured by `benchmarks/tui.py`; PLAN.md,
  status of step 5a.6).
