# PyDFM Evolution Plan

Working document shared by the developer and the agents, to define step by step how pydfm is
revived and upgraded. Started on 2026-11-28 from a full review of the code as of commit `fee6e0c`
(May 2017, version `3.0.dev3`), a reproduction campaign of the suspected defects, benchmarks on
the development machine and a survey of the state of the art.

**Contents.** 0. Context and goals · 1. Defects of the current version (A–T) · 2. Improvements
with the current stack: 2.1 integrity, 2.2 tests and engineering base, 2.3 detection
algorithm, 2.4 performance (storage types, parallelism, RAM), 2.5 SQLite catalog, 2.6
incremental rescans, 2.7 CLI, reports, TUI and web UI, 2.8 dependencies and Debian, 2.9 benchmarks,
2.10 roadmap · 3. Prospective: changes of technical stack · 4. Decisions · 5. Next
batches · Appendix: reproduction campaign.

## 0. Context and Goals

- **What pydfm must do well:** find redundant data in large personal archives: duplicated
  files, and above all duplicated directory subtrees and very similar directories, so that the
  user can clean them up with confidence.
- **Target volumes:** from a few hundred GB to 1–8 TB, holding from a few hundred thousand to a
  few tens of millions of "small" files (pictures, music, PDF...), on a mechanical hard disk
  (HDD), a SATA SSD or an NVMe SSD, on a machine with 32 to 128 GB of RAM.
- **Platform:** Linux, ideally Debian 13 (Python 3.13 is the system interpreter). Windows and
  macOS support would be a bonus considered afterwards, and must never cost simplicity,
  efficiency or performance on Linux.
- **Priority #1: data integrity.** pydfm must never lead the user to delete the last copy of
  anything: a false "duplicate" is far worse than a missed one. The analysis itself must never
  modify the analyzed data.

**Priority scale used below.**

| Priority | Meaning |
|---|---|
| **P0** | Can lead the user to delete the only copy of some data in realistic situations, or makes the tool unusable on a real volume (crash, no result). |
| **P1** | Wrong or incomplete results, the same risk of loss in contrived or adversarial situations, or blocks the target scale. |
| **P2** | Usability, maintainability. |
| **P3** | Minor, cosmetic or legacy cleanup. |

**Evidence tags.** *[verified]*: reproduced by running the real CLI (`scripts/pydfm-nox`) on a
purpose-built tree (Python 3.14 and Debian's 3.13, 2026-11-28, see the appendix); *[measured]*:
benchmarked (section 2.9); *[code]*: established by reading the code.

## 1. Defects of the Current Version

### Summary

| Theme | Items | Highest priority |
|---|---|---|
| A. Data integrity: false duplicates | A1–A12 | P0 |
| B. Data integrity: hidden or missing information | B1–B4 | P1 |
| C. Robustness: crashes that lose the whole run | C1–C8 | P0 |
| D. Hash cache (`dbm.dumb`) | D1–D7 | P1 |
| E. Performance and scalability | E1–E10 | P0 (E1) |
| F. Report and usability | F1–F9 | P2 |
| G. CLI and GUI | G1–G4 | P2 |
| H. Code, packaging and documentation | H1–H9 | P2 |
| T. Tests | T1–T4 | P0 (prerequisite of every fix) |

The current version only reads the analyzed trees (it never deletes nor modifies files, apart
from atime updates, E10). The danger lies in its **reports**: the user acts on them by hand, and
several situations make them claim that two directories are identical when they are not, or
when they are the very same data.

Besides the hand-built scenarios, a brute-force oracle compared the current code with the
structural truth on 6,000 random trees written to disk (depth ≤ 4, up to 3 roots, symlinks,
FIFOs, unreadable entries): **2,197 false "identical directories" pairs** (symlinks ignored
1,581, unreadable subdirectories dropped 419, empty directory = empty file 44, FIFO = empty
file 24, combinations 129), 743 reported groups mixing different contents, 199 crashes, and
**455 real duplicate groups hidden** (B1).

### A. Data integrity: false duplicates

- **A1 (P0) — The same data reached through two roots is reported as duplicated.** *[verified]*
  `pydfm-nox data data_link` where `data_link -> data` is a symlink, and the same with a bind
  mount of `data` (tested in a user namespace): `data` and `data_link` are reported as
  "DUPLICATED DIRECTORIES" (with misleading `root directory ?` warnings). Deleting either one
  destroys the only copy. Roots and nodes are identified by `os.path.abspath` only (symlinks are
  not resolved, `(st_dev, st_ino)` is never compared), so the risk also exists with roots that
  go through a symlinked parent, NFS/SMB shares mounted twice, or Docker/Podman volumes. A root
  spelled through `link/..` is even worse: the kernel resolves `..` from the link's target while
  `abspath` simplifies it lexically, so the report names files that were never read (observed:
  a crash with `FileNotFoundError`). Overlapping roots without aliasing (`data` and
  `data/album`) are merged in the report, but the overlap is walked, hashed and counted twice.
  **Fixed in phase 1:** roots resolved with `os.path.realpath`; a root equal to or inside another
  one is scanned once (unless a mount point not entered separates them), a root that is the same
  directory as one already scanned (bind mount) is not scanned again, and a directory met twice
  inside the scan (a bind mount entered with `--cross-mounts`) is an `alias`, which makes its
  parents incomplete; two network or FUSE mounts with related sources get a `possible-alias` issue
  (partial analysis). Residual: with bind mounts the order of the roots matters (a directory that is
  the same as a root scanned *earlier* is an alias of it: give the outer root first).
- **A2 (P0) — An unreadable subdirectory silently vanishes from its parent's hash.** *[verified]*
  `P1 = {common.txt, secret/ (mode 000, holds unique data)}` and `P2 = {common.txt}`: only a
  warning `can't access P1/secret` is printed, and P1 and P2 are reported as duplicated
  directories. Deleting P1 destroys `secret/`. Root cause: `os.walk` skips directories it cannot
  list, `walk()` catches the resulting `KeyError` and ignores the child. An unreadable **root**
  is worse still: it is skipped without any warning and the run exits with status 0, as if it
  held nothing.
  **Fixed in phase 1:** an unreadable directory, root included, is `unreadable`: its parents are
  incomplete and the run is partial (exit status 3).
- **A3 (P1) — Symlinks are ignored in directory hashes.** *[verified]* `P1 = P2 + a symlink`:
  P1 and P2 are reported as duplicated; deleting P1 loses the link (a link, not file content,
  hence P1). Symlinks are neither hashed nor reported anywhere.
  **Fixed in phase 1:** a symlink is an entry of its directory, with its target as content.
- **A4 (P1) — Special files are hashed as empty files.** *[verified]* A FIFO and a UNIX socket
  get the MD5 of the empty string (`compute_files_hash` silently skips non-regular files), so a
  directory holding them is "identical" to one holding two empty files. Same for device files
  *[code]*.
  **Fixed in phase 1:** special files are entries with their type and `st_rdev`, never opened.
- **A5 (P1) — An empty directory and an empty file have the same hash.** *[verified]*
  `P1 = {x/}` vs `P2 = {x}` (plus identical files): reported as duplicated directories. Both
  hashes are `md5("")`, and the parent's hash mixes file and directory digests without a type
  tag. (The 2010 commit that separated `file_dict` and `dir_dict` only fixed the top level.)
  **Fixed in phase 1:** typed exact classes (2.3.3).
- **A6 (P1) — No domain separation between file and directory digests.** *[verified]* A
  directory holding a subdirectory `S/` (one empty file) is "identical" to a directory holding a
  text file whose content is `d41d8cd98f00b204e9800998ecf8427e`: a directory digest is the MD5 of
  the concatenated hex digests of its children, which any file with that exact content
  reproduces. Same with `P1 = {S/{g = "hello"}}` and `P2 = {F = md5hex("hello")}`: deleting P1
  loses `g`, whose content exists nowhere else. Contrived (a file must contain exactly a hex
  digest), but it shows that the Merkle encoding is ambiguous (no type, no framing).
  **Fixed in phase 1:** exact classes, no hash at the directory level (2.3.3).
- **A7 (P1) — MD5 collisions are accepted without any verification.** *[verified]* With the
  well-known Wang et al. (2004) pair of 128-byte messages, `A/data.bin` and `B/data.bin` differ
  but A and B are reported as duplicated directories. MD5 collisions are cheap to compute since
  2005 and colliding files circulate (security courses, test corpora, crafted PDF/JPEG pairs);
  nothing ever compares the bytes.
  **Fixed in phase 1:** SHA-256 (the byte comparison before acting comes with the actions, phase 6).
- **A8 (P1) — No consistency check while scanning a live tree.** *[code]* Size and mtime are
  read with `getmtime`/`getsize`, then the content is read later; a file modified in between, or
  while being hashed, gets a digest that matches neither state, and directory digests combine
  states taken at different instants (hours apart on a big volume). Nothing detects it (no
  re-`fstat` after hashing, no "changed during scan" status). *[verified, phase 0]* A file that
  vanishes between the `stat` calls and the read is silently hashed as an *empty* file
  (`compute_files_hash` checks `isfile` and reads nothing), hence a false duplicate of every
  empty file (`test_file_moved_before_read`).
  **Fixed in phase 1:** the I5 protocol for every file read, and every directory re-`lstat`'ed once
  its subtree is scanned ("changed" if its times moved). Residual: the coarse timestamps of Linux
  6.12 hide a change made within the clock tick of the `stat` (status of phase 1, 2.10).
- **A9 (P1, latent) — The cache validation is too weak for a dedup tool.** *[code]* A cached
  digest would be reused when `(path, mtime as float, size)` is unchanged. A file rewritten in
  place with the same size and a preserved mtime (tag editors with "preserve file times",
  `exiftool -P`, `touch -r`, `rsync -t`/`cp -p` over an existing file, ID3 tags rewritten inside
  their padding) would keep a stale digest and be reported as a duplicate of its former
  version. Latent only because the cache never hits (D1): fixing D1 naively makes it real.
  `ctime` (not settable by user space), `st_ino`, `st_dev` and nanosecond timestamps are needed.
  **Fixed in phase 2:** a digest of the catalog is reused only with the same volume, inode,
  size, `mtime_ns`, `ctime_ns` and hash, and if the file was not racy when read (I6).
- **A10 (P1) — "Duplicated directories" ignore names, without saying so.** *[verified]*
  `P1 = {IMG_0001.jpg, IMG_0002.jpg}` and `P2 = {birthday.jpg, holidays.jpg}` with the same
  contents are reported as duplicated, exactly like true copies. Content-only equality is a
  legitimate criterion, but the report must say whether names (and structure) match too:
  deleting P2 loses its file names and organization.
  **Fixed in phase 1:** every group says whether the names differ (layout classes, relation N).
- **A11 (P2) — Hard links are reported as duplicates.** *[verified]* Two hard links to the same
  inode form a "DUPLICATED FILE" group: deleting one frees nothing, and the report counts it as
  waste. Same at the directory level: a hard-linked copy of a tree (`cp -al`, rsnapshot-style
  backups) is reported as a "DUPLICATED DIRECTORY". Reflinked copies (`cp --reflink` on
  btrfs/XFS) have the same issue *[code]*.
  **Fixed in phase 1:** one member per inode, and directories whose non-empty files are the same
  inodes (same physical class) are one copy; both are listed in a hard links section, not as
  duplicates. Reflinked copies are still duplicates (shared extents: phase 7).
- **A12 (P1, for future actions) — Every copy is considered a safe copy.** *[code]* A copy in
  the Trash (`~/.local/share/Trash`), a cache, `/tmp`, or a snapshot directory (`.snapshots`,
  `.zfs`, Timeshift) is treated like any other. When pydfm proposes deletions, a copy in a
  volatile or excluded location must never be the one that is kept.

### B. Data integrity: hidden or missing information

- **B1 (P1) — Real duplicates are hidden by the redundancy filter.** *[verified]* Three
  causes (455 hidden groups in the random oracle):
  - *copies inside duplicated parents*: if P and Q are copies of each other and P holds
    internal duplicates (`f.txt == g.txt`, `sub1/ == sub2/`), the report only shows `P == Q`;
    the groups `{P/f, P/g, Q/f, Q/g}` and `{P/sub1, P/sub2, Q/sub1, Q/sub2}` are dropped because
    all their members' parents have the same hash. The internal duplicates of P are only
    revealed by a new scan after Q has been deleted (169 cases);
  - *a member that is a root*: with `R1 == R2` and a third root `R3` that is a copy of
    `R1/sub`, only `R1 == R2` is reported; `R3` appears nowhere, neither as a directory nor as a
    file duplicate, because the root's parent is skipped when testing "all parents are
    identical" (86 cases);
  - *cascades*: a false parent equality (A2–A5) makes the filter drop the groups below it, so
    every false positive also hides real information (200 cases).
  **Fixed in phase 1:** positions of 2.3.4, a root being a position of its own; the duplicates
  inside duplicated directories have their own section.
- **B2 (P1) — The report never says what was not analyzed.** *[verified]* Unreadable
  subdirectories only produce a warning on stderr, mixed with the report, and an unreadable root
  none at all; nothing tells the user that the results are partial, nor which duplicates may be
  wrong because of it (see A2).
  **Fixed in phase 1:** every issue is listed at the end of the report (and in the JSON), and the
  exit status is 3.
- **B3 (P2) — Groups are not collapsed.** *[verified]* Groups partly explained by duplicated
  parents are kept whole instead of being collapsed to one representative per duplicated parent
  (3,300 non-minimal groups in the random oracle). The docstring's EXAMPLE2 (`A/D == H/D`,
  `B/E == C/E`, D's files also in E) lists `{A/D/1, B/E/1, C/E/1, H/D/1}` where
  `{A/D/1, B/E/1}` + "2 more copies implied by duplicated parents" is enough. Note that the
  "AFTER" result expected by that docstring is wrong too: it would drop the information that D
  and E share files 1 and 2, which is real and belongs to the similar pair (D, E).
  **Fixed in phase 1:** one member per distinct position, the others counted as implied copies;
  EXAMPLE2 now reports `A == H`, `B == C`, `{A/D/1, B/E/1}` and `{A/D/2, B/E/2}` (2 implied copies
  each).
- **B4 (P1) — Similar directories are mostly missed.** *[code]* The likeness phase only
  considers directories that directly contain a remaining duplicated file, and compares their
  immediate children only (a child directory counts as one opaque digest): two directories
  holding the same pictures organized in different subfolders are not even compared. It counts entries,
  not bytes (a shared 4 GB video weighs as much as a shared 1 KB text file).
  **Fixed in phase 4:** `pydfm similar` compares the recursive contents of directories (multisets
  of file contents, names and organization ignored), weighted by bytes, with candidates from an
  inverted index and their pairs of ancestors (2.3.6), and `pydfm report` lists the directories
  whose contents all exist elsewhere, however scattered (2.3.5).

### C. Robustness: crashes that lose the whole run

A crash after hours of hashing loses everything: there is no checkpoint and no partial report.

- **C1 (P0) — Any unreadable file aborts the run.** *[verified]* One file with mode 000:
  `PermissionError` traceback, no report. Common on real volumes (files of other users, system
  files, lost+found, broken NTFS/exFAT permissions).
  **Fixed in phase 1:** recorded (`unreadable`), the scan goes on.
- **C2 (P0) — A file moved or deleted during the scan aborts the run.** *[verified]* A file
  renamed 0.6 s after the start: `FileNotFoundError` in `getmtime`. The window is large: the
  bottom-up walk lists a directory first and stats its files only after its whole subtree has
  been hashed. Any live tree (home directory, music library being indexed, thumbnails being
  generated) triggers it. Worse, a regular file replaced by a FIFO between the `isfile` check
  and `open` (`file_hash.py`) would block the scan forever *[code]*.
  **Fixed in phase 1:** recorded (`vanished` or `changed`); files are opened with `O_NONBLOCK` and
  checked with `fstat`, so that a FIFO is never waited for.
- **C3 (P0) — A symlink in a directory holding a duplicated file crashes the likeness phase.**
  *[verified]* `KeyError: 'P1/link_to_own1'`: `compute_directory_likeness` re-lists directories
  with `os.listdir`, which includes the symlinks that `walk()` skipped. Very common in real
  trees.
  **Fixed in phase 1:** the likeness phase is removed (similar directories: phase 4).
- **C4 (P0) — Same crash with an unreadable subdirectory** in such a directory *[verified]*
  (`KeyError: 'P1/secret'`), and with any entry created between the walk and the likeness phase
  *[code]* (time-of-check to time-of-use).
  **Fixed in phase 1:** same (likeness phase removed).
- **C5 (P0) — Non-UTF-8 file names crash the run.** *[verified]* A Latin-1 name such as
  `caf\xe9.txt`: with the cache (the default), `UnicodeEncodeError` in `dbm.dumb` as soon as the
  file is met; without the cache, the analysis completes but printing the report crashes when
  stdout's error handler is strict (e.g. `LANG=en_US.UTF-8`, the usual case on a desktop; it
  works under `C.UTF-8`). Probably the "bug on Latin* characters" of `TODO.md`.
  **Fixed in phase 1:** no cache any more, and the text report escapes undecodable bytes
  (`caf\xe9.txt`), stdout using `backslashreplace` as a last resort.
- **C6 (P1) — No interruption handling nor resumability.** *[code]* Ctrl-C or a crash loses all
  the hashing work; the cache that could mitigate it never hits (D1).
  **Fixed in phase 2:** the digests are committed to the catalog every 2 s and on Ctrl-C: the
  same command resumes (exit status 130 and a message on Ctrl-C). Residual: the walk restarts.
- **C7 (P1) — The walk crosses mount points.** *[code]* `os.walk` has no "one file system"
  mode: scanning a directory that contains mount points enters network shares, removable media,
  snapshots or pseudo-filesystems. Combined with A1, bind mounts make data appear twice.
  **Fixed in phase 1:** mount points below a root (from `/proc/self/mountinfo`, `st_dev` changes
  only without it) are recorded and not entered, unless `--cross-mounts`; their parents are
  incomplete (`rm -r` would cross them).
- **C8 (P2) — Runtime invariants are checked with `assert`.** *[code]*
  (`remove_redundant_entries`, `compute_directory_likeness`, `report`): they vanish under
  `python -O`, and otherwise crash the run instead of reporting the inconsistency.
  **Fixed in phase 1:** no `assert` left in `src/`.

### D. Hash cache (`dbm.dumb`)

**Removed in phase 1** with its options (`--db`, `--nodb`, `--printdb`, `--cleardb`): D1 and
D3–D7 are fixed by removal; the catalog of phase 2 replaces it (D1, D2 and A9 fixed there).

- **D1 (P1) — The cache never hits.** *[verified, measured]* Two runs on the same tree with
  the same database: every file is rehashed (30,007 hash computations out of 30,007 files on
  the second run). `dbm.dumb` returns `bytes`, which `walk()` compares with a `float` mtime and
  an `int` size: always different. The database is write-only and only slows the run down: +55 %
  on the first run and +75 % on the second, compared with `--nodb`.
  **Fixed in phase 2:** a rescan of an unchanged tree reads nothing (10⁵ files: 1.8 s instead
  of 5.5 s, warm cache).
- **D2 (P1) — A naive fix of D1 crashes and is unsafe.** *[code]* The cached digest would be
  `bytes`, then fed to `bytes(item, 'utf-8')` and sorted with `str` digests (`TypeError`); and
  the validation is too weak (A9). **Fixed in phase 2:** typed `STRICT` columns (digests as
  `BLOB`), strict validation (A9).
- **D3 (P2) — `--db PATH` is unusable.** *[verified]* It requires `PATH` to be an existing file
  (`os.path.isfile`), whereas `dbm.dumb` creates `PATH.dat`, `PATH.dir` and `PATH.bak`: the
  option fails unless the user first creates an empty file at `PATH`.
- **D4 (P2) — The cache is created by default in `~/.pydfm*`.** *[verified]* Not XDG-compliant
  (`$XDG_DATA_HOME/pydfm/` expected, see decision 6), created on every run unless `--nodb` (even by
  `--printdb`, which opens the database in create mode), never purged: entries of deleted or
  moved files stay forever (a moved file is rehashed: the key is the path). When `~` itself is
  scanned, pydfm writes inside the analyzed tree and scans its own changing files.
- **D5 (P2) — `--cleardb` is quadratic.** *[measured]* `dbm.dumb.__delitem__` rewrites the
  whole index file (`_commit()`) on every deletion, and `clear()` deletes keys one by one:
  0.3 s for 1,000 entries, 6 s for 5,000, 96 s for 20,000 (33 s through the CLI for the 10,062
  entries of a real scan), i.e. about 67 hours for 10⁶ entries (extrapolated), while deleting
  the three files is instant (the `TODO` in the code says so). The `.dat` file keeps its size.
- **D6 (P1) — `dbm.dumb` is not fit for millions of entries.** *[code, measured]* Python's
  documentation presents it as a slow last-resort backend; no locking (two concurrent runs
  corrupt it), not crash-safe, about 860 bytes on disk per entry (512-byte blocks in `.dat`,
  plus the `.dir` index and its `.bak` copy), the space of deleted values is never reclaimed
  (and `.dat` grows when a rewritten value needs more 512-byte blocks, which pydfm's short values
  never do), and the whole index is loaded in memory and parsed with `ast.literal_eval` at each
  opening.
- **D7 (P3) — Imprecise and fragile values.** *[verified]* The mtime is stored as a float
  (sub-microsecond precision lost, `st_mtime_ns` exists), values are space-separated strings,
  and `--printdb` prints raw `b'...'` reprs.

### E. Performance and scalability

Numbers from the benchmarks are in section 2.9.

- **E1 (P0) — The likeness phase is quadratic and makes large volumes impossible.**
  *[measured]* `itertools.combinations` over the k directories containing a duplicated file,
  with two `os.listdir` system calls per pair: a constant 64–69 µs and 126–130 bytes of RAM per
  pair (every pair is stored, even at 0 %). Measured: 364 s for a 10⁵-file tree (k = 3,337,
  5.6·10⁶ pairs) where all the other phases together take about 4 s. Extrapolated: k = 10⁴ (a 3·10⁵-file
  tree) takes about 55 min and 6.5 GB; k = 10⁵ about 92 h and 650 GB; a 10⁷-file volume
  (3–5·10¹⁰ pairs) weeks and several TB. In practice the tool never finishes at the target
  scale.
  **Fixed in phase 1** by removal (similar directories at scale: phase 4).
- **E2 (P1) — Every file is read and hashed in full, even when its size is unique.** *[code]*
  No size grouping, no partial (head/tail) hashing: 100 % of the volume is read, whereas a file
  whose size is unique cannot have a duplicate. On an HDD, reading 8 TB takes 11 hours at the
  very best (200 MB/s sequential), much more with millions of small files (seeks): about 35 h
  for 10⁷ files (model of 2.4.1).
  **Fixed in phase 3:** the I/O funnel (2.3.2) among all the snapshots of the catalog, and the
  three modes of decision 5; measured on a media-like tree, 17 % of the bytes read.
- **E3 (P1) — Single-threaded, no I/O strategy.** *[code, measured]* One file at a time, read
  then hashed serially: on this NVMe, cold, one thread reads 1.4 GB/s but reads + MD5 only
  0.56 GB/s, while 8 threads reach the device ceiling (3.7–4.4 GB/s); with ~200 KiB files, 16–32
  concurrent reads are needed (19–20k files/s, against about 580 files/s for one thread hashing
  MD5, a figure to recheck: see the caveat in 2.9).
  An HDD needs the opposite: one reader and reads ordered by physical position.
  **Fixed in phase 3:** device kinds from sysfs, reader *processes* per physical device (threads
  turned out slower than one with small files), one reader in FIEMAP order on a hard disk;
  not measured on the real disks yet (`benchmarks/calibrate.py`).
- **E4 (P3) — 4 KiB read chunks.** *[measured]* `DEFAULT_CHUNK_SIZE = 2**12`; measured impact
  only 3–5 % for MD5 (the hash algorithm is the cap, not the chunk size), but 1 MiB reads or
  `hashlib.file_digest` are free to adopt.
  **Fixed in phases 1 and 3:** 1 MiB reads (phase 1); `posix_fadvise` `SEQUENTIAL` for whole
  reads, `RANDOM` for heads and tails, `DONTNEED` after every read (phase 3).
- **E5 (P2) — Two full tree walks and redundant system calls.** *[measured]* `number_of_files`
  walks the whole tree once only to print a count (cheap when cached, a full extra traversal
  when cold), then `walk()` runs `islink`, `getmtime`, `getsize` and `isfile` per file: 6.35 µs
  per file warm, against 2.71 µs with `os.scandir` and a single `lstat`.
  **Fixed in phase 1:** one walk, `os.scandir` and one `lstat` (`fstatat`) per entry: 3.7 µs per
  entry with a warm cache (10⁵ files).
- **E6 (P2) — Memory-hungry data structures.** *[measured]* Every absolute path is stored as a
  `str` key (several times: `file_dict`, `dir_dict`, reversed lists, and a full copy
  `file_dir_dict` in the likeness phase), digests as 32-character `str`, and the report is
  built as one big string: 350–500 bytes per file with real path lengths, i.e. 3–5 GB for 10⁷
  files. That still fits in 32 GB; E1's pair dictionary is what explodes.
  **Fixed in phases 1 and 3:** parallel arrays and no path stored (phase 1); digests in one
  buffer, interning keys as bytes, arrays in the group finder (phase 3): 481 bytes per entry at
  the peak of the analysis of 10⁷ synthetic files (4.7 GiB).
- **E7 (P2) — Hard links are hashed once per link.** *[code]* No `(st_dev, st_ino)` memo.
  **Fixed in phase 1:** one read per inode.
- **E8 (P2) — No exclusion or filtering options.** *[code]* No minimum size, no exclusion
  patterns (`.git`, caches, Trash...), no "one file system": everything is read.
  **Fixed in phases 1 and 2:** one file system by default (phase 1); `scan --exclude PATTERN`
  (names, or absolute paths; never stat'ed, their directories incomplete), `report
  --min-size`, and both in the configuration file (phase 2). Comparing trees regardless of
  their generated files needs another notion, the ignored entries of 2.3.10 (phase 4b): an
  excluded entry is unknown, so that its directories are never duplicates.
- **E9 (P2) — Nothing is incremental.** *[code]* Each run starts from scratch (D1), although
  most of a personal archive does not change between two analyses.
  **Fixed in phase 2:** metadata rescans against the catalog; only new, changed and racy files
  are read (but every file is still read in full on its first scan: the funnel, phase 3).
- **E10 (P3) — The scan updates the atime of the analyzed files.** *[verified]* Under
  `relatime`, every file not read for 24 h gets its atime rewritten: up to 10⁷ inode writes for
  a read-only analysis. `O_NOATIME` (allowed on files the user owns) avoids it.
  **Fixed in phase 1:** files and directories are opened with `O_NOATIME` when allowed (the user's
  own, or as root).

### F. Report and usability

- **F1 (P2) — No sizes, no order.** *[verified]* Groups come in dictionary order, without file
  or directory sizes, number of files, nor wasted bytes: impossible to know where the space
  goes. The "N DUPLICATED DIRECTORIES/FILES" headers count groups, not items. *[verified, phase
  0]* The order is not even stable from one run to the next: the likeness pairs of equal value
  follow the iteration order of a `set` of paths, which depends on Python's string hash seed.
  **Fixed in phase 1:** size, number of copies (and of files), recoverable bytes per group and
  section, groups sorted by recoverable bytes; a deterministic order (entries by name).
- **F2 (P2) — Noise from empty files and directories.** *[verified]* All empty files form one
  group, all empty directories (or directories holding only empty items, e.g. `build/cache/`)
  are "duplicated directories", and they inflate likeness (four unrelated projects sharing an
  empty `.keep` and an empty `build/` are 50 % alike). (`TODO.md` already lists it.)
  **Fixed in phase 1:** empty items (only empty files and directories, recursively) are never
  groups, only counted (top-most ones) in a summary.
- **F3 (P2) — The likeness list is unbounded and noisy.** *[verified]* Threshold 0: every pair
  above 0 % is listed, including ancestor/descendant pairs (`test1/a` vs `test1/a/e`), with 17
  significant digits (`33.333333333333336%`).
  *Phase 1:* the likeness list is removed; its test holds trivially until phase 4 brings similar
  directories back.
  **Fixed in phase 4:** a threshold (`--min-similarity`, 50 % by default), a limit (`--limit`,
  50), percentages rounded down to integers, no pair of a directory and its descendant, nor of
  exact copies, nor inside a similar pair.
- **F4 (P2) — Ambiguous output.** *[verified]* Paths are printed raw: a name containing a
  newline (`b/x\nc`) reads as two paths. No machine-readable output (JSON, CSV, NUL-separated).
  **Fixed in phase 1:** paths escaped in the text report (`\n`, `\xNN`...), `--json` (CSV and
  NUL-separated lists: with the options of phase 2). *Phase 2:* not added (to be confirmed by
  the developer): JSON covers machine-readable output, and a NUL-separated list of duplicates
  would invite `xargs -0 rm` without the verifier of I8: it belongs to the plans of phase 6.
- **F5 (P2) — No progress information** during a run that can last hours, besides the initial
  file count. *[code]*
  **Fixed in phase 1:** live progress on stderr when it is a terminal: entries scanned, then files
  and bytes read, rate and ETA (updated per file).
- **F6 (P2) — Exit status not meaningful.** *[verified]* 0 whatever was found, 1 with a
  traceback on any I/O error: scripts cannot tell "duplicates found", "nothing found" and
  "partial analysis" apart.
  **Fixed in phase 1:** 0 nothing found, 1 duplicates found, 2 usage or internal error, 3 partial
  analysis (I9), 130 when interrupted.
- **F7 (P3) — Misleading or noisy messages.** *[verified]* `Using None database` with `--nodb`,
  `root directory ? <path>` warnings for every group at the roots, warnings interleaved with the
  report on the terminal.
  **Fixed in phase 1:** these messages are gone; the issues are in the report only.
- **F8 (P3) — Typos** ("analize", "dictionnary", "argmuents"...). *[code]*
  **Fixed in phase 1** (code rewritten).
- **F9 (P2) — No explanation of the results.** *[code]* For two "duplicated" directories, the
  user cannot see what matched (content only? names? structure?), and for similar directories
  which files are common and which are specific to each side.
  **Fixed in phase 4:** groups say whether the names differ (phase 1); `pydfm diff A B` lists
  what was renamed or moved, modified, only in A or only in B, with the bytes in common and the
  containment both ways; the redundant directories show where their copies are.

### G. CLI and GUI

- **G1 (P2) — Options of the database are broken** (D3, D5, D7), and the CLI lacks everything
  else a user needs at this scale: excludes, minimum size, one-file-system, number of jobs, hash
  choice, output format, likeness threshold. *[verified/code]*
  **Fixed in phase 2:** subcommands `scan`, `report`, `where`, `forget` with `--catalog`,
  `--config`, `--exclude`, `--cross-mounts`, `--rehash`, `--json`, `--min-size`. Left for their
  phases: number of jobs and device profile (3), hash choice (with the funnel, 3), likeness
  threshold (4).
- **G2 (P2) — The pipeline is copy-pasted** in `scripts/pydfm-nox`, `scripts/pydfm` and the
  `core.py` docstring instead of being one library function; the scripts are not entry points.
  *[code]* **Fixed in phase 0:** `pydfm.core.analyze()` runs the pipeline, the CLI calls it.
- **G3 (P3) — The Tk GUI is a placeholder.** *[code]* (Not runnable in the devcontainer: no
  `libtk8.6`.) The analysis runs in the GUI thread (frozen window), the report is printed on
  stdout instead of being shown, cancelling the directory dialog clears the entry
  (`askdirectory` returns `''`, not `None`), a non-directory raises a bare `Exception`, one
  root only, no cache, the entry widget is packed in the root window instead of the frame.
  **Fixed in phase 0:** removed (decision 11).
- **G4 (P3) — `misc/tools/check` is wrong.** *[verified]* It runs `sort | uniq` on `md5sum`
  lines that include the path, so UNIQ always equals TOTAL (`tests/data/test4`: 2 instead of 1).
  **Fixed in phase 0:** removed.

### H. Code, packaging and documentation

- **H1 (P2) — Legacy packaging.** *[verified]* `setup.py` only (no `pyproject.toml`), `scripts=`
  instead of entry points, classifiers for Python 3.0–3.4, `distutils` fallback (removed from
  Python 3.12). `pip install .` still works in a venv (legacy path). **Fixed in phase 0:**
  `pyproject.toml` (setuptools, `src/` layout, `pydfm` entry point).
- **H2 (P3) — Obsolete Debian packaging.** *[code]* `misc/debian/` uses debhelper 7 and
  `dh_pysupport` (removed from Debian long ago), installs `scripts/pydfm_nox` (wrong name) and
  depends on `python (>= 3.4)` (the Python 2 package name); `debian8-dist.sh` installs into
  `/usr/local/lib/python3.0/dist-packages`. **Fixed in phase 0:** removed, replaced by `debian/`
  (dh-python).
- **H3 (P2) — Documentation outdated or missing.** *[code]* README "Example usage: TODO", link to
  a non-existent API page, Windows 7 / Python 3.4 instructions, man page documenting `-h` and
  `-v` only, nothing explaining how the directory detection works (a `TODO.md` item).
- **H4 (P2) — Weak error model.** *[code]* `compute_files_hash` silently returns the digest of
  nothing for non-regular files (`# TODO: exception !!!`), errors are `warnings.warn` calls or
  uncaught exceptions, no logging.
  **Fixed in phase 1:** every problem is an `Issue` of the result and a status of its entry; no
  `warnings`, and no `logging` either so far (the result carries everything, printed by the CLI).
- **H5 (P3) — Module hygiene.** *[verified]* The three `pydfm.database` imports of `core.py`
  look unused to ruff (F401) but are used by `scripts/pydfm-nox` through `pydfm.core`
  (`dfm.get_default_db_path`, `dfm.print_db`, `dfm.clear_db`): `ruff --fix` would remove them
  and break the CLI. Also `dbm.dumb  # TODO` / `hashlib  # TODO` markers, 61 style issues with
  the ruff rule sets E, F, W, B, UP, SIM and PL (none critical), no type hints. **Fixed in phase
  0:** `core.py` no longer re-exports them (the CLI imports `pydfm.database`), no more `# TODO`
  markers, type hints checked by `mypy --strict`, pylint clean.
- **H6 (P3) — French docstrings and comments** in `core.py`, the rest being English.
  **Fixed in phase 1:** `core.py` rewritten in English.
- **H7 (P3) — Dead or misleading metadata.** *[code]* jdhp.org and readthedocs links,
  `Development Status :: 4 - Beta`, copyright years, `CHANGES.rst` stopped at 0.3. **Fixed in
  phase 0:** links point to GitHub, `Development Status :: 3 - Alpha`, copyright 2010-2026, a
  4.0 section in `CHANGES.rst`.
- **H8 (P2) — No configuration** (everything is a constant or a CLI flag), no notion of a scan
  as an object that can be saved, compared or resumed. *[code]*
  **Fixed in phase 2:** `$XDG_CONFIG_HOME/pydfm/config.toml` (catalog, excludes, cross mounts,
  minimum size); scans recorded in the catalog (`scan` table: roots, options, status, counts),
  resumable.
- **H9 (P2) — Legacy `TODO.md`.** Its items are integrated in this plan (empty files, strict
  identity with names, disjoint directories, unreadable files, GUI, docs, Debian package); it
  can be removed once the developer agrees. **Fixed in phase 0:** removed (decision 11); its
  last item, a 2010s web article listing duplicate finders, is superseded by the survey of this
  plan.

### T. Tests

- **T1 (P0) — The core logic has no test.** *[verified]* The 4 existing tests only check the
  four hash functions on three files. Nothing tests the walk, directory digests, grouping,
  redundancy filtering, likeness, the report, the cache or the CLI. **Fixed in phase 0**
  (`tests/`, see 2.2).
- **T2 (P1) — The hand-made trees `tests/data/test1`…`test6` are not used** by any test and have
  no recorded expected result. **Fixed in phase 0:** golden reports (`tests/test_golden.py`).
- **T3 (P0) — No regression or adversarial tests.** *[verified]* None of the defects above is
  covered. FIFOs, sockets, devices, permissions (other than the executable bit), hard links,
  empty directories, bind mounts and concurrent changes cannot be committed as fixtures and must
  be generated at test time (git can store symlinks and non-UTF-8 names, but generating them too
  keeps the fixtures readable). **Fixed in phase 0:** `tests/test_regressions.py`.
- **T4 (P2) — No property-based tests, no scale tests, no CI.** *[code]* **Fixed in phase 0:**
  Hypothesis properties against an oracle, `tests/test_scale.py`, GitHub Actions CI.

## 2. Improvements With the Current Stack (Python)

Guiding principles, in this order:

1. **Integrity before speed.** A "duplicate" claim must be exact, explainable and based on a
   complete view of what it covers; incomplete knowledge must never produce a positive claim.
2. **Separate facts, analysis and actions.** The scan records facts in a persistent catalog;
   the analysis is a set of pure functions over that catalog; actions (later) go through a
   plan, an independent verifier and a journal.
3. **Read as little as possible, in the best order for the device.** A file whose size is
   unique never needs to be read, and a small head + tail read eliminates most of the others:
   in the end, mostly the real duplicates are read in full.
4. **Persist everything.** Rescans are incremental, interrupted scans resume, and the reports
   and the user interface query the catalog instead of re-walking the disk.

### 2.1 Integrity (P0)

- **I1 — Identity and aliasing (fixes A1, A11, C7, E7).** Resolve every root with
  `os.path.realpath` and record `(st_dev, st_ino)` for every node. A directory inode met twice
  (symlinked or bind-mounted roots, overlapping roots) is scanned once and reported as an alias,
  never as a duplicate. Hard links of a file are grouped as "the same file" (no space to
  recover). Stay on the root's file system by default: mount points come from
  `/proc/self/mountinfo` (recorded, not entered unless asked), not from `st_dev` changes, since
  every btrfs subvolume has its own `st_dev` without being a mount point (skipped subvolumes
  are reported). Two network or FUSE mounts of the same share (CIFS, NFS, sshfs) have different
  `st_dev` values, so `(st_dev, st_ino)` cannot see that they alias: compare the mount sources
  (server, share, subpath) in `mountinfo`, and warn when aliasing cannot be excluded.
- **I2 — Complete or poisoned (fixes A2, A3, A4, B2).** Every entry is recorded with its type
  (regular file, directory, symlink with its target, FIFO/socket/device) and its status (ok,
  unreadable, vanished, changed during scan, excluded). A directory whose subtree is not fully
  known is *incomplete*: it is never reported as a duplicate of anything; at most "identical on
  their readable part", in a separate section. The report lists all errors, and the exit status
  says when the analysis is partial. One exception (2.3.10, phase 4b): the entries that the user
  declares irrelevant (ignored entries) poison nothing.
- **I3 — Typed, exact directory identities (fixes A5, A6, A10).** A directory is identified by
  the sorted list of its children's *typed* records (type tag and content class; target for
  symlinks; type for special files): exact canonical ids in memory (2.3.3), and, when a digest
  must be persisted, a domain-separated, length-prefixed encoding with a child count. Compute
  two identities: a **content identity** (names ignored, the current semantics) and a **layout
  identity** (names included), so that the report can say "identical copies" or "same
  contents, different names/organization". Never combine child digests with XOR or sums
  (rmlint had to fix an XOR cancellation issue in its directory mode in 2.11.0, 2026-11:
  https://github.com/sahib/rmlint/releases/tag/v2.11.0).
- **I4 — Strong content identity and verification (fixes A7).** Replace MD5 by SHA-256 by default
  (decision 13): standard library, hardware-accelerated on current x86 CPUs (2.1 GB/s per core
  here, faster than the disks once spread over a few threads), robust to deliberately colliding
  files, and interoperable with `sha256sum` and published checksums (BLAKE3 is not packaged in
  Debian 13). The algorithm is configurable and recorded in the catalog: xxh3-128
  (`python3-xxhash`) is an option for CPUs without SHA acceleration, and is used in every case
  for the head + tail prefilter. Never a 64-bit hash as a content identity. Before any
  destructive action, compare the bytes (or let the kernel
  do it with `FIDEDUPERANGE`), as jdupes and fdupes do by default; a `--paranoid` mode can
  byte-compare during the analysis too.
- **I5 — Consistent reads of a live tree (fixes A8, C2).** `lstat` → `open(O_RDONLY |
  O_NOFOLLOW | O_NONBLOCK | O_NOATIME)` (`O_NONBLOCK` is harmless on regular files and prevents
  hanging on an entry replaced by a FIFO) → `fstat` (must report a regular file matching the
  `lstat`: same inode, size, `mtime_ns`, `ctime_ns`) → read and hash → `fstat` again. Any
  difference marks the file "changed during scan" (rehashed later, or reported as such), never
  silently hashed. A vanished entry is recorded, not fatal.
- **I6 — Strict cache validation (fixes A9, D1, D2).** Key the cached digests by inode where
  inode numbers are stable: `(file system UUID, st_ino)` on ext4 or XFS (survives renames and
  moves, like fclones), `(file system UUID, subvolume id, st_ino)` on btrfs (subvolumes and
  snapshots share the file-system UUID and reuse inode numbers: without the subvolume, a live
  file and its snapshot would look like hard links of each other), and fall back to
  `(volume, relative path)` where inode numbers are synthesized at mount time (vfat, exFAT,
  many FUSE and network file systems). Validate with size,
  `mtime_ns` and `ctime_ns` (like fdupes; `ctime` cannot be set from user space) plus the hash
  algorithm and the partial-hash parameters; apply git's "racy timestamp" rule (an entry
  modified within the timestamp granularity of the scan time is rehashed next time). A cached
  digest is never enough for a destructive action.
  **Done in phase 2**, with one finding: Linux (ext4, XFS, btrfs, overlayfs) updates the
  `ctime` of a renamed file, so that with the `ctime` validation (decision 5) a moved or
  renamed file is read again whatever the key; keying by inode still saves the reads of the
  files of a moved *directory*, which keep their inode and `ctime` (fclones survives file
  moves because it does not check the `ctime`). btrfs is keyed by path for now.
- **I7 — The analysis never writes to the analyzed volumes (fixes E10, D4).** `O_NOATIME`
  when allowed (files owned by the user), no extended attributes written into the scanned trees
  (unlike rmlint's `--xattr` cache), the catalog in `$XDG_DATA_HOME/pydfm/` (data, not cache:
  decision 6; or a path given by the user), and the catalog with its WAL and temporary files always excluded from the scan
  (they lie inside `~` when the home directory is analyzed).
- **I8 — Safe actions, later (fixes A12).** pydfm only reports until this exists. Then:
  *plan* (rules chosen by the user) → *independent verifier* (every content keeps at least one
  copy outside the deleted set, on a readable, non-volatile and non-excluded location: not the
  Trash, a cache, `/tmp` or a snapshot) → *apply* with a journal (undo log) and a re-`stat` and
  byte comparison of each victim against its surviving copy right before acting. Prefer
  reversible or space-sharing actions: move to the freedesktop Trash or to a quarantine
  directory, reflink deduplication with `FIDEDUPERANGE` on btrfs/XFS (the kernel compares the
  data itself), hard links on explicit request (they change the semantics of later edits).
  Roots get roles: *reference* (never modified) or *candidate*. Dry run by default. Atomic
  units (version-control directories..., 2.3.10) are never acted upon partially.
- **I9 — Robust runs (fixes C1, C6, C8, F6, H4).** Every per-entry error is recorded and the
  scan continues; once the catalog exists (phase 2), progress is checkpointed into it, so Ctrl-C
  or a crash loses at most a few seconds of work; no `assert` for runtime checks; `logging`
  instead of `warnings`; meaningful exit statuses (e.g. 0 = nothing found, 1 = duplicates found,
  2 = usage or internal error, 3 = partial analysis), with a top-level handler so that a crash
  can never read as "duplicates found" (1 is Python's status for an uncaught exception).

### 2.2 Tests and Engineering Base (P0, the very first step)

- **Regression tests first.** Turn every scenario of the appendix into a `pytest` test built
  in `tmp_path` (marked `xfail` until fixed); trees are generated at test time (T3). Bind mounts
  need a user namespace (`unshare -Urm`): run those tests in a subprocess and skip them when
  unavailable. Races are tested deterministically through injection points (a hook between
  `lstat` and `open`), not with timing.
- **Oracle and properties.** A brute-force reference implementation for small trees (compare
  every pair of directories by full recursive content) and property-based tests (`hypothesis`)
  on random trees: equal identities if and only if equal canonical trees, maximal groups are
  maximal and complete, containment figures are exact, no item is ever reported as a duplicate
  of itself or of an alias.
- **Golden reports** for `tests/data/test1`…`test6`, the MD5 collision pair (must not be
  reported as duplicates any more) and a few synthetic scale tests (10⁵ synthetic entries in
  memory) that fail on accidental quadratic behavior.
- **Modernization, aligned with the other apps of `apps/`, and a standalone project.** pydfm
  must remain editable on its own, outside this meta repository:
  - `pyproject.toml` (setuptools or hatchling, both packaged in Debian 13), a `src/` layout,
    a `pydfm` console entry point with subcommands (decision 11), the business core as an
    independent library without UI dependencies, exposing one `scan()` / `analyze()` API
    instead of the copy-pasted pipeline (decision 9);
  - Python ≥ 3.13 (decision 10), type hints everywhere checked by `mypy`, formatting with
    `black` and `isort`, linting with `pylint`, tests with `pytest`, `pytest-cov` and
    `hypothesis`: all packaged in Debian 13 (`ruff`, used by the other apps, is not: it would
    come from PyPI, excluded by decision 8; careful anyway with automatic import removal, see H5);
  - a `justfile` with the same recipe names as the other apps where they apply (`lint`,
    `mypy`, `test`, `coverage`...);
  - its own `.devcontainer/` built on `debian:trixie` with the system `python3` (3.13) and the
    `python3-*` dependencies from apt, so that the development environment *is* the target
    environment (unlike the other apps, based on `python:3.14-slim`), plus the reference
    duplicate finders for the benchmarks;
  - `CLAUDE.md` (and `AGENTS.md` for Codex) and `.claude/skills/` like the other apps (`run`,
    `git-commit-message`, `session-review`), written for that standalone devcontainer;
  - CI on GitHub Actions (the repository is on GitHub), in a `debian:trixie` container with
    apt packages only, so that the tests run against Debian 13's versions of the
    dependencies (GitHub has no Debian runners; Ubuntu 24.04 runners restrict unprivileged
    user namespaces through AppArmor, so the bind-mount tests need
    `sysctl kernel.apparmor_restrict_unprivileged_userns=0` in the job, or they stay
    skipped);
  - packaging as a `.deb` with `dh-python` and `pybuild-plugin-pyproject` (decision 8: one of
    the two installation paths for users, 2.8), replacing the obsolete `misc/debian/` and
    `debian8-dist.sh`; `misc/tools/check` removed (or fixed, G4); the Tk GUI removed once the
    CLI replaces it.

**Status of phase 0 (done, 2026-11-29).**

- *Tests* (`tests/`, 80 tests, about 20 s): one regression test per verified defect and per
  scenario of the appendix, asserting the correct behavior and marked `xfail(strict=True)`
  with the defect id (37); a brute-force oracle (`tests/oracle.py`: content classes of 2.3.1,
  collapsed positions of 2.3.4, containment of 2.3.5) with Hypothesis properties on random
  trees: soundness of the claims and "identity iff same contents" hold on plain trees and are
  `xfail` on any tree (special files, symlinks, empty and unreadable directories, aliased
  roots), completeness (B1), collapsing (B3) and containment (phase 4) are `xfail`, each with
  an explicit `@example` so that the strict marker is deterministic; golden reports of
  `tests/data/test1`…`test6` (checked identical to the output of 3.0.dev3); scale tests (10⁵
  synthetic entries in memory; E1 and D5 under time limits, `xfail`). Expectations go through
  `tests/support.py` (`Result`: claimed groups, errors, labels, sizes), never through the
  report text, so that phase 1 only adapts `run_analysis()` and the injection points
  (`before_stat`, `before_read`, `record_content_reads`: monkeypatches, to become real hooks
  with I5). The bind-mount test runs in `unshare -Urm` and is skipped when unavailable.
- *Modernization:* `src/` layout, `pyproject.toml`, `pydfm` entry point (`python3 -m pydfm`
  too), `analyze()`/`report()` library API, version `4.0.dev0`, type hints (`mypy --strict` on
  `src` and `tests`; mypy flags the D1/D2 comparison, kept with `type: ignore` until phase 1),
  black/isort (line length 100), pylint, `justfile`, `.devcontainer/` (`debian:trixie`),
  `CLAUDE.md` (+ `AGENTS.md` link), `.claude/skills/` (`run`, `git-commit-message`,
  `session-review`), CI, `debian/` (`4.0~dev0`, native; the tests run during the build,
  without the scale tests). The output of the CLI is unchanged, byte for byte, apart from the
  program name in the usage and version messages.
- *Deviations:* the `pydfm` command keeps the options of `pydfm-nox` for now: subcommands come
  with the rewritten CLI (phases 1–2). The Tk GUI is already removed (decision 11; it was a
  copy of the pipeline and the `pydfm` name now belongs to the CLI). The French docstrings stay
  until phase 1 (H6).
- *Not verified here:* the devcontainer image and the CI workflow (no Podman nor Docker in the
  meta-repo devcontainer); the tests with Python 3.14 (Hypothesis is not installed for it
  there: the CI's `debian:testing` job covers it).

### 2.3 Detection Algorithm (P1)

The algorithms of 2.3.1–2.3.7 were validated by an in-memory prototype (numpy + Python loops over
directories only, single thread) on synthetic trees with realistic shapes (heavy-tailed
fan-outs, log-normal sizes, copied subtrees, near-duplicates, scattered copies, hard links,
empty items, symlinks, FIFOs, unreadable entries): **10⁷ files (12·10⁶ entries) analyzed in
17 s with a 2.45 GB peak**, the whole pipeline (classes, top-most groups, redundancy,
similarity). It was checked against a brute-force oracle on 6,000 random trees written to disk,
with 0 mismatches, and mutation testing showed that the oracle catches typical bugs (untyped
keys, missing collapse, missing poisoning). Reading the files is the only real cost.

#### 2.3.1 Model

| Node | Identity | What equality compares |
|---|---|---|
| Directory | `(st_dev, st_ino)` | Multiset of the typed keys of its children (recursively) |
| Regular file | `(st_dev, st_ino)` (hard links share it) | Bytes (content class) |
| Symlink | path | Target bytes (`readlink`), never followed |
| FIFO, socket, device | path | Type (and `rdev`), never opened |
| Incomplete entry | — | Unknown: unique, equal to nothing |

An *incomplete* entry is a directory that cannot be listed, a file whose content is needed but
unreadable, or an entry that changed or vanished during the scan (an unreadable file whose size
is unique is not incomplete: its class is known without reading it). Three levels of directory
equality are distinguished:

- **C (same contents):** a one-to-one matching of children preserving kind and class,
  recursively. Deleting one of two C-identical directories loses no content: this is the
  relation that matters for cleanup;
- **N (same contents and names):** the "strictly identical" of `TODO.md`;
- **M (same metadata too):** modes, owners, times, xattrs; on demand only (backup checks).

The report shows C-groups, each labelled "identical including names" or "same contents, k
entries named differently" (both are computed in the same pass, 2.45 s at 12·10⁶ entries).

#### 2.3.2 Exact Content Classes With Minimal Reads (the I/O funnel)

For each inode (one representative path per inode):

1. **Size groups.** A size seen only once gets a unique class without any read; size 0 is one
   "empty" class.
2. **Head + tail hash** (e.g. 4 KiB + 4 KiB) for shared sizes; files of at most 8 KiB are read
   entirely here and hashed with the full, cryptographic hash, which counts as step 3 for them
   (never merge on a prefilter hash).
3. **Full hash** (SHA-256, I4) of the groups that survive.
4. **Byte-by-byte comparison** (or `FIDEDUPERANGE`) just before acting, after re-checking size,
   `mtime_ns`, `ctime_ns` and inode.

Steps 1 and 2 only *split* groups (different sizes or partial hashes imply different bytes);
only step 3 *merges*, so the only residual risk is a collision of the full hash (negligible by
chance with a 256-bit cryptographic hash, trivial on purpose with MD5 or any non-cryptographic
hash), and step 4 removes it. Partial hashes are never enough alone: a corrupted copy (a bad
block in the middle, a preallocated and partially downloaded file from a multi-segment or
BitTorrent download) has the same size, head and tail.
An unreadable file in a shared-size group gets a unique "unknown" class.

**How much is read.** Monte-Carlo simulation of photo/music/PDF-like collections (log-normal
sizes per category; head + tail assumed to separate distinct media of equal size, which EXIF,
ID3 tags and PDF trailer IDs make true):

| Collection | Files | Redundant paths | Unique sizes | Full reads (% of bytes) | Size grouping alone would read |
|---|---|---|---|---|---|
| media, 4 MB mean | 10⁶ | 10 % | 66 % | 17.9 % | 23.1 % |
| media, 4 MB mean | 10⁷ | 10 % | 31 % | 17.9 % | 54.1 % |
| 8 TB / 10⁷ files (0.8 MB mean: 65 % small files, PDFs, photos, music) | 10⁷ | 10 % | 14 % | 17.8 % | 43.7 % |
| same | 10⁷ | 30 % | 10 % | 48.5 % | 62.2 % |

So the full reads are roughly the bytes of the real duplicates, plus about 0.8 % of the volume
for the head + tail pass (8 KiB × 8.6·10⁶ files = 61 GB in the 8 TB case). **At 10⁷ files,
size alone is no longer selective** (most sizes are shared): the head + tail step is essential.
It must be adaptive: below a device-dependent size, reading the whole file is cheaper than two
partial reads (2.4.1). A **metadata-only preview** (groups by size and name,
no read, minutes) is valuable on an HDD, clearly labelled "unverified", each group being
verifiable on demand.

#### 2.3.3 Exact Directory Classes (AHU naming)

Each child becomes a typed integer key (`tag << 56 | id`, tags: regular file, symlink, special
file, directory); the sorted key sequence of a directory is looked up in a dictionary that
gives its class. This is the Aho-Hopcroft-Ullman canonical naming of unordered trees: exact
given the file classes (no additional hash at the directory level, so no new collision risk),
linear after sorting, and a file can never be confused with a directory (an empty directory is
a directory key, distinct from the empty file). An incomplete directory gets a fresh unique
id: every ancestor becomes unique automatically, and a propagated `incomplete_subtree` flag
feeds the report. The same pass over (name, N-key) pairs, using the children's N classes
recursively, gives the N classes.

Persistent digests are only needed to compare across runs or machines: then use a
domain-separated cryptographic hash, `H("pydfm-dir-v1" ‖ u64 count ‖ sorted records)` with a
record = `tag ‖ u64 size ‖ 32-byte digest` (random bytes for incomplete entries). Such digests
need the full hash of *every* file, including those whose size is unique within one scan: they
belong to the "complete hash inventory" mode (decisions 5 and 6). Otherwise, directory
classes depend on the whole scan (which sizes are shared), so they are recomputed at each
analysis (seconds), never persisted; only per-file facts are.

#### 2.3.4 Top-Most Duplicate Groups (replaces `remove_redundant_entries`)

The *position* of a member m of class c is `(class(parent(m)), rank of m among its class-c
siblings)`; a root has a unique position. Members inside copies of a duplicated parent share
their position, so they collapse into one. The collapsed size of a class is exactly

    collapsed(c) = Σ over distinct parent classes p of cnt(c, p) / m(p)   (+1 per root member)

where `cnt(c, p)` counts the class-c children of class-p directories and `m(p)` is the number
of class-p directories (the division is exact: a free consistency check). **Report c if and
only if `collapsed(c) ≥ 2`**, showing one representative per distinct position (for each
parent class p, the class-c children of the class-p directory with the smallest DFS time,
which stays consistent from top to bottom) and "+k copies implied by duplicated parents".
Every equal pair is then either shown or implied by a shown ancestor pair, and no
shown group is entirely implied by its ancestors (by induction on depth). Cost O(N). This fixes
B1 and B3; EXAMPLE2 then shows `D/1 == E/1`, under the similar pair (D, E). On the 10⁷-file
synthetic tree: 1.79·10⁶ raw file groups become 1.14·10⁶ reported groups and 21,375 raw
directory groups become 14,726, where the current rule would hide 6,101 legitimate groups and
show 67,602 non-collapsed ones. Empty items go to a summary section; hard links, and
directories whose files are all hard links of each other (`cp -al`, rsnapshot), to an "already
deduplicated" section.

#### 2.3.5 What Would Deleting a Directory Lose? (containment)

The classes considered are all the typed leaf classes: regular files (empty ones included),
symlinks, special files and empty directories, so that no kind of entry silently disappears
(A3). For each class c, let L(c) be the lowest common ancestor of the directories holding its
copies (the LCA of the copies with the smallest and largest preorder DFS times; several roots
hang under a virtual super-root). All copies of c are inside D exactly when D contains L(c),
so one bottom-up count gives, for every directory D:

    lost_contents(D) = number of classes c with L(c) in subtree(D)
    lost_bytes(D)    = Σ size(c) over those classes
    fully_redundant(D) ⟺ lost_contents(D) = 0 ∧ entries(D) > 0 ∧ ¬incomplete(D)

Copies in volatile or excluded places (Trash, caches, snapshots: A12) do not count as copies
here. Cost O(N·depth), or O(N) with an LCA structure (3.4 s at 12·10⁶ entries). This answers the
question no existing tool answers well ("is everything in this directory also somewhere
else?"): on the 10⁷-file synthetic tree, 22,208 top-most directories are fully redundant but
**only 11,385 of them are exact copies** of another directory; the others (subsets, scattered
copies) are invisible to an exact-duplicate report. Directories at least 95 % redundant are
reported with the list of their few unique files. **Trap:** redundancy is evaluated one
directory at a time: if D1 and D2 are copies, both are fully redundant, but deleting both loses
everything. The report shows the witnesses ("redundant thanks to X, Y"), and any multiple
deletion goes through the planner (2.3.7), which updates the copy counts after each choice.
Ignored entries are no contents and no copies, and an atomic unit is one content (2.3.10,
phase 4b).

#### 2.3.6 Similar Directories at Scale

Replaces `compute_directory_likeness` (fixes B4, C3, C4, E1, F3).

- **Candidates from an inverted index** over the immediate children: child key → directories
  containing it (files by class, subdirectories by directory class), weighted by bytes; a key
  present in `df` directories yields `df(df−1)/2` pair updates. Pairs already in the same class
  and ancestor/descendant pairs are excluded (an O(1) test on DFS intervals). Scores:
  byte-weighted Jaccard = shared / (|A| + |B| − shared), and containment both ways.
- **Pruning** of the quadratic danger: ignore items under 64 KiB and keys present in more than
  64 directories (icons, `Thumbs.db`, empty files) for candidate generation. At 12·10⁶
  entries: 1.6·10⁶ pair updates, 4.03·10⁵ candidate pairs, 12,234 with a Jaccard ≥ 0.5, in
  2.8 s.
- **Exact recursive similarity on demand.** With files sorted by the DFS time of their parent,
  the whole content of any directory is one contiguous slice, so the exact recursive similarity
  of a pair costs O(|A| + |B|) without precomputation (checked against brute force on 10,514
  pairs). Apply it to the top candidates and to their ancestor pairs.
- **Larger scales or lower thresholds:** prefix filtering (for a Jaccard ≥ t, index only the
  first `|A| − ⌈t·|A|⌉ + 1` items of each directory, sorted by global rarity), or MinHash/LSH
  over recursive contents (signatures merge bottom-up by element-wise minimum, O((N + D)·k));
  `datasketch` offers MinHash LSH and LSH Ensemble (containment). Not needed at the target
  scale: exact methods fit in RAM.
- **What to show:** the top N by recoverable or shared bytes, each with a drill-down diff (only
  in A, only in B, identical, renamed = same content and different name, modified = same name
  and different content).
- For comparison, on the same synthetic trees, the current all-pairs approach would compute
  2.9·10⁸ pairs (about 37 GB at 126–130 bytes per pair) at 10⁶ files and 3·10¹⁰ pairs (about
  3.8 TB, weeks of `listdir` calls) at 10⁷.

#### 2.3.7 Cleanup Planning

Candidates J = the top-most fully redundant directories (none contains another); C' = the
content classes with no copy outside the candidates (copies in volatile or excluded places do
not count); `S_c` = the candidates holding class c; `B_j` = bytes freed by deleting j, counted
per inode (a file with hard links outside j frees nothing):

    max Σ_j B_j·x_j   subject to   Σ_{j ∈ S_c} x_j ≤ |S_c| − 1  for every c in C',
                                   x_j = 0 for protected candidates (user rules),  x ∈ {0, 1}

This is a minimum-weight hitting set (NP-hard in general; a weighted vertex cover when every
content has exactly two copies), extensible to file-level deletions (keep variables `y_f ≤ 1 −
x_j` for the ancestors j of f, `Σ_{f ∈ c} y_f ≥ 1`), penalties for scattered deletions and
preferences ("rather delete under `/backup`"). It decomposes into the connected components of
the bipartite graph candidates ↔ classes (union-find). Measured, with greedy = "by decreasing
bytes, delete a candidate if every class still keeps a copy":

| Instance | Greedy | Exact or best solver |
|---|---|---|
| synthetic tree, 10⁶ files (2,099 candidates, 549 components) | 0.01 s, 0.10 % below optimum | HiGHS per component: 0.5 s, all optimal |
| synthetic tree, 10⁷ files (22,208 candidates, 6,458 components, largest 10,771) | 0.1 s, 0.24 % below optimum | HiGHS: 11.7 s in total, all optimal |
| dense "backup sprawl", 100 folders / 5,000 contents | 6.8 % below optimum | CP-SAT optimal in 1 s, HiGHS in 3 s |
| dense sprawl, 1,000 folders / 50,000 contents | 10.6 % below CP-SAT's solution | HiGHS never improved on greedy in 120 s |

Recommendation: user rules (reference roots, keep paths, never keep a copy in a volatile place)
and an explainable greedy plan by default; an optional "optimize" action running a MILP solver
per component, with a time limit, the greedy solution as a starting point and the reported gap.
OR-Tools CP-SAT performed best on this pure 0/1 problem but is not packaged in Debian 13
(decision 8); the candidates are thus HiGHS (`python3-highspy`, which accepts a starting
solution, or `scipy.optimize.milp`) and COIN-OR CBC (`python3-pulp` + `coinor-cbc`), to be
compared on the dense-sprawl instances in phase 6 (CBC was not tested; published MILP
benchmarks rank it behind HiGHS). Whatever produced the plan, **the
independent verifier of I8 is authoritative**, and a plan is never applied automatically.
Atomic units enter the model as single contents and are never candidates; cleaning plans of
ignored entries need no solver (2.3.10).

#### 2.3.8 Near-Duplicate Media (P3, optional, never a deletion criterion)

Stored as separate derived hashes in the catalog, shown for review only: pictures with
perceptual hashes (a dHash or pHash written with `python3-pil` and `python3-numpy`, since
`imagehash` and Meta's PDQ are not packaged in Debian 13, decision 8) searched in Hamming space
with a BK-tree or multi-index hashing; music with the MD5 of the decoded audio stored in FLAC's STREAMINFO block
(RFC 9639; nearly free to read), a payload hash that skips ID3/APE tags (`mutagen` gives the
offsets), and Chromaprint fingerprints (`fpcalc`, `pyacoustid`, both packaged in Debian 13);
PDF by normalizing the trailer `/ID` and dates before hashing, or by comparing extracted text.
This matters for re-tagged music collections, where the byte-exact hash misses obvious
duplicates.

#### 2.3.9 Graph Theory and Solvers: an Honest Assessment

- Exact detection is hashing, sorting and one bottom-up pass (AHU naming), plus DFS intervals,
  lowest common ancestors, union-find and inverted indexes: this is already optimal, since the
  bytes must be read to prove equality anyway. No graph algorithm or solver can do better here.
- Tree edit distance is not an option: it is NP-complete for unordered trees and far too costly
  at 10⁶ nodes even for ordered ones. Set-based similarities over content classes (2.3.6) are
  the practical substitute, as in code-clone detection.
- Graph tools are useful as *structure*: connected components to decompose planning, clusters
  of similar directories, the DAG of identical subtrees (hash-consing) for visualization.
- Solvers (CoinOR CBC, HiGHS, CP-SAT) are only useful for cleanup planning. On tree-shaped
  duplication (whole backup copies, the common case), they prove optimality even for components
  of 10⁴ candidates, but greedy is already within 0.3 % of the optimum. They pay off on dense,
  overlapping backup sprawl, where greedy is 7–28 % below the best solution; there, optimality
  is only proven quickly up to a few hundred candidates, and beyond that CP-SAT still improves
  on greedy (10.6 % at 1,000 folders) without a proof. None of the surveyed duplicate finders
  uses a solver: they all use rules.

#### 2.3.10 Ignored Entries, Atomic Units and Cleaning (decided on 2026-11-30)

Three proposals of the developer (2026-11-30), challenged and specified here, then adopted by
the developer the same day with the answers proposed (the decisions at the end, and decision
14 of section 4); the analysis and its interfaces are implemented, `CACHEDIR.TAG` included
(steps 4b.1 to 4b.4, statuses at the end), and the actions come with phase 6. Two cases
motivate them, both checked on scratch trees (2026-11-30):

- **Generated files.** Two copies of one Python project, one of them also holding
  `__pycache__/`, `.mypy_cache/` and `.pytest_cache/`, are not duplicated directories, whereas
  the developer wants them reported as identical. `--exclude` does not help: an excluded entry
  is unknown (I2), so its directory is incomplete and never a duplicate (the report says so).
- **Version-control directories.** Two clones of one repository made a second apart
  (`git clone --no-local`, twice) have identical working trees and packs, but their
  `.git/index` and reflogs (`.git/logs/`) differ, and later fetches add packs of their own: two
  clones are never byte-identical, rightly so (one may hold unpushed commits, stashes, local
  branches). Yet today's report lists `c1/.git/objects` and `c2/.git/objects`, `.git/hooks`,
  `.git/refs` as duplicated directories, and even `c1/.git/logs/refs/heads` and
  `c1/.git/logs/refs/remotes/origin` inside one repository: exact claims, but deleting any of
  them (phase 6) would corrupt a repository.

Hence two new notions besides the excluded entries, both distinct from the volatile places of
A12 (Trash, caches, `/tmp`, snapshots: compared and reported, but never the copy kept):

| | Excluded (phase 2) | Ignored (new) | Atomic unit (new) |
|---|---|---|---|
| Walked; files read | no; no | yes; no | yes; yes |
| Compared | no: unknown | no: as if deleted | yes, as one content |
| Its files count as copies of files elsewhere | no | never | yes |
| Makes its directories incomplete | yes | no | only if incomplete itself |
| Reported | listed as excluded | totals per rule | as a whole; inside it, only copies of files outside |
| Acted upon (phase 6) | never | with its ancestors, or by a cleaning plan | only whole, an identical unit surviving |

**Patterns.** Both new lists use the syntax of `exclude`: `fnmatch` wildcards, a pattern
without `/` matching the name of any entry, one with a `/` its absolute path (`~` expanded; `*`
matches `/` too, so that `*/docs/_build/` matches that directory in every copy of a project);
plus, for the three lists, a trailing `/` restricting a pattern to directories (`build/` must
not match a script named `build`; `exclude` currently reads `build/` as the path `$PWD/build`).
Shell wildcards rather than the regular expressions first suggested: they are the syntax of
`exclude` and `.gitignore`, and match whole names (an unanchored `\.pyc` also matches
`x.pyc.orig`, and `.git` matches `.github` and `digit`). A root is never ignored (as for
`exclude`), but is a unit when its name matches. Each distinct name is matched once (names
repeat: `__init__.py`, `IMG_0001.JPG`), and paths only when there are path patterns.

**Configuration and command line.** A new table of the configuration file:

    [rules]
    ignore = ["__pycache__/", "*.py[co]", ".mypy_cache/", ".pytest_cache/", ".ruff_cache/"]
    ignore_cache_tags = false        # true: directories with a valid CACHEDIR.TAG are ignored
    atomic = ["*.photoslibrary/"]    # added to the built-in *.git, .hg, .svn and .bzr

`--ignore PATTERN` adds a rule and `--no-ignore` drops them all (the configuration's too), on
`scan`, `report`, `similar`, `diff`, `where` and `tui`; `--atomic PATTERN` adds a unit rule
(and, since step 4b.4, `--ignore-cache-tags` sets `ignore_cache_tags`).
Nothing is ignored by default: the exact analysis stays the default (priority #1), and the
README and the man page give a recommended list (the Python caches above; OS litter:
`.DS_Store`, `Thumbs.db`, `desktop.ini`, `.directory`). Every report, text and JSON, states
the rules in effect.

**Ignored entries.**
- *Definition.* An entry is ignored when it matches an ignore rule or lies below one that does
  (never inside a unit: the rules do not apply there), or when it is a directory holding
  entries, all of them ignored (a package directory left with its `__pycache__/` alone after a
  branch switch, a folder left with its `Thumbs.db` alone). A directory empty in the first
  place stays an empty item.
- *Semantics, and the test oracle:* every result about the entries not ignored (classes,
  groups, positions, containment, redundant directories, similar pairs, differences, `where`,
  exit status) is the result of the analysis of the same trees **with the ignored entries
  deleted beforehand**. Hence an ignored entry is no group member, no content, and never a copy
  of anything (a picture copied into `docs/_build/` is no copy of its source: a rebuild or a
  cleaning can remove it any time); and its status (unreadable, changed or vanished during the
  scan, alias, mount point, excluded) never makes its directories incomplete nor the run
  partial (caches are rewritten while they are scanned, and some belong to other users or to
  containers). This is the one exception to I2: the user declared these entries irrelevant.
- *Physical figures* are the exceptions to that oracle: the size of a directory includes its
  ignored bytes (shown apart), so do the bytes freed by deleting it, and the per-inode
  accounting counts the links inside ignored entries (such a link keeps the data alive).
- *Labels:* a member of a group that holds ignored entries is labelled with their count and
  bytes ("identical except ignored entries", like `names_differ`); recoverable bytes count the
  compared contents only. The report gives the totals of ignored entries (count and bytes per
  rule, the top directories); `diff` counts them without listing them; `where` on an ignored
  entry says so.
- *Reads:* in the `analysis` mode, the scan does not read the files that its rules ignore (an
  inventory reads everything), and records its rules in the catalog. An analysis that does not
  ignore some files their scan ignored sees them as never hashed (unverified when their size is
  shared, a partial run, as for any file never hashed), and the report names the rules of that
  scan.
- *Excluded and ignored:* an excluded entry that matches an ignore rule does not make its
  directories incomplete, its bytes being unknown: the fast way for huge generated trees
  (`node_modules/`), neither walked nor compared.

**Atomic units.**
- *Definition.* A unit is an entry matching an atomic rule, neither ignored nor inside another
  unit. Built in, always on: `*.git` (`.git` directories, the `.git` file of a submodule or a
  worktree, which only means something where it is, e.g. `gitdir: ../.git/modules/lib`, and
  bare repositories `NAME.git/`), `.hg`, `.svn` and `.bzr`; the configuration adds others
  (photo libraries, database clusters, virtual machines).
- *Comparison:* as usual (two units are a group only if identical), and the ignore rules do not
  apply inside a unit (`logs/`, meant for application logs, must not hide the reflogs of
  `.git/logs/`).
- *Report:* nothing strictly inside a unit is listed by itself, in any section but the issues
  (groups, hard links, empty items, redundant directories, similar pairs): a group whose
  members are all inside units is only counted; in a group with members outside units, a
  member inside one is shown as a copy, flagged; a unit itself can be a member, flagged.
  `where` and `diff` show everything (explicit requests).
- *Containment (2.3.5), similarity (2.3.6) and planning (2.3.7):* a unit is **one content**,
  keyed by its layout class (relation N: inside a `.git` the names are data, refs and branches,
  so decision 4's contents-only equality does not apply), of the size of the whole unit. The
  entries inside it are no contents of their own, but count as copies of contents outside (a
  video whose other copy is in a `.git/lfs/objects/` keeps it as long as the unit exists).
  Hence a directory holding a unit is redundant only if an identical unit exists outside it:
  `c1` above holds a content found nowhere else, `c1/.git`, whereas the files of its `.git`,
  had they been scattered in other repositories, would have made it look redundant. Units and
  the entries inside them are never redundant directories themselves; witnesses inside a unit
  are shown as the unit.
- *Actions (phase 6):* no action targets an entry inside a unit: no deletion, hard link,
  reflink nor cleaning. A unit leaves only whole, and only when the verifier finds an identical
  unit (relation N) outside the deleted set, which the containment above provides; a
  version-control directory never alone, only with its parent directory (a `.git` without its
  working tree is a broken checkout). Deleting a clone whose `.git` differs from its twin's is
  refused; deleting an exact copy of a whole project, `.git` included, is allowed.
- *The strict variant* ("never touch anything inside a `.git`", the developer's wording) is the
  *kept* role of I8 (reference roots, keep paths of 2.3.7) applied by pattern: never deleted,
  even with an ancestor, which it then makes undeletable (an exact copy of a whole project could
  never be removed by pydfm). Decided (decision 1 below): atomic units for the version-control
  directories, kept paths and patterns (phase 6) for what must never leave.
- *Known limit:* references between units are invisible to a byte comparison:
  `objects/info/alternates` (`git clone --shared` or `--reference`), worktrees (`.git` files
  pointing into another repository's `.git/worktrees/`), submodules (`.git/modules/`). Deleting
  a unit can break another one that points to it by path: phase 6 reads at least these small
  files and refuses a plan when one of them points into the deleted set.
- *Not answered:* whether two clones are equivalent (same refs and objects, nothing unpushed nor
  stashed, clean working trees) is a question for Git, not for bytes. Possible later (phase 7),
  read-only and with care: `git status` refreshes the index (a write into the scanned tree:
  `--no-optional-locks`), and a repository's configuration can run commands (`core.fsmonitor`,
  filters): plumbing commands only, with these options overridden.

**Cleaning (phase 6).**
- A cleaning plan (`pydfm plan` of phase 6) removes ignored entries only: the top-most entries
  matching the rules asked, which must be ignore rules in effect (all of them by default), not
  the directories ignored because they hold nothing else. Since ignored entries are never
  copies, a cleaning can never remove the last copy of anything compared; the verifier checks
  that each entry:
  1. is neither inside nor holding a unit (a clone under `~/.cache/pre-commit/` is reported,
     not removed), nor inside a kept path or a reference root;
  2. was completely listed by the last scan (no unreadable directory, mount point or excluded
     entry inside);
  3. is unchanged since then (the re-check of I8, right before acting);
  4. passes the sanity check of its rule, for the recommended ones: a `__pycache__/` holds only
     `*.pyc` files whose source `../NAME.py` exists (an orphan `.pyc` may be the only remaining
     form of a module: generated is not always regenerable); a tagged directory still holds a
     valid `CACHEDIR.TAG`. Other rules are the user's responsibility, shown in the plan (count
     and bytes per rule, top directories) and approved by batch (decision 3).
- To the Trash or a quarantine directory, never a direct `unlink` (decision 3): the space is
  only freed when the user empties them.
- Until phase 6, the totals of the report are enough to clean with existing tools: `py3clean`
  (in `python3-minimal`), `find . -name __pycache__ -prune -exec rm -r {} +`, `cargo clean`;
  not `git clean -X`: what Git ignores is not disposable (`.env` files holding secrets, local
  databases, `data/` directories are routinely ignored by Git).

**`CACHEDIR.TAG` (step 4b.4, done: status at the end).** The Cache Directory Tagging
Specification (https://bford.info/cachedir/): a directory holding a regular file `CACHEDIR.TAG`
that starts with `Signature: 8a477f597d28d172789f06886806bc55` is a cache (GNU tar, borg and
restic skip such directories with `--exclude-caches`). pytest (`.pytest_cache`), mypy
(`.mypy_cache`) and cargo (`target/`) write one (checked here): the safe way to ignore
`target/` or `build/` directories, which a name cannot tell apart from precious ones. With
`ignore_cache_tags`, the scan reads the first 43 bytes of every `CACHEDIR.TAG` (I5) and records
the flag of its directory (catalog schema version 3 records the rules of each snapshot since
step 4b.3: a new version, or the `extra` column of the directory's node, NULL for directories
so far).

**Roadmap: phase 4b**, before step 5a.1 (so that the browsing layer and the TUI show the
ignored entries and the units from the start); the phase 6 parts (actions on units, kept
patterns, cleaning plans) go with phase 6:
- *4b.1 Tests first:* the oracle property of ignored entries (on Hypothesis trees with ignored
  entries anywhere, unreadable, changed, hard-linked or holding nothing else: the analysis with
  the rules equals the analysis after deleting the ignored entries, physical figures aside);
  the properties of units (nothing strictly inside a unit reported; a directory holding a unit
  redundant only with an identical unit outside it); the two motivating cases as regression
  tests.
- *4b.2 Analysis:* the rules (generalizing `Excludes`), the masks over the `Tree` (preorder
  intervals), classes and statuses, containment, groups and sections, similarity, `diff`,
  `where`.
- *4b.3 Interfaces:* `[rules]`, the options, the text and JSON reports, the scan skipping the
  reads of ignored files, the catalog recording the rules of each scan (schema version 3), the
  man page and the README.
- *4b.4 (optional, done):* `CACHEDIR.TAG`.

Exit criterion: the two motivating cases give the expected reports (one labelled group;
nothing inside a `.git` reported by itself, and `c1` not redundant), the oracle properties
hold, and the rules cost at most 5 % of the analysis time at 10⁷ entries.

**Decisions** (the developer, 2026-11-30, adopting the answers proposed; decision 14 of
section 4):
1. Version-control directories are atomic units, not kept paths: an exact copy of a whole
   project, `.git` included, can be deleted (phase 6); kept paths and patterns are for what
   must never leave.
2. A directory holding only ignored entries is ignored too.
3. No built-in ignore list: a recommended one in the README and the man page.
4. Phase 4b comes before step 5a.1.
5. A directory holding a `.git` is not a unit: a unit protects the history, and the files of a
   working tree are ordinary files (pydfm may propose to delete one that has a copy elsewhere:
   nothing is lost, but the checkout is modified); kept paths cover the exceptions.
6. `CACHEDIR.TAG` is part of phase 4b, as its last, optional step (4b.4).

**Status of step 4b.1 (done, 2026-11-30).** The tests of phase 4b, all `xfail` (strict, reason
"phase 4b") until 4b.2 and 4b.3 make them pass: 259 tests and 20 `xfail`, about 55 s.
- *Oracle* (`oracle.py`): the layout key (relation N) of every entry; `Forest.rules()`, the
  ignored entries and the units by brute force (definitions above), with `rule_matches()`.
- *Properties* (`test_oracle.py`, on trees named `a`, `b`, `c`, `d` and `.git`, with
  unreadable directories, symbolic links, special files, up to two hard links anywhere, the
  rules `a`, `b/`, `/*/c/c` and the atomic rule `d/`):
  `test_ignored_entries_are_analyzed_as_if_deleted` compares the analysis with the rules to the
  analysis of the same trees rewritten without their ignored entries (hard links kept), the
  ignored entries possibly vanishing or changing during the scan: groups, labels, sizes,
  flags, hard links, similar pairs, containment, classes, redundant directories, issues of the
  entries not ignored, partial, `where` of every entry (`ignored` for the ignored ones), `diff`
  of two roots, and the members labelled; `test_atomic_units_are_reported_whole`: no group,
  hard link or similar pair only inside units, the members inside units and the units flagged,
  no redundant directory inside or being a unit, and every unit of a redundant directory either
  has an identical unit outside it or is listed among its contents found nowhere else. Their
  harness was checked on 400 examples each (without rules, the rewritten trees give the same
  analysis; the disturbances touch only ignored entries).
- *Regression tests* (`test_rules.py`): the two motivating cases (a project and its copy with
  Python, mypy and pytest caches; two synthetic clones whose `.git` differ by their index and
  reflogs, reproducing the groups found inside `.git` and `c1` almost redundant), the patterns
  (directories only, absolute paths, whole names), directories holding only ignored entries,
  ignored entries never copies, never partial (unreadable, vanished, changed), never read,
  excluded and ignored, `exclude` with a trailing `/`, hard links into ignored entries, roots,
  the rules not applying inside units, redundancy with an identical unit only, copies inside a
  unit, flagged members, bare repositories and submodule `.git` files, configured atomic rules;
  `test_project_with_its_repository_can_be_a_duplicate` passes already (decision 5). Their
  expectations were checked against an emulation (the ignored entries deleted beforehand):
  only the assertions specific to the rules differ.
- *Interface expected of 4b.2* (`support.run_analysis`, to adapt there if the API differs):
  `ignore=` and `atomic=` pattern lists for `Catalog.scan()` and `Catalog.analyze()`, as
  `exclude=`; `Member.ignored`, `Member.ignored_bytes`, `Member.inside_unit`, `Member.unit`,
  `Analysis.ignored_totals` (items with `pattern`, `entries`, `bytes`), `Location.state`
  `ignored`. They are read with `getattr()` until they exist (replace them by the attributes).
- *Choices made by the tests where 2.3.10 is silent* (to confirm):
  - the count of a label and the totals of a rule are the top-most entries matching a rule
    (none below another one, an entry matching several rules counted for the first one), with
    the bytes of every regular file at or below them; every rule in effect has its total, even
    `(0, 0)`;
  - the size of a group is that of the compared contents (its members may differ by their
    ignored bytes, given apart): the recoverable bytes follow;
  - a root's own name and path are not matched by the ignore rules (as for `exclude`), so
    nothing below it is ignored because of it;
  - a directory holding only ignored entries is judged on its listing: an unreadable directory
    is never ignored for that reason;
  - a hard link inside an ignored entry appears neither in the hard links nor in `where`, but
    keeps the data: the oracle property compares the redundant directories only where the
    deletion frees something on both sides;
  - the issues of ignored entries may be listed or not, but never make the run partial;
  - a trailing `/` restricts `exclude` to directories too, which needs the kind of an excluded
    entry without its `lstat` (the type given by the listing, or a `stat`);
  - a unit can be listed among the contents found nowhere else of an almost redundant
    directory (when it is at most 5 % of its bytes); the units of a similar pair are not
    constrained (only the entries strictly inside units are left out).
- *Left to 4b.3:* the options, `[rules]`, the text and JSON reports (the count of the groups
  hidden inside units), an analysis with other rules than its scan, the catalog recording the
  rules of each scan; the 5 % cost criterion is to be measured with `test_scale.py` in 4b.2.

**Status of step 4b.2 (done, 2026-12-01).** The analysis of the rules: the 17 regression
tests of `test_rules.py` that 4b.1 marked `xfail` and the two oracle properties pass (each
property also with 3,000 examples); `test_ignored_files_are_not_read` stays `xfail` until 4b.3
(the scan skipping the reads). Exit criterion met for the cost: the recommended ignore rules
cost 0 to 4 % of the analysis at 10⁷ entries (at most 5 %), and an analysis without ignore
rules, the built-in units included, costs what it cost before.
- *Code:*
  - `scan.py`: `Patterns`, the matching of `Excludes` generalized (a name or an absolute path,
    the first pattern matching, a trailing `/` for directories: also for `exclude`, where
    `build/` was the path `$PWD/build`), and `name_fragment()`, a literal text that every
    name matched holds (with NUL on the side of an anchored end); an entry without status
    (excluded, or whose `lstat` failed) is a directory when its listing says so (`d_type`,
    without `lstat`), of unknown kind otherwise; `files_to_hash()` over a range.
  - `rules.py` (new): `Rules` (`ignore`, `atomic`, `BUILTIN_ATOMIC`), `IgnoredTotal`, `Masks`:
    the ignored entries and the units of a `Tree` as ranges of the preorder (bytearrays
    `ignored` and `inside`, the top-most ignored entries `tops`, the entries `counted` with
    their rule and bytes, `units`; `ranges()` cuts the tree into plain, unit, inside-unit and
    ignored ranges, which the loops walk around). The names are matched together: joined by
    NUL by chunks of 65,536, searched in C (`str.find`) for the fragment of each name pattern,
    the candidates then matched by `fnmatch` (a pattern without literal character matches every
    name one by one); the paths are built only below the directories compatible with the
    literal prefix of a path pattern. The directories holding only ignored entries, from the
    bottom up (a heap of their parents).
  - `core.py`: `analyze_tree(tree, rules)`; the ignored entries get a class of their own each
    (numbered in bulk, after the others), the directories holding some are classified without
    them; a unit is keyed `b"U"` + its layout class, its physical class apart too; the
    containment counts the bytes freed of every entry but no content ignored or strictly
    inside a unit, a unit being one content and a class first met inside a unit counted at
    its first copy outside; members labelled (`Member.ignored`, `ignored_bytes`,
    `inside_unit`, `unit`), groups and hard links only inside units counted
    (`Analysis.groups_inside_units`) or dropped, empty items inside units not counted; units,
    what they hold and ignored directories never redundant, witnesses inside a unit shown as
    the unit (`Unique.unit`, `Redundant.ignored`, `ignored_bytes`); `where` on an ignored entry
    says `ignored` (`Location.ignored`, `ignored_bytes` otherwise); the issues of ignored
    entries dropped; the files compared computed once (`_compared_files`, two `files_to_hash`
    before), with the first link not ignored of the files whose first link is
    (`Classes.remap`); `Analysis.masks`, `rules`, `ignored_totals`.
  - `compare.py`: `similar()` without pairs strictly inside units (their holders left out of
    the inverted index), `compare()` walking without the ignored entries, `Side.ignored` and
    `ignored_bytes`. `catalog.py`: `ignore=` and `atomic=` for `analyze()` and `locate()`, and
    for `scan()`, which records them in the options of the scan (it reads as before until
    4b.3). `report.py`: only the state `ignored` of `where`, and a unit found nowhere else
    shown with its size (not as an empty directory); the `--exclude` help and the man page
    give the trailing `/`.
- *Tests:* 286 tests, 1 of them `xfail`, about 60 s. `support.py` reads the new attributes
  directly. New: the fragment of a pattern is in every name matched (Hypothesis, names drawn
  from the regular expression of the pattern), the names matched together as `fnmatch`
  matches them one by one (Hypothesis, chunks of 3 names), the trailing `/` of excludes, the
  kinds from the listing, a file first met in an ignored entry compared through its other
  link (never hashed: unverified with a file of its size), `test_rules_at_scale`. The runs
  with 3,000 examples found the check of the units of redundant directories too strict: two
  identical units inside an almost redundant directory are one content, listed once (one
  entry per content, as `check_redundant` requires); the check accepts an identical unit
  listed (example `UNITS_TWICE`).
- *Measured* (one thread, the synthetic trees of `test_scale.py`, two runs each): at
  10.3·10⁶ entries, the analysis takes 53.3 s with this step as before it (53.3 s: matching
  the built-in atomic rules, about 0.4 s, is offset by computing the files compared once); on
  the tree holding 6,667 `__pycache__` directories and 667 `.git` units of
  `test_rules_at_scale` (10.4·10⁶ entries), 52.9 s without ignore rules and 54.5 s with the
  recommended ones (+2.0 % and +3.8 %; 53.6 s both in the run of the test itself, -0.0 %), of
  which 0.71 s for the masks (the names joined, 0.2 s, and searched for 9 fragments, 0.45 s)
  and 0.3 s for the other links of the ignored files; +2.5 % at 10⁶ entries. Before limiting
  the counts of ignored entries to the directory members (two bisections per member), +4.5 %
  at 10⁶.
- *Choices made within the plan (to confirm):*
  - a unit is compared by its layout (relation N) for the groups too ("two units are a group
    only if identical": names are data inside a `.git`), and never equals an entry that is
    not a unit: a copy of a repository under another name (`proj.git.bak`) is no group with
    it, but its files are copies of those of the unit (it is fully redundant, the unit its
    witness);
  - the issues of the ignored entries are dropped from the analysis (neither listed nor
    making it partial);
  - the statistics of the entries scanned stay physical (directories, files, bytes, files
    read), the empty items, unique and unverified files count the compared entries only; the
    empty items inside units are not counted;
  - a directory without compared bytes is never redundant (it would free only ignored
    bytes);
  - an excluded or unreadable directory is recorded as a directory (counted as one in the
    statistics), from its listing.
- *Left to 4b.3* (besides its list above): showing in the text and JSON reports what the
  analysis now gives (the rules in effect, `Member.ignored` and `ignored_bytes` as "identical
  except N ignored entries", the flags `inside_unit` and `unit`,
  `Analysis.groups_inside_units`, `ignored_totals` with the top directories holding ignored
  entries, still to compute from `Masks.counted`, the ignored bytes of the redundant
  directories, of the sides of `similar` and `diff`, and of `where`); the built-in units are
  already in effect, the text report only lacks their flags. The scan skipping the reads must
  still read a file whose first link is ignored when another link is not (as
  `_compared_files` does).
- *Residual limits found:* a path pattern starting with a wildcard (`/*/...`) builds the path
  of every entry (about 1 µs each); a pattern without literal character (`*`, `?`, `[ab]`) is
  matched against every name one by one; when some ignored file is a first link, a pass over
  the tree looks for its other links (about 0.03 µs per entry). Found on the way: an analysis
  kept alive makes the next one about 18 % slower at 10⁷ entries (the garbage collector walks
  its objects); the TUI (phase 5a), which may analyze again with other rules, should drop the
  previous analysis first, or `gc.freeze()` it.

**Status of step 4b.3 (done, 2026-12-01).** The interfaces of the rules: the configuration, the
options, the reports, the scans skipping the reads of the ignored files and the catalog
recording the rules of each snapshot. The exit criterion of phase 4b is met (4b.4 being
optional): the two motivating cases give the expected reports (checked with the command on
scratch trees: one group "identical except ignored entries" with the count and bytes of the
caches of `c1`; nothing inside a `.git` listed by itself, the groups there counted, `c1` not
redundant), the oracle properties hold (also with 1,500 examples each, the scans now skipping
the reads), and the rules cost 0 to 4 % of the analysis at 10⁷ entries (4b.2).
- *Code:*
  - `config.py`: the table `[rules]` (`ignore`, `atomic`; `ignore_cache_tags` comes with
    4b.4, an unknown key until then). `cli.py`: `--ignore PATTERN`, `--no-ignore` and
    `--atomic PATTERN` on `scan`, `report`, `similar`, `diff` and `where`, given to the scan
    (read and recorded) and to the analyses.
  - `core.py`: `files_to_read()` (the files compared under the rules, `compared_files()`, made
    public, or every one of an inventory root), used by `analyze()` and the catalog;
    `issues_not_ignored()` (public); `Analysis.ignored_directories` (the 10 directories
    holding the most ignored bytes: the parents of `Masks.counted`, `Masks.holders()`); the
    `not-hashed` issue of a root names the rules of its scan when they are not equivalent to
    those of the analysis (`Rules.equivalent()`: the same patterns, in any order).
  - `contents.py`: `read_contents(files=...)`, the files classified by the funnel (the others
    neither read nor counted in the size groups).
  - `catalog.py`: schema version 3, `root.rules` (JSON: the ignore patterns and the atomic
    ones added to the built-in ones), the migrations chained (1 to 2 to 3, by the first
    command opening the catalog for writing; a read-only one refuses an older version, as
    before); a scan computes the `Masks` of its tree, reads `files_to_read()`, looks for the
    files of the other snapshots by the sizes of these files only and leaves out those that
    its rules ignore (`_IgnoredFiles`: from the root of their snapshot down, the first entry
    matching an ignore or an atomic rule decides, cached by directory, the paths built only
    for path patterns), records its rules with its snapshots (a scan replacing a part of a
    snapshot merges them: `_merged_rules()`, every ignore rule and the atomic rules common to
    both, the rules under which a file may not have been read, as the weakest mode is kept);
    `ScanResult.masks`, `rules`, and `issues` (but those of the ignored entries, which never
    make a scan partial); `Root.rules` for the roots loaded.
  - `report.py`: the rules line in every report (`Rules: ignoring ...; atomic units: ...`,
    patterns as Python strings: scan summary, report, similar, diff, where); a root scanned
    with other rules says so; a group holding ignored entries is labelled "identical except
    ignored entries" and its members "(+ N ignored entries of SIZE)"; the flags "(atomic
    unit)" and "(inside an atomic unit)"; "Duplicates only inside atomic units, not listed: N
    groups";
    the section "N IGNORED ENTRIES OF SIZE, ANALYZED AS IF DELETED" (each rule, "nothing" for
    none, then the directories holding the most), or "NO IGNORED ENTRIES" when rules ignore
    nothing; the redundant directories, the sides of `similar` and `diff` and `where` show
    "SIZE (N files) + N ignored entries of SIZE", and the bytes freed when less than the size
    and the ignored bytes; the scan summary counts the files "Not read, ignored by the
    rules". JSON (format 1, keys added): `rules` at the top of every output and per root,
    `ignored`, `ignored_bytes`, `inside_unit` and `unit` of the members, `groups_inside_units`,
    `ignored_totals`, `ignored_directories`, the ignored counts of the redundant directories,
    sides and locations, `unit` of the contents found nowhere else.
- *Tests:* 300 tests, none `xfail` any more (`test_ignored_files_are_not_read` passes), about
  65 s. New: a file first met in an ignored entry read through that link when another one is
  compared, an analysis with other rules than its scan (unverified, partial, the rules of the
  scan named), `analyze()` in memory without the reads of ignored files (or with them, in
  inventory mode), the files of other snapshots ignored by their keys as `Masks` ignores them
  in a tree (Hypothesis: random trees, roots and rules, also with 5,000 examples); in
  `test_catalog.py`, the rules recorded and merged, the files of other snapshots that the
  rules ignore not read, the inventory reading the ignored files, the issues of ignored
  entries never making a scan partial, the upgrade of version 2 (and of version 1 to 3); in
  `test_cli.py`, the rules of the configuration and of the options through the scan summary
  and the text and JSON reports (`where` and `diff` included), the flags of the units;
  `[rules]` in `test_config.py`; the golden reports gain their rules line only.
- *Measured* (one thread, the realistic tree of `test_scale.py` with caches and repositories,
  1.04·10⁶ entries, everything known): the masks 0.07 s with the recommended rules (0.05 s
  without), the files to read 0.15 s (0.13 s without, `files_to_hash` 0.11 s), the funnel
  unchanged (1.2 s); the filter of the files of other snapshots 0.57 µs per file (0.08 µs
  without ignore rules). A rescan costs about 20 µs per entry: the rules add about 0.5 % to a
  scan.
- *Choices made within the plan (to confirm):*
  - `--no-ignore` drops the ignore rules of the configuration, those of `--ignore` given with
    it still apply (as `rg --no-ignore --glob`): `--no-ignore --ignore X` replaces the list;
  - `--atomic` is taken by the same subcommands as `--ignore`;
  - the scan reuses the known digests of the ignored files (no read: they stay in the
    snapshot for an analysis without the rules), and an inventory root reads its ignored files
    with the others, in its size groups;
  - the files of the other snapshots are left out of a scan when its rules ignore them (else
    a scan would read the ignored files of every other root of a shared size, once);
  - the issues of the ignored entries are dropped from the scan summary too, and never make a
    scan partial (exit status 0);
  - a report names the rules of the scans of a root only when they differ from its own, in
    the roots and in the `not-hashed` issue of that root; every report states its own rules,
    the built-in units included (one more line in the golden reports);
  - the totals of the text report list every rule (with "nothing"), then the 10 directories
    holding the most ignored bytes, each with the counted entries that it holds itself (a
    directory holding only ignored entries can be one of them).
- *Left to 4b.4 (optional):* `CACHEDIR.TAG` and `ignore_cache_tags` (its flag in a schema
  version 4, or in the `extra` column of the node of the directory).
- *Residual limits found:* a file first met in an ignored entry is read through that path
  when another link is compared (as `compared_files()` keys it): a cache rewritten during the
  scan makes the other link changed; the rules merged into a snapshot by a partial rescan
  over-approximate what was not read; the files of other snapshots are matched against the
  path patterns with their paths as of their scans; an entry both excluded and ignored (the
  fast way for `node_modules/`) counts for 0 B in the totals and labels, its bytes being
  unknown (never stat'ed).

**Status of step 4b.4 (done, 2026-12-01).** The cache directories: with the rule
`ignore_cache_tags` (`[rules]` of the configuration, `--ignore-cache-tags`), the directories
holding a valid `CACHEDIR.TAG` are ignored entries, as if an ignore pattern matched them. Phase
4b is complete. Checked with the command on scratch copies of a project, one of them holding
the caches that pytest, mypy, ruff (a `CACHEDIR.TAG` too, checked here) and cargo (its
`target/`) had just written: one group "identical except ignored entries" (`__pycache__/` by
its pattern, the 4 caches by their tags); a report with the rule over a scan without it says on
each root that the tags were not read; a report without the rule over a scan with it is
partial, its `not-hashed` issue naming the rule of the scan.
- *Code:*
  - `scan.py`: `CACHE_TAG`, `CACHE_TAG_SIGNATURE`; `read_cache_tag()` (the first 43 bytes, with
    the checks of I5: `open(O_NOFOLLOW | O_NONBLOCK | O_NOATIME)`, `fstat` equal to the `lstat`,
    `pread`, `fstat` again); `scan(cache_tags=True)` reads, right after its `lstat`, every
    regular file named exactly `CACHEDIR.TAG` (status OK, at least 43 bytes; never a symbolic
    link, a special file or a directory), and its directory is in `Tree.tagged` if it starts
    with the signature; a tag that cannot be read consistently gets the status of the failure
    (`changed`, `unreadable`, `vanished`), with its hard links at the end of the scan (as
    `read_contents()` does), and its directory is not tagged.
  - `rules.py`: `Rules.ignore_cache_tags` (in `equivalent()`), `Rules.ignore_rules` (the
    patterns, then `None` for the cache directories), `Rules.ignoring()` (the rules as text);
    `Masks` adds the tagged directories but the roots to the hits of the patterns, as a last
    rule (an entry matching a pattern counts for it); `IgnoredTotal.pattern` is `None` for the
    cache directories.
  - `catalog.py`: no new schema version: the flag of a tagged directory in its `node.extra` (a
    byte of flags, `_TAGGED`; NULL for the other directories, as before), set by `_node_rows()`
    and read by the loader into `Tree.tagged`; `ignore_cache_tags` in the rules of the
    snapshots (`root.rules`, absent: false) and in the options of the scans; a scan with the
    rule reads the tags, and leaves out of its externals the files of the other snapshots below
    their tagged directories (`_IgnoredFiles(rules, tagged)`: the flag of each directory met,
    by primary key, cached); `analyze()`, `locate()` and `scan()` take `ignore_cache_tags`, as
    `core.analyze()` does.
  - `report.py`: the rules line ("ignoring ..., cache directories (CACHEDIR.TAG)"), the root
    scanned without the rule in an analysis with it ("CACHEDIR.TAG not read, its cache
    directories are compared"), the total of the rule ("cache directories (CACHEDIR.TAG)"); in
    JSON, `ignore_cache_tags` in every `rules`, and `"pattern": null` for the total of the rule.
    `core.py`: the `not-hashed` issue names the rule of the scan. `config.py`:
    `ignore_cache_tags` (true or false). `cli.py`: `--ignore-cache-tags`, dropped from the
    configuration by `--no-ignore`.
- *Tests:* 314 tests, about 73 s. New: the tags read only with the rule, valid or not (exact
  name, signature, length; symbolic links, FIFOs and directories named `CACHEDIR.TAG`), changed
  since their `lstat` (`test_scan.py`); a cargo `target/` ignored and a `build/` without tag
  compared, the rule after the patterns, tagged roots and units, the reads, a tag changed
  during the scan, analyses with another rule than their scans (`test_rules.py`); the oracle
  property of the ignored entries with tags in every directory of the trees (valid, longer,
  of another last byte, too short) and the rule drawn, the tag files never disturbed (also
  with 3,000 examples, and the other properties of the rules: `_IgnoredFiles` with tagged
  directories anywhere); the flags recorded, the rule merged, the files of the cache
  directories of other snapshots not read (`test_catalog.py`); `ignore_cache_tags` in
  `test_config.py`; the option, the configuration and `--no-ignore` in the reports and JSON
  (`test_cli.py`). The golden reports are unchanged (the rule is off by default).
- *Measured* (one thread, NVMe through overlayfs, a tree of 122,201 entries holding 2,000 tagged
  directories, two runs): the walk takes 0.605 to 0.611 s without the rule, 0.637 to 0.697 s
  with it (15 to 45 µs per tag read, its page dropped after the read as for the other reads);
  the masks 4.3 to 4.7 ms, 5.9 to 6.0 ms with the 2,000 tagged directories. Without the rule,
  nothing changes but one test per entry of the walk.
- *Choices made within the plan (to confirm):*
  - the tags are read only with the rule, as specified: an analysis with the rule over a
    snapshot scanned without it does not know its cache directories, compares them, and says
    so on the root (scan again with the rule). Reading them in every scan (about 15 to 45 µs
    per tag here) would let the rule apply to every snapshot without a rescan: to decide;
  - every `CACHEDIR.TAG` is read, in every mode (`preview` included: the 43 bytes of the tags
    are the only reads of a preview with the rule) and also in the directories that the
    patterns already ignore (`.mypy_cache/`, `.pytest_cache/`...), so that the scan does not
    depend on the patterns;
  - a tagged root is not ignored, nor a tagged directory strictly inside a unit (the rules do
    not apply there); a tagged unit is ignored (an ignore rule wins, as for the patterns);
  - the rule comes after the patterns in the totals; its text label is "cache directories
    (CACHEDIR.TAG)", its JSON `pattern` null;
  - `--ignore-cache-tags`, not in the plan, gives the rule on the command line, as `--ignore`
    and `--atomic` give theirs; `--no-ignore` drops `ignore_cache_tags` of the configuration
    (`--no-ignore --ignore-cache-tags` keeps the rule);
  - no schema version 4: the flags in `node.extra` and the key in `root.rules` are new data
    that a catalog of version 3 holds without them (a 4b.3 pydfm ignores both);
  - a snapshot partly scanned again keeps `ignore_cache_tags` only if both scans had it (unlike
    the ignore patterns, merged): the rule also says that the tags were read, so that an
    analysis with the rule says that some cache directories are not known.
- *Residual limits found:* after such a merge, the files that the part scanned with the rule
  did not read are never hashed in an analysis without it, and its `not-hashed` issue gives
  the reasons of a preview (the merged rules no longer name the cache directories); a cache
  whose tag cannot be read is compared (and the run partial); a snapshot scanned before step
  4b.4, or without the rule, has no cache directory until scanned again with it.

### 2.4 Performance: I/O Strategy, Parallelism and Memory (P1)

#### 2.4.1 Strategy per Storage Type

| | HDD | SATA SSD | NVMe |
|---|---|---|---|
| Limits | 150–250 MB/s sequential; one access ≈ 8–13 ms (75–125 random I/O per s at queue depth 1) | ≈ 550 MB/s; AHCI queue depth 32 | 3–7 GB/s; needs 16–64 outstanding requests (QD1 is 20–30× slower than QD32); 3.7–4.4 GB/s measured here, through dm-crypt (LUKS) |
| Readers per device | 1 (2 to keep NCQ busy), never several unrelated trees on the same disk | 4–8 | depends on the file size (measured): 4–8 for large files (256 MiB: ceiling at 4, 16 is slower), 16–32 for ~200 KiB files |
| Read order | by physical offset (first extent from FIEMAP), or by inode number as a cheap proxy | any | any |
| Partial hash (2.3.2) | **adaptive**: a seek costs as much as transferring T* ≈ access time × bandwidth ≈ 1.4 MB, so shared-size files up to ≈ 2 MiB are read whole in one access, head + tail only above | adaptive too, threshold to calibrate | adaptive too: for ~200 KiB files, head + tail (14k files/s) was *not* faster than whole reads (19k files/s) with 16+ threads; probably worth it from ~1 MB (photos), to calibrate |
| Metadata scan | sort directory entries by inode number before `lstat` (gnulib `fts` does it on ext3/ext4) | parallel subtrees (processes) | parallel subtrees (processes) |

Partial reads must disable readahead (`posix_fadvise(RANDOM)`): measured, the kernel's
readahead otherwise reads three times the requested bytes (1,229 MB from the device for 410 MB
of head + tail payload, 614 MB with `RANDOM`).

Device classes are detected from each mount's source device in `/proc/self/mountinfo` (not from
`st_dev`, an anonymous `0:N` device on btrfs), then `/sys/dev/block/MAJ:MIN`, following
`slaves/` through LVM, dm-crypt and md to the physical disks, then `queue/rotational`, with a
`--device-type hdd|ssd|nvme` override: USB bridges often report SSDs as rotational, and
overlayfs, network or FUSE file systems give no answer. One thread pool per device (as fclones
does) lets several disks work in parallel. Every read uses `O_NOATIME` (fallback without it on
`EPERM`), large fixed reads (256 KiB–1 MiB), `posix_fadvise(SEQUENTIAL)` for big files and
`posix_fadvise(DONTNEED)` after hashing, so that terabytes streamed through the page cache do
not evict the precious metadata cache (2.4.4).

**Estimated duration for an 8 TB volume of 10⁷ files** (mean 0.8 MB, the mix of 2.3.2; model,
not a measurement: HDD 180 MB/s and 8 ms per access, *assumed* to drop to 2.5 ms per access
when reads are sorted by physical offset; SATA 530 MB/s at QD32; NVMe 6.5 GB/s at QD64;
hashing assumed fast enough, see 2.4.2):

| Strategy | HDD, 10 % redundant | HDD, 30 % redundant | SATA SSD, 10 % | NVMe, 10 % |
|---|---|---|---|---|
| hash everything at device speed (parallel reads; the current single-threaded pydfm is slower still) | 35 h | 35 h | 4.2 h | 0.3 h |
| funnel, naive (head + tail for every shared size) | 34 h | **45 h (worse!)** | 0.8 h | 0.06 h |
| funnel, adaptive threshold | 24 h | 29 h | — | — |
| funnel, adaptive + reads sorted by physical offset | **10 h** | **14 h** | — | — |

With the ceilings measured on this machine's encrypted NVMe (≈ 3.8 GB/s and ≈ 20k files/s,
2.9) rather than the nominal 6.5 GB/s, the NVMe column is rather ≈ 15 min (3.1). On an HDD the
device dominates whatever the language: the algorithm and the read order are the only levers,
and **incremental rescans (2.6) are what makes repeated analyses practical** (a rescan reads
only new or modified files).

#### 2.4.2 Hashing and Parallelism

- Single-thread throughput measured on this machine (two independent measurements, Python 3.14
  and 3.13 alike, in-memory buffers): MD5 0.94–0.95 GB/s, SHA-1 2.1–2.3, **SHA-256 2.05–2.1**
  (hardware SHA extensions), SHA-512 0.93, BLAKE2b 1.04–1.06, SHA3-256 0.62, **BLAKE3 3.8–4.3
  GB/s on one thread and 19–22 GB/s multi-threaded** (`max_threads=AUTO`, useless below ~1 MB
  files), xxh3-128 ≈ 21 GB/s. Hashing is therefore not a bottleneck for an HDD or a SATA SSD,
  nor for an NVMe with a few threads; MD5 (0.94 GB/s, and not collision-resistant) needs about
  4 cores to follow this NVMe.
- **Threads for content reads.** `hashlib` releases the GIL for inputs larger than 2047 bytes,
  and so do `read`/`readinto`: measured cold on this NVMe, 16–32 threads reach the device
  ceiling (19–20k files/s of ~200 KiB, ≈ 3.8 GB/s) **whatever the hash**, MD5 included; 12
  processes stay at 15k files/s (not enough requests in flight).
- **Processes for cheap per-file operations.** When the work per file is small (metadata walk,
  head + tail reads, warm caches, files under ~40 KiB), the Python glue (≈ 10 µs per file) and
  the GIL dominate: threads stop scaling beyond about 4 (and the threaded metadata walk was even
  *slower* than one thread), whereas processes scale (head + tail pass: 20–22k files/s with 8
  processes against 12–14k with threads). Hence: a thread pool per device for full reads,
  subtrees distributed over a few processes for the metadata scan and the partial pass, and a
  single writer for the catalog.
- **Free-threaded CPython** (3.14t, "officially supported but optional" since PEP 779, 5–10 %
  single-thread penalty) is not available on Debian 13 (decision 10): use processes where
  threads do not scale, and write the code without relying on the GIL (one writer thread for
  the catalog) so that a future free-threaded Debian interpreter can be used as is.
- **Ray: no.** Its per-task overhead (about 0.5 ms) is larger than the work per file, its wheel
  weighs about 80 MB with many dependencies, and it targets clusters: it would only make sense
  for scanning several machines at once. Same for Dask.
- **io_uring: not for now.** Python bindings are young, there is no directory-reading opcode,
  and threads already saturate SATA and NVMe for files of this size.

#### 2.4.3 Metadata Scan

`os.scandir` gives the entry type without a system call (`d_type`), then one `lstat` per entry
(note: `DirEntry.stat()` always costs a system call on Linux); no separate counting walk, no
`islink`/`getsize`/`getmtime`/`isfile` quadruplet. Measured on 3·10⁵ files with a warm cache:
6.35 µs per file for the current code, **2.71 µs with `scandir` + one `lstat`** (27 s for 10⁷
files), about 1 µs per file with 4–8 processes over subtrees (about 10 s for 10⁷ files,
optimistic); threads are slower than a single thread (GIL). Cold, the disk latency dominates:
not measurable here without root (batch 2), and the reason why inode-ordered `lstat` matters on
HDD. `os.statx` (birth time, mount id) only arrives with Python 3.15.

#### 2.4.4 Memory: 32 GB vs 128 GB

| Representation (measured, 10⁶ entries) | Bytes per entry |
|---|---|
| current: `{absolute path: MD5 hex}` | 218 |
| current, with the reversed dict and the `file_dir_dict` copy | 368 |
| names as `list[str]` + `array` columns + 16-byte digests | 125 |
| numpy columns (name blob + offsets, parent, size, times, inode, device, digest, class) | 91 (172 while building) |
| SQLite rows, without / with the (parent, name), size and digest indexes (on disk) | 73 / 145 |
| prototype's whole analysis, peak with temporaries | 211–225 |

- **10⁷ files fit comfortably in 32 GB.** Measured at 10⁷ entries: the current dict layout takes
  3.05 GiB (75-character paths; about 5 GiB with real path lengths), `array` columns with the
  names in one bytes blob plus offsets only **0.52 GiB (55 bytes per file)**, a SQLite file
  1.1 GB. So memory is not the binding constraint up to about 10⁸ files, *except* for the
  current likeness phase and its O(k²) dictionary (126–130 bytes per pair: beyond 128 GB as soon
  as k ≈ 45,000). Never store full paths: store (parent id, name as bytes) and rebuild paths for
  display.
- **What 128 GB really changes is the kernel's metadata cache:** about 1.1 KB of
  `ext4_inode_cache` + 0.2 KB of dentry per file, i.e. 11–13 GB for 10⁷ files. With 128 GB, a
  rescan (metadata only) stays in RAM and is CPU-bound (minutes); with 32 GB, that cache
  competes with everything else, and on an HDD a rescan that misses it costs hours of seeks. In
  both cases, `posix_fadvise(DONTNEED)` after hashing keeps the streamed file data from evicting
  it (optionally `vm.vfs_cache_pressure` lowered by the administrator).
- 128 GB also allows bigger similarity accumulators, or keeping the whole catalog in the page
  cache; it does not change the algorithms.

### 2.5 Persistence: a SQLite Catalog (P1)

Fixes D1–D7 for good (the old cache is simply removed in phase 1, see 2.10), C6 and H8.

- **SQLite (standard library `sqlite3`; Debian 13 ships SQLite 3.46.1) as the single store.**
  It is embedded, transactional, crash-safe, needs no server and suits one writer with many
  readers (WAL mode: the UI and reports read while a scan writes). Measured on this machine
  (WAL, `synchronous=NORMAL`, batched `executemany` in one transaction), with the (parent id,
  name) layout below: **about 1·10⁶ rows/s** bulk-loaded when the indexes are created after the
  load (10⁷ rows: 9.7 s + 10.2 s of indexing), but only 88,000 rows/s when the indexes are
  maintained during the insert (random inserts outgrow the cache: build the indexes after a bulk
  load, or raise `cache_size`); 111–115 bytes per row on disk with indexes on size and digest
  (1.1 GB for 10⁷ files; a layout with full paths takes about 209 bytes per row);
  `GROUP BY digest HAVING count(*) > 1` over 10⁷ rows in 0.93 s. The catalog fits in the page
  cache with 32 GB of RAM as well as with 128 GB.
- **Schema principles.** Integer keys; nodes stored as `(parent_id, name)` rather than full
  paths; names as `BLOB` (Linux file names are bytes; displayed with `surrogateescape` or
  escaped); `STRICT` tables. Sketch: `volume(id, fs_uuid, mount_point, fstype, device_class)`,
  `root(id, volume_id, rel_path, role)`, `scan(id, started_ns, finished_ns, status,
  options)`, `node(id, parent_id, name, kind, volume_id, ino, size, mtime_ns, ctime_ns, nlink,
  status, last_seen_scan)`, `content(volume_id, subvol, ino, size, partial_digest, full_digest,
  algo, validated_mtime_ns, validated_ctime_ns)` (one row per inode, so hard links share it;
  keyed as in I6: with the btrfs subvolume, and per node where inode numbers are not stable),
  `dir_identity(node_id, content_class, layout_class, files, bytes, complete)`,
  `error(scan_id, node_id, errno, message)` and, later, `action_journal(...)`.
- **Durability.** `synchronous=NORMAL` is acceptable for the scan data (after a power loss, the
  last transactions are rolled back and the files are simply rehashed); the action journal
  uses `synchronous=FULL`. One writer thread; `wal_checkpoint(TRUNCATE)` at the end of a scan.
- **Volumes, not paths.** Identify a volume by its file-system UUID and store paths relative to
  its mount point, so that an external disk mounted elsewhere keeps its catalog.
- **What not to use.** *DuckDB* (an analytics engine that can `ATTACH` the SQLite file for heavy
  self-joins) is excluded: PyPI only, not in Debian 13 (decision 8), and not needed at this
  scale. *LMDB* brings nothing a SQLite index on `(volume, inode)` does not
  already give. *Redis* keeps the whole dataset in RAM, adds a server and has weaker
  persistence; the OS page cache and SQLite's own cache already keep the hot data in memory.
  *CouchDB/MongoDB* are servers (not even packaged in Debian 13) with a document model ill-suited
  to `GROUP BY`/joins over 10⁷ rows. *PostgreSQL* would work but is a server to administer,
  unjustified with a single writer.

### 2.6 Incremental Rescans and File-System Integration (P2)

- **No usable change journal on ext4 or XFS.** ext4's jbd2 journal is a block-level recovery
  log, discarded once applied; `STATX_CHANGE_COOKIE` (the `i_version` counter) is kernel-internal
  and not exposed to user space in Linux 6.12. So the baseline must be a **metadata rescan**.
- **Baseline (every file system, no privileges).** Each run walks the metadata (`scandir` +
  one `lstat`, no content read) and compares `(volume, ino, size, mtime_ns, ctime_ns)` with the
  catalog; only new or changed files are rehashed; entries not seen during the scan are deleted
  ones. This is what restic (path, mtime, ctime, size, inode) and borg (ctime, size, inode) do.
  Plus:
  - the **racy-timestamp rule**: Debian 13's kernel 6.12 has coarse (per-tick) timestamps
    (multigrain timestamps arrived in later kernels), so an entry whose mtime or ctime is not older than
    the scan start minus a margin (2–3 s, to cover FAT's 2 s granularity) is flagged and
    rehashed at the next scan;
  - a `--rehash` full mode, and an optional random sample re-verified at each run (a matching
    `stat` is a strong heuristic, not a proof).
- **Optional accelerators, behind capability checks:**
  - btrfs: `btrfs subvolume find-new <subvol> <generation>` lists files modified since a
    transaction generation (not deletions); `btrfs send --no-data -p <parent>` between two
    read-only snapshots gives creations, deletions and renames (a snapshot per scan); both need
    root;
  - XFS: `XFS_IOC_BULKSTAT` returns the stat data of inodes in inode order without walking
    directories (root only; speed to be measured);
  - ZFS: `zfs diff` between snapshots (ZFS is not in Debian's kernel: out of scope);
  - a **watch mode** with fanotify (`FAN_MARK_FILESYSTEM` + `FAN_REPORT_DFID_NAME`, kernel ≥
    5.9, needs `CAP_SYS_ADMIN`; unprivileged fanotify only supports per-inode marks). Events can
    be lost on queue overflow, so a watcher only *accelerates* the next rescan, it never
    replaces it. inotify needs one watch per directory (about 1 KB of unswappable kernel memory
    each; the default `max_user_watches` is derived from the RAM and is at most 1,048,576, and
    65,536 in this devcontainer): fine up to about 10⁵ directories, impractical at 10⁶.
- **Expected cost of the baseline** (see 2.9): with a warm metadata cache, about 30 s of walking
  per 10⁷ files plus the comparison with the catalog, i.e. a minute or two; cold on an HDD,
  dominated by inode reads (sorting entries by inode number before
  `lstat` helps: gnulib's `fts` does it for large directories on ext3/ext4 after measuring
  hours for 2·10⁶ entries unsorted).

### 2.7 User Experience: CLI, Reports, TUI and Web UI (P2)

Fixes F1–F9, G1 and the output part of C5.

- **CLI with subcommands** over the catalog: `pydfm scan ROOT...`, `pydfm report`,
  `pydfm similar`, `pydfm diff DIR_A DIR_B`, `pydfm where PATH` (every copy of a file or of a
  directory's contents), `pydfm verify`, later `pydfm plan` / `pydfm apply`, `pydfm tui` and
  `pydfm serve`.
  Options: exclusion globs, minimum size, one-file-system (default), device profile and number
  of jobs (auto-detected, overridable), hash algorithm, paranoid mode. Output formats: text
  (control characters escaped), JSON, CSV, NUL-separated path lists.
- **Reports that answer "where is my space and what can I safely remove?"** Groups sorted by
  recoverable bytes, with sizes, counts and the kind of match (identical copies / same contents
  with different names / different structure); sections: duplicated subtrees, directories
  whose contents all exist elsewhere, similar directories (top N), duplicated files outside
  duplicated subtrees, duplicates inside duplicated subtrees (B1), hard links and aliases,
  empty files and directories (summary only), errors and unanalyzed paths. Live progress
  (files, bytes, rate, ETA per phase) on stderr.
- **TUI (`pydfm tui`, phase 5a): the first interactive front-end.** A Textual application
  (`python3-textual` 2.1.2, packaged in Debian 13: no npm, no build step, no network surface),
  usable in any terminal, over SSH, and on the host directly against the developer's real
  catalog. Read-only like `report`: it opens the catalog with `PRAGMA query_only`, loads one
  `Analysis` (in a worker, with progress), and every view then works on it by entry index
  (`core.locate()`, `similar()` and `compare()` already do):
  1. overview: the roots (volume, mounted or not, scan time, mode, partial or not), the totals
     (bytes scanned, recoverable, freed by the redundant directories), the issues;
  2. tree browser, in the manner of `ncdu`: the children of a directory with their size, the
     share of their bytes whose contents exist elsewhere (from `Containment`), the bytes their
     deletion would free, a mark when they belong to a group, sortable, computed lazily for
     the directories opened;
  3. duplicate groups, by the sections of `report` (directories, files, duplicates inside
     duplicated directories, unverified candidates), filtered by minimum size, kind and path
     prefix; a group shows its members, their positions and implied copies, and jumps to the
     tree;
  4. redundant directories, with their witnesses and their contents found nowhere else;
  5. "where else is this?" for the selected entry;
  6. similar directories (threshold and limit set in the UI, computed on demand), and the
     differences between two directories (a pair, or two directories marked in the tree).

  Every path is shown escaped by `quote()` and as plain text, never as Rich/Textual markup (a
  name containing `[...]` must not be interpreted: a path shown wrong becomes an integrity
  risk once actions exist). The views stay thin: their data comes from a UI-neutral
  *browsing layer* of the library (plain data, paged and sorted queries, no Textual import),
  which the web UI then serves as JSON (the top-K children plus "other" of the treemap is the
  tree browser's query). No widget holds every row of a large list (10⁶ groups): queries are
  paged. No action before phase 6: no deletion, and no list of paths to delete (F4).
- **Web UI (`pydfm serve`, phase 5b).** Built after the TUI, on its browsing layer (the
  endpoints return that layer's data as JSON); what it adds is mostly visual: the overview
  charts and the similarity graph. A local FastAPI + uvicorn server and a single-page
  application (ECharts for the charts):
  1. volume overview: treemap / sunburst / icicle colored by redundancy (share of bytes that
     exist elsewhere), with level-of-detail (ECharts `visibleMin`, `leafDepth`) and lazy
     drill-down (an endpoint returns the top-K children of a node plus an "other" aggregate:
     the 10⁷ leaves are never sent to the browser);
  2. duplicate groups table, paged and sorted server-side;
  3. side-by-side directory comparison (common, only left, only right; names matched or not);
  4. similar directories: ranked list, and a cluster graph (Sigma.js or Cytoscape.js) limited
     to the top few thousand edges;
  5. "where else is this?" for any file or directory;
  6. later, the cleanup plan builder (rules, preview of the freed bytes, verifier result,
     apply with journal and undo), and scan control with progress (SSE or WebSocket).
- **Security of a local server that can delete files.** Bind to `127.0.0.1`/`::1` only; a
  random per-launch token in the URL, exchanged for an `HttpOnly; SameSite=Strict` cookie (as
  Jupyter does); `TrustedHostMiddleware` restricted to loopback names (DNS rebinding); `Origin`
  check and a custom header on state-changing requests (CSRF), no permissive CORS; destructive
  operations take catalog ids (never client paths) and are re-validated server-side (I8), with
  an append-only audit table.
- **Stack choice.** `python3-fastapi` + `python3-uvicorn` (Debian 13) for the local server,
  and a Svelte single-page application (decision 9) with ECharts. Neither Svelte nor ECharts is
  packaged in Debian 13 (only an old D3, 3.5): the front-end is built at development time with
  npm and only its static files are shipped in the `.deb`, so that the runtime stays
  Debian-only (point to confirm in section 4). FastAPI is the stack of this repository's pyscaff
  templates, but those templates generate multi-user, deployable apps (JWT auth, Alembic,
  PostgreSQL); a local single-user tool needs none of that: reuse their conventions, not the
  templates. NiceGUI and Streamlit are not packaged in Debian 13 (decision 8). The Textual TUI
  (`python3-textual`, packaged) comes first (phase 5a, decision 9 as revised): it needs neither
  npm nor the security of a local server, works over SSH, and settles the browsing layer that
  the web UI then serves.

### 2.8 Dependencies and Debian 13 Packaging (P2)

- **Runtime dependencies: Debian 13 packages only** (decision 8; no PyPI, no `pipx`, no
  `uv`), on Debian's Python 3.13 (decision 10). Core: the standard library (`os.scandir`,
  `hashlib`, `sqlite3`, `concurrent.futures`, `argparse`, `logging`). Optional extras, all in
  Debian 13: `python3-xxhash` (3.2.0, prefilter), `python3-numpy` (2.2.4, columnar analysis),
  `python3-scipy` (1.15.3) / `python3-highspy` (1.10) or `python3-pulp` + `coinor-cbc`
  (planner), `python3-textual` (2.1.2, TUI), `python3-fastapi` (0.115) + `python3-uvicorn`
  (0.32, web server), later `python3-mutagen` (1.47), `python3-acoustid` +
  `libchromaprint-tools`, `python3-pil` (near-duplicates). Not available, hence not used:
  `blake3` (SHA-256 instead), `ortools` (HiGHS or CBC instead), `imagehash` (a dHash is a few
  lines with Pillow + numpy), `datasketch` (not needed), `duckdb` (not needed). Code and
  tests target Debian's versions, which are frozen for the whole Debian 13 cycle.
- **Installation: four procedures, nothing ever required from PyPI** (decision 8, as
  clarified). The README puts first the classic ones, for other users: `pipx install` (or pip in
  a virtual environment) from the Git repository until 4.0 is on PyPI (PyPI only has the
  3.0 development versions of 2016), and, for other developers, an editable installation from
  a clone with the development tools (`pip install -e . --group dev`); both take the build
  backend and the dependencies from PyPI. **The developer, on their machine, and this
  development environment use only the installation with Debian 13 packages** (the developer's
  choice, for security: no code from PyPI): Debian's `pip` in a virtual environment,
  `python3 -m venv --system-site-packages`, then `pip install --no-index --no-build-isolation .`
  (`-e .` for an editable installation). `--no-index` keeps pip away from PyPI (a dependency
  that Debian does not provide fails the installation instead of being downloaded, and pip
  skips its own version check); the build uses Debian's setuptools (a plain `pip install .`
  fetches it from PyPI for its isolated build); the system site packages make the `python3-*`
  packages installed with apt visible. `pip install --user` would need
  `--break-system-packages` (Debian's Python is externally managed, PEP 668). pipx does not fit
  this procedure: Debian's pipx 1.7.1 reinstalls pip from the index in its shared environment,
  on purpose ("no unexpected patches from the OS vendor"), and upgrades it regularly. Last, the
  alternative system-wide installation: a `.deb` built from the repository with `dh-python` +
  `pybuild-plugin-pyproject` (`apt install ./pydfm_4.0_all.deb` pulls the dependencies).
  Checked on 2026-11-30 with Debian 13's pip 25.1.1 and setuptools 78.1.1 (editable included),
  no code change needed.
- **Versions of the requirements:** each one is `~=` the exact version packaged in Debian 13,
  i.e. that version or a later patch release of the same minor version (`black~=25.1.0`,
  `pylint~=3.3.4`...), so that an installation from PyPI gets the versions the code is checked
  with. Not `==`: a Debian stable update bringing a new patch version would break the
  developer's installation, the transitive dependencies would stay free anyway, and pydfm is a
  library too (decision 9). The build backend only has a lower bound (`setuptools>=77`; Debian
  13 has 78.1.1). The versions are updated with each Debian release (the CI on `debian:testing`
  fails once its versions leave the ranges). The development tools form the `dev` dependency
  group (PEP 735: `pip install --group` needs pip 25.1, Debian 13's).
- **CI:** job `check`, Debian packages only (`debian:trixie`): lint, mypy, tests, `.deb`, the
  installation with Debian 13 packages, and `pip install --dry-run --no-index --group dev`,
  which fails if Debian 13 does not satisfy a requirement (transitive ones included); job
  `classic`, everything from PyPI (GitHub's Ubuntu runner, python.org's Python 3.13, and 3.14
  non-blocking): the user installation, then the editable one with the dev group and
  `just check`.
- **Publication on PyPI:** by hand, from the developer's machine, with the Debian packages
  `python3-build` and `twine` (`python3 -m build --no-isolation` in a clean clone of the release
  tag, `twine upload` with a token restricted to the project); publishing from the CI (trusted
  publishing, no token stored anywhere) is documented for later. Both in `docs/developer.rst`.
- **Consequences:** a dependency stays optional where it can (imported only by the feature that
  needs it, with an `apt install` hint, as the TUI of 5a does), since installing it takes root
  in the developer's procedure even when pydfm does not; the static files of the web UI (5b)
  must be package data of the wheel, not only installed by `debian/`. Developers run from the
  source tree with the system interpreter (`just`).
- **Running in a Podman container: not retained** (it was the only way to keep PyPI and
  Python 3.14). With a plain bind mount (`-v /data:/data:ro`), there is no performance cost:
  same kernel, same page cache, the user-namespace mapping is applied by the kernel at access
  time, without any per-file preparation (the benchmarks of 2.9 ran this way). The slow first
  starts proportional to the number of files come from other mechanisms, and two of them are
  *dangerous* for pydfm: the `:U` volume option (recursive `chown` of the mounted tree) and
  SELinux relabeling (`:z`/`:Z`, recursive extended attributes) rewrite every file of the
  host volume, changing ownership or labels and the `ctime` of every file (which would also
  invalidate every cached hash). The other slow starts concern the image, not the data:
  per-user-namespace copies of the image layers with the `vfs` storage driver or old Podman
  versions, the copy-up of a named volume mounted on a non-empty directory of the image, VS
  Code's `updateRemoteUserUID` layer. Other limits: files owned by unmapped host users (root,
  other accounts) appear as `nobody` (65534) inside the container, so pydfm would record
  wrong owners; Podman's default `pids_limit` (2048 here) counts threads; inotify limits are
  shared with the host user; plus the frictions of a desktop tool in a container (command
  lines, container paths, no `/dev/disk/by-uuid`, host Trash invisible). The open-file limit is
  not a constraint (pydfm keeps a few dozen files open; 524,288 allowed here).
- **Reference tools packaged in Debian 13** (to cross-check pydfm's file-level results in
  tests): `rmlint` 2.10.2, `jdupes` 1.28, `fdupes` 2.3.2, `rdfind` 1.6, `czkawka-cli` 8.0,
  `duperemove` 0.11.2 (fclones is not packaged).

### 2.9 Benchmarks (development machine, 2026-11-28)

**Conditions.** Intel i5-12400F (6 cores, 12 threads, SHA and AVX2 extensions), 125 GB of RAM,
Linux 6.12, Python 3.14.10 (Debian's 3.13.5 gives the same hash speeds). Storage: Samsung 990
PRO NVMe → dm-crypt (LUKS2) → LVM → ext4 → overlayfs; no HDD and no SATA SSD reachable from
the devcontainer. No root: cold reads were obtained by evicting each file with
`posix_fadvise(DONTNEED)` (verified on the device counters), but the metadata cache could not be
dropped. Other jobs ran at the same time: figures are best or median of 3–5 runs (±10 %).
Synthetic trees of about 30 files per directory. Estimates are marked *(est.)*. The scripts
lived in the session's scratch directory: batch 2 should version them (e.g. `benchmarks/`) and
rerun them on the real disks.

**Current pydfm, phase by phase** (warm cache, `--nodb`, files of 1–64 KiB):

| Files (directories) | Walk + MD5 | Likeness | All other phases | Peak RSS |
|---|---|---|---|---|
| 10,062 (343) | 0.38 s | 3.5 s | 0.02 s | 33 MiB |
| 30,007 (1,012) | 1.03 s | 32.2 s | 0.1 s | 128 MiB |
| 100,323 (3,382) | 3.54 s | 364 s | 0.9 s | 1,117 MiB |
| 300,012 (10,041) | 10.5 s | stopped (est. 55 min, 6.5 GB) | 0.4 s | 260 MiB before likeness |

Walk + hash is linear (34–37 µs per small file, ≈ 6 µs of which are `stat` calls): about 350 s
and 5 GB for 10⁷ small files with a warm cache *(est.)*, cold I/O on top. The likeness phase is
exactly quadratic (64–69 µs and 126–130 bytes per pair, see E1). The cache: never hits, +55 % /
+75 % of run time, 860 bytes per entry, quadratic clearing (D1, D5, D6).

**Hashing**, CPU only, one thread, in memory (GB/s):

| MD5 | SHA-1 | SHA-256 | SHA-512 | BLAKE2b | SHA3-256 | BLAKE3 (multi-thread) | xxh3-64 / 128 |
|---|---|---|---|---|---|---|---|
| 0.94 | 2.32 | 2.10 | 0.93 | 1.06 | 0.62 | 4.27 (19.2) | 20.9 / 21.0 |

Reading by 4 KiB chunks instead of 1 MiB costs only 3–5 % with MD5.

**Cold reads on the NVMe.** 16 files of 256 MiB (GB/s):

| Threads | 1 | 2 | 4 | 8 | 16 |
|---|---|---|---|---|---|
| read only | 1.41 | 2.68 | 4.17 | 3.85 | 3.66 |
| read + MD5 | 0.56 | 1.11 | 2.15 | 3.73 | 3.45 |
| read + xxh3-128 | 1.37 | 2.46 | 3.84 | 3.78 | 3.68 |
| read + BLAKE3 | ≈ 0.87 | 2.02 | 3.45 | 4.39 | 3.63 |

50,000 files of 64–320 KiB (mean 197 KiB, 9.8 GB), files per second:

| Workers | read only | MD5 | xxh3-128 | BLAKE3 |
|---|---|---|---|---|
| 1 thread | 1,661 | 583 | 1,727 | 1,171 |
| 4 threads | 5,817 | 2,231 | 5,596 | 4,345 |
| 16 threads | 19,031 | 19,124 | 18,791 | 19,106 |
| 32 threads | 18,686 | 18,439 | 19,659 | 18,676 |
| 64 threads | 17,697 | 17,845 | 17,872 | 17,277 |
| 12 processes | 14,750 | 14,184 | 15,013 | 14,491 |

Caveat: with 1 or 4 workers, the per-file latency of MD5 and BLAKE3 (≈ 1.7 ms) is twice what
the read time plus the hashing time predict (≈ 0.8 ms), and higher than with 16 workers:
probably CPU power states (idle cores at 800 MHz between I/Os) or the concurrent jobs. The
low-concurrency figures are to be rechecked in batch 2.

Head + tail (2 × 4 KiB) vs whole file, MD5, files/s: 3,297 vs 567 with one thread; 12,605 vs
19,006 with 16 threads; 20,042 vs 6,230 with 8 processes. Python ceilings per file (warm cache,
same files): one thread does at most 131k `open`+`fstat` or 47k whole reads per second, and
threads stop scaling beyond 4 on such cheap operations; 8 processes reach 469k and 106k.

**Metadata walk** (3·10⁵ files, warm): current code 6.35 µs/file (63 s per 10⁷ files);
`scandir` + one `lstat` 2.71 µs (27 s); 4–8 threads 4.9–5.2 µs (slower); 4–8 processes about
1 µs (≈ 10 s, optimistic: start-up included, counts only).

**RAM at 10⁷ entries** (measured): current dicts 3.05 GiB; tuples `(parent, name, digest)`
2.23 GiB; `__slots__` objects 2.98 GiB (no better than tuples); `array` columns + list of names
1.02 GiB; `array` columns + one names blob 0.52 GiB; numpy columns + list of names 1.26 GiB
(grouping by a 128-bit digest with `argsort`: 18.8 s); SQLite 1.1 GB on disk for about 70 MiB of
RSS (bulk load ≈ 10⁶ rows/s, `GROUP BY digest` 0.93 s, point lookup ≈ 5 µs).

**Prototype of the corrected analysis (2.3)**, reading excluded, one thread: 10⁵ files in
0.1 s (64 MB), 10⁶ in 1.1 s (289 MB), 10⁷ in 17.2 s (2.45 GB).

### 2.10 Proposed Roadmap

Each phase starts with its tests and ends with all of them passing; the order follows the
priorities (integrity, then scale, then comfort).

| Phase | Content | Fixes | Exit criterion |
|---|---|---|---|
| **0. Safety net** (done) | Regression tests for every scenario of the appendix (`xfail` first), oracle and property-based tests, golden reports; modernization and standalone project (2.2: `pyproject.toml`, `src/` layout, `pydfm` entry point, one library API, type hints, `black`, `isort`, `mypy`, `pylint`, `justfile`, own `.devcontainer/`, `CLAUDE.md`/`AGENTS.md`, `.claude/skills/`, CI in `debian:trixie`, `.deb` packaging); removal of the obsolete Debian packaging and of `misc/tools/check`, metadata cleanup, `TODO.md` merged into this plan. | T1–T4, G2, G4, H1, H2, H5, H7, H9 | Every verified defect is an automated test. |
| **1. A correct read-only analyzer** (done) | I1–I5, I7, I9 (error recording and exit statuses); exact directory identities and maximal groups (2.3); the new report (sizes, ordering, kinds of match, errors, internal duplicates, empty items) and JSON output; the quadratic likeness phase and the never-hitting `dbm.dumb` cache are *removed* (replaced in phases 4 and 2); the Tk GUI removed (decision 11); code and docstrings in English. | A1–A8, A10, A11, B1–B3, C1–C5, C7, C8, D1, D3–D7 (by removal), E1 (by removal), E5, E7, E10, F1, F2, F4–F8, G3 (by removal), H4, H6 | All regression and oracle tests pass; never a duplicate claim on incomplete or aliased data. |
| **2. Catalog and incremental scans** (done) | SQLite catalog (2.5), strict cache validation (I6), metadata rescans with the racy rule (2.6), checkpoints and resumable scans, volumes identified by UUID, `scan`/`report`/`where` subcommands with filtering options, a configuration file. | A9, C6, D2, E8, E9, G1, H8 | A rescan of an unchanged tree reads no file content; an interrupted scan resumes. |
| **3. Scale and speed** (done, but the measurements on the real disks) | The I/O funnel (2.3), device-aware concurrency and HDD ordering (2.4), compact memory, large reads, a synthetic 10⁷-file scale test, measurements on the real disks. | E2, E3, E4, E6 | The targets of 2.4 are met on the developer's disks. |
| **4. Similarity and containment** (done) | Directories whose contents exist elsewhere, similar directories through the inverted index, `similar` and `diff` subcommands. | B4, F3, F9 | Bounded time and memory at 10⁷ files. |
| **4b. Ignored entries and atomic units** (decided on 2026-11-30, before 5a; done on 2026-12-01, its optional step 4b.4 included) | 2.3.10: the `[rules]` of the configuration; ignored entries analyzed as if deleted (labelled groups, totals, their reads skipped); atomic units (`.git`...) as single contents, nothing inside them reported by itself; the cache directories of `CACHEDIR.TAG` (`ignore_cache_tags`) as an optional last step. | | The two motivating cases of 2.3.10 give the expected reports, its oracle properties hold, and the rules cost at most 5 % of the analysis at 10⁷ entries. |
| **5a. TUI** | `pydfm tui` (2.7): a UI-neutral browsing layer in the library (paged and sorted queries over a loaded `Analysis`, plain data), then a read-only Textual front-end on it (overview, tree browser, groups, redundant directories, where, similar, diff). Specified (step 5a.0): the specification and the steps after the status of phase 4; steps 5a.1 (the browsing layer), 5a.2 (the skeleton of the application: the command, the load, the overview, the paged lists) and 5a.3 (the tree browser, "where else is this?", copying and opening) done on 2026-12-01, steps 5a.4 (the duplicate groups, the redundant directories and the jumps between views), 5a.5 (the similar directories and the differences, marks included) and 5a.6 (the packaging, the documentation, the measurements on the synthetic tree) on 2026-12-02. Exit criterion not met yet (status of step 5a.6: 9 interactions of 44 over 0.1 s at 10⁷ files, a quit during the loading of the snapshots 2.6 s), and not measured on the developer's largest catalog (`benchmarks/tui.py`, on the host). | | Everything `report`, `similar`, `diff` and `where` give can be found and browsed in the TUI, on the 10⁷-file synthetic tree and on the developer's largest catalog, every browsing interaction answered in under 0.1 s once the analysis is loaded (the computations of `similar` and of a diff in a worker, cancellable, the UI answering meanwhile). |
| **6. Safe actions** (decided on 2026-12-02: before 5b, decision 15; specified the same day, step 6.0: the specification and its steps 6.1 to 6.7 after the statuses of phase 5a, its answers to be confirmed by the developer) | Planner (rules + independent verifier, I8), journal and undo, Trash/quarantine; atomic units never acted upon partially, kept paths and patterns, volatile places (A12), cleaning plans of ignored entries (2.3.10); optional MILP optimizer (step 6.7). Reflink deduplication moved to phase 7, with the hard links (proposed in step 6.0). | A12 | The verifier proves the "never the last copy" invariant on every plan, and that no plan acts inside an atomic unit (made precise in step 6.0). |
| **5b. Web UI** (after phase 6, decision 15) | `pydfm serve` (2.7) on the browsing layer of 5a: the local server and its security, the Svelte single-page application, the overview charts and the similarity graph. | | Usable on the developer's largest catalog. |
| **7. Optional** | Near-duplicate media, fanotify watch mode, btrfs/XFS accelerators, the space-sharing actions (reflink deduplication and hard links, proposed in step 6.0), Rust scan engine if the measurements call for it. | | |

The documentation (H3) is updated at the end of every phase; the README gets its usage section
and an explanation of the detection algorithm with phase 1.

**Status of phase 1 (done, 2026-11-29).** Exit criterion met: every regression test of a
defect of the phase and every oracle property pass (200 examples each, and once 4,000), none
is `xfail` any more but D1/E9 (the catalog, phase 2) and the containment (phase 4).

- *Code* (the defects fixed carry a note in section 1): `scan.py` records the facts (2.3.1)
  in a `Tree` of parallel arrays, one entry per path in preorder (names sorted: the report is
  deterministic), from one walk with an explicit stack: each directory opened with
  `O_DIRECTORY | O_NOFOLLOW | O_NOATIME`, checked by `fstat`, listed by `os.scandir(fd)` with one
  `fstatat` per entry, re-`lstat`'ed after its subtree; roots, aliases and mount points as in
  I1; `read_contents()` hashes every non-empty file once per inode with the I5 protocol
  (SHA-256, 1 MiB reads, byte count). `core.py` computes the content (C), layout (N) and
  physical classes by AHU naming (2.3.3), the positions and groups of 2.3.4, the hard links and
  the empty items; `report.py` formats the text report and the JSON (format 1); `cli.py` gives
  the exit statuses of I9 (130 on Ctrl-C), a top-level handler, progress on stderr. Removed:
  the `dbm.dumb` cache and its four options, the likeness phase, the preliminary count walk,
  `pydfm.file_hash` and `pydfm.database`. The injection points of the tests are real hooks
  (`scan.Hooks`).
- *Tests:* 103 tests and 2 `xfail` (about 13 s); new `test_scan.py` (reads, I5 races, roots,
  mounts, `mountinfo`) and `test_analysis.py` (hard links, sections, labels, empty items,
  escaping, JSON); golden reports regenerated and checked by hand against `tests/data`; the
  scale tests run the analysis of 10⁵ synthetic files in memory and the 1,500 directories that
  made the likeness phase explode (0.5 and 0.25 s).
- *Measured* (10⁵ files, 1.2 GiB, 2,122 directories, warm page cache, this NVMe, one thread):
  scan 0.39 s (3.7 µs per entry), reads 3.8 s (about 300 MiB/s, SHA-256 bound), classes and
  groups 0.29 s, report 0.02 s; peak RSS 119 MiB, i.e. about 1.1 KB per entry (to be reduced
  in phase 3, E6).
- *Choices made within the plan:* every non-empty file is read in full (the funnel is phase 3),
  empty files never (their class is known); "empty" means only empty files and directories,
  recursively, and such items are only counted (top-most ones); symbolic links and special files
  count within their directories but are never groups themselves (a directory of symbolic links
  only is a group, of size 0); a mount point not entered or an alias makes its parents
  incomplete, but only the other issues make the run partial (exit 3); a group is "inside
  duplicated directories" when all its members are (B1's section), so that a group with one
  member outside stays a top-level group; recoverable bytes are `size × (members − 1)`, the
  implied copies being counted by their parents' groups, and hard links leaving the group
  are ignored (exact per-inode accounting: the planner, phase 6); the hash is fixed to SHA-256
  until the catalog records it (phase 2); no `--paranoid` byte comparison (actions, phase 6);
  the CLI keeps the form `pydfm DIRECTORY...` (subcommands: phase 2); no "identical on their
  readable part" section (I2 says "at most"); no `logging` (the issues are data of the
  result).
- *Residual limits found:*
  - **Coarse timestamps.** Linux 6.12 timestamps advance by clock ticks (a few ms): a file
    rewritten with the same size within the tick of its `lstat`, or a directory changed within
    the tick of its listing, keeps its `mtime_ns` and `ctime_ns`, and only the size or byte
    count can reveal it (the tests of these races wait for the next tick). Claims are exact as
    of the scan, which is why phase 2 needs the racy-timestamp rule and phase 6 the re-check of
    every victim right before acting.
  - **Order of the roots with bind mounts** (A1's residual): an inner directory that is the same
    as a root scanned earlier is an alias that poisons its parents; scanning the outer root
    first avoids it. Only with bind mounts, and safe either way.
  - **Recoverable bytes are optimistic with hard links** going out of a group: e.g. a directory
    whose only file is a hard link of a file kept elsewhere is a real duplicate of an
    independent copy, but deleting it frees nothing.
  - The read progress is updated per file (a single huge file shows no progress until done).

**Status of phase 2 (done, 2026-11-29).** Exit criterion met: a rescan of an unchanged tree
reads no file content (the D1/E9 regression test passes, no `xfail` left but containment), an
interrupted scan (Ctrl-C) and a crashed one (killed process) resume from their last checkpoint.

- *Code* (the defects fixed carry a note in section 1): `catalog.py`, the `Catalog` (SQLite
  3.46, WAL, `synchronous=NORMAL`, `STRICT` tables, `user_version` 1 and an `application_id`;
  tables `volume`, `scan`, `root`, `node`, `content`): `scan()` walks with the files of the
  catalog excluded, identifies the volumes, reuses the valid digests, reads the other files
  (I5) with a checkpoint every 2 s and on Ctrl-C, then stores the snapshots in one transaction
  (`wal_checkpoint(TRUNCATE)` at the end); `analyze(paths)` and `locate(paths)` load
  snapshots into a `Tree` and run the analysis of phase 1 on it; `forget(roots)`.
  `volumes.py` identifies a file system by `FS_IOC_GETFSUUID` (Linux 6.5, unprivileged), else
  `/dev/disk/by-uuid`, else by its mount (`mount:TYPE:SOURCE:ROOT:POINT`), a btrfs subvolume
  by its `f_fsid` too, and gives paths inside the file system (mount root + relative path).
  `config.py` (TOML, `tomllib`), `cli.py` (subcommands), `report.py` (scan summary, `where`,
  scan times of the roots, excluded entries, minimum size), `scan.py` (`Excludes` and
  `Status.EXCLUDED`, `Hooks.clock`, names sorted as bytes, devices met, details per entry,
  known digests not read again), `core.py` (`Classes` in `Analysis`, `with_min_size()`,
  `locate()`).
- *Tests:* 177 tests and 1 `xfail` (containment, phase 4), about 29 s (and the `.deb` build,
  whose run of the tests found a directory changed during its scan losing its entries when
  loaded: fixed, with a deterministic test). `run_analysis()` now
  scans into an in-memory catalog and analyzes what it loads, so that every regression and
  oracle test goes through the catalog; a new property checks that the analysis loaded from a
  catalog equals the analysis of the scan in memory on any tree (aliases, overlapping roots);
  new `test_catalog.py` (racy rule, A9 with times restored, interrupted and killed scans,
  moved files per key type, splicing and replacement of snapshots, moves between two scans,
  a volume mounted elsewhere or unplugged, excludes, `locate()`, versions), `test_config.py`;
  `test_cli.py` rewritten for the subcommands; golden reports unchanged but the scan time of
  the root (masked).
- *Measured* (10⁵ files of 0.1–2 KB, 57 MiB, 2,021 directories, warm page cache, overlayfs,
  hence digests keyed by path): first scan 5.5 s, rescan without change 1.8 s (walk 0.5 s,
  digest lookups 0.8 s, snapshot rewritten 0.4 s), `report` and `where` 0.7 s (loading and
  classes 0.57 s), peak RSS 77–143 MiB; catalog 21 MB, about 207 bytes per file (`node` 97,
  `content` 110). Extrapolated to 10⁷ files: about 3 minutes for an unchanged rescan (more
  than the "minute or two" of 2.6) and a 2 GB catalog.
- *Choices made within the plan:*
  - schema (2.5 was a sketch): `node` keyed by (root, path relative to the root with the names
    joined by NUL bytes), `WITHOUT ROWID`, instead of (parent id, name): the key order is the
    preorder of the tree (NUL sorts before any byte of a name), so that loading a root or a
    subtree is one range scan and replacing a subtree one range delete; `content` keyed by
    (volume, inode) where inodes are stable (ext2/3/4, XFS, f2fs), by (volume, 128-bit
    digest of the path) elsewhere, always validated by inode, size and times; the digests also
    in `node` (a snapshot stays consistent when `content` is updated by a later scan); no
    `dir_identity` (directory classes are recomputed in seconds, 2.3.3), no partial digests
    nor hash states yet (the funnel and the three levels of decision 5: phase 3; every file is
    hashed in full, i.e. the "inventory" level);
  - snapshots: a scan replaces the snapshots of the roots it covers (same volume); a scan of a
    directory inside a stored root replaces that subtree in it (*splice*) when its parent is a
    directory entered by that root's scan, otherwise it is stored as a root of its own;
    `forget` removes whole roots only (removing a part of a snapshot would make a directory
    look smaller than it is: a false duplicate);
  - snapshots of different times: loading treats a directory met twice (same volume and
    inode) as an alias (its subtree is left out) and a file inode met twice with another size
    or other times as `changed`: what moved between the scans of two roots (or an inode reused
    after a deletion) is never reported as its own duplicate. Hard links need the same volume,
    inode, size and times;
  - excludes (I2): never stat'ed nor entered, their directories incomplete, not errors (like
    the mount points not entered: no partial status); a pattern without `/` matches names, with
    a `/` absolute paths (`fnmatch`); the files of the catalog are always excluded (I7);
  - racy margin 3 s (`RACY_MARGIN_NS`), checked when a digest is looked up (the time of the
    read is stored with it); the scan time of a root is the start of its scan;
  - a root loaded from the catalog says whether its volume is at its path now (`mounted`):
    otherwise (disk unplugged, or another file system mounted there) its paths are those of
    its scan, shown "not mounted at this path now" in `report` and `where`;
  - `report` and `where` open the catalog with `PRAGMA query_only` (read-write file handle when
    allowed, since read-only connections leave `-wal` and `-shm` files behind): they write
    nothing; paths given are resolved with `realpath` (symbolic links followed, as for roots),
    then found by volume, else by the paths stored (a volume not mounted any more);
  - `pydfm.core.analyze()` stays the library path without a catalog; no `roots` subcommand
    (`pydfm report` lists the roots with their scan times); no CSV nor NUL-separated output
    (F4: JSON covers it, and a list of paths to delete belongs to the plans of phase 6);
  - in the tests, `run_analysis()` uses a clock one hour ahead (`support.SETTLED_NS`) so that
    the files just written are not racy; the tests of the racy rule use the real clock.
- *Residual limits found:*
  - **Moved or renamed files are read again** (I6 finding above); the files of a moved
    directory are not, on ext4/XFS/f2fs.
  - **Unchanged rescans cost about 17 µs per file**: one query per digest lookup and the
    whole snapshot rewritten (phase 3: batched lookups, rewriting only what changed).
  - The `content` table is never purged (rows of deleted files stay, about 110 bytes each);
    the walk of an interrupted scan starts again (only the reads are checkpointed).
  - A file deleted since its scan stays in its snapshot and can be shown as a copy: each root
    shows its scan time, and actions will re-check everything (I8, phase 6).
  - No random re-verification sample at each scan (2.6) and no `--paranoid` yet.

**Status of phase 3 (done, 2026-11-29, except the measurements on the real disks).** Exit
criterion met on this machine only: the funnel reads 17 % of the bytes of a media-like tree,
small files are read at about 15,000 per second cold (four times one reader), the analysis of
10⁷ files takes 49 s and 4.7 GiB; the targets of 2.4 on the developer's disks (HDD, SATA SSD,
NVMe without overlayfs) remain to be measured on the host with `benchmarks/calibrate.py
--scan` (no such disk is visible from the devcontainer), and `pydfm.devices.PROFILES`
calibrated from its output.

- *Code* (the defects fixed carry a note in section 1):
  - `contents.py`, the I/O funnel (2.3.2): size groups among the files of the scan *and* of
    the other snapshots of the catalog (the *externals*: read too when their root is mounted
    at its path and their `lstat` matches their snapshot, their digests then stored in their
    snapshots as well); step 1 reads whole and hashes in full the files of a shared size of
    at most `max(8 KiB, whole_max of their device)`, the larger ones by their head and tail
    (2 × 4 KiB); step 2 hashes in full the files whose size and partial digest match another
    one (and every file of a size where a digest has no partial digest: catalogs of version 1);
    the three modes of decision 5 per root: `preview` (nothing read), `analysis` (the funnel),
    `inventory` (every file), by default `inventory` for the roots inside a directory of
    `[scan] inventory` and on removable disks; a splice keeps the weakest mode of the root.
    Reads in reader *processes* (`forkserver`), by batches of at most 64 files or 16 MiB, at
    most `readers` batches in flight per physical device; a hard disk is read one file at a
    time in FIEMAP order (the inode number when unmapped); fewer than 2,000 files and 256 MiB
    are read in the calling process. The hooks (`before_open`, the clock) run in the calling
    process before a file is handed to a reader, so that the time of a read (racy rule) is
    taken before it.
  - `devices.py`: the kind of storage of a file system from its mount (`/proc/self/mountinfo`
    device number, or the block device mounted for btrfs), `/sys/dev/block`, the `slaves/` of
    LVM, dm-crypt and md, `queue/rotational` and the `nvme` names; the slowest disk sets the
    pace; profiles (readers, whole-read limit): hdd 1 / 2 MiB, ssd 8 / 256 KiB, nvme 16 /
    1 MiB, unknown (overlayfs, network, FUSE) 8 / 256 KiB; the removable flag; `ReadPolicy`
    (`--device-type`, `--readers`).
  - `scan.py`: `read_digests()` (the partial digest computed on the way, `posix_fadvise`
    `SEQUENTIAL` then `DONTNEED`, a stop flag), `read_partial()` (`pread` of the head and the
    tail, `RANDOM`, the I5 checks), `Digests` (32 or 16 bytes and one flag per entry in one
    buffer instead of a dictionary), `Tree.partial`, `Root.mode`.
  - `core.py`: a file without digest is unique when no other file has its size, or its size
    and partial digest; otherwise it is *unverified*: its class is keyed by its size, partial
    digest and name (a candidate), never a duplicate, and so is every directory holding one;
    groups say whether they are `verified`; the unverified files of each root give one
    `not-hashed` issue (a partial analysis); `where` counts the never-hashed files of the sizes
    of the entry (`Location.unverified`, exit 3 when no copy is found). Interning keys are
    bytes (layout: the names in order and the classes), the group finder uses arrays.
  - `catalog.py`: schema version 2 (`node.partial`, `content.partial` and `partial_algo`,
    `content.digest` nullable, `root.mode`), migrated from version 1 by the first scan (its
    roots become inventories); digests looked up by a join with a temporary table; the path of
    each directory in its file system computed once; the externals found by a join with the
    sizes of the scan, leaving out what the scan replaces.
  - CLI and configuration: `scan --mode`, `--device-type`, `--readers`; `[scan] mode` and
    `inventory`; the report counts the files unique without being hashed and the unverified
    ones, and lists the candidates in a section of their own; the scan summary counts the
    heads and tails read, the files not read (unique size, preview) and the files of other
    snapshots read; the progress shows the step.
  - `benchmarks/calibrate.py`: cold reads of a sample of a directory by size class with 1–32
    reader processes, whole and head + tail, and with `--scan` the times of `pydfm scan`
    (both modes), of an unchanged rescan and of a report, into a temporary catalog.
- *Tests:* 204 tests and 1 `xfail` (containment), about 30–40 s. New `test_contents.py`: the
  funnel (files of a unique size never read, heads and tails of 4 bytes, partial digests
  reused), unresolved files unverified and never unique, preview giving candidates then
  upgraded to an analysis, an analysis upgraded to an inventory, inventory directories and
  the mode of a splice, the files of another snapshot read to be compared, an unplugged
  analyzed volume (unverified, `where` counts them) against an unplugged inventoried one
  (exact), the migration of a catalog of version 1, an interruption while reading in
  processes, every device kind giving the same analysis, FIEMAP, failures on every hard
  link, device kinds on a fake sysfs (LVM over two disks, dm-crypt over LVM, partitions,
  removable), the read policy. Two new oracle properties: with heads and tails of 2 bytes and
  contents that differ only by their head, middle or tail, the claims are sound and complete;
  roots scanned one by one into a catalog give the analysis of a scan of all of them (the
  externals); both also passed with 3,000 examples. `test_scale.py::test_analysis_at_scale`
  (10⁵ files by default, `PYDFM_SCALE_FILES=10000000`). `test_cli.py`: a preview then an
  analysis through the command line, the usage errors of the new options; `test_config.py`:
  `mode` and `inventory`. Tests that assumed every file to be read now give their files a
  size twin, or use the inventory mode. The `.deb` builds and its tests pass (with `-d` here:
  this devcontainer lacks `build-essential` and `python3-all`).
- *Measured* (this machine; the devcontainer sees the NVMe through dm-crypt, LVM, ext4 and
  overlayfs, i.e. a device of kind `unknown`, 8 readers; cold = pages dropped by
  `posix_fadvise`, metadata cache warm):
  - funnel, media-like tree (2,000 files of 50 KB–8 MB, 2.7 GiB, 10 % copies, 10 % other
    files of an existing size): the analysis reads 442 files in full (459 MiB, 17 % of the
    bytes, as the model of 2.3.2 predicts) and 428 heads and tails (3.3 MiB), skips 1,355
    files of a unique size, and finds the same 158 groups as an inventory; cold 1.1 s
    against 1.4 s (both dominated by fixed costs at this size);
  - small files, 10⁵ files of 0.1–2 KB (all sizes shared: everything is read): first scan
    8.1 s cold (reads 6.5 s, about 15,000 files/s), 33.6 s with one reader (4,000 files/s);
    unchanged rescan 2.0 s (walk 0.46 s, digest lookups 0.79 s, snapshot rewritten 0.46 s,
    funnel 0.22 s), report 1.0 s, peak RSS 93–102 MiB, catalog 30 MB (path-keyed here);
  - **threads do not scale with small files**: warm, 20,800 files/s with one thread, 5,300
    with 2, 4,200 with 8 (the work per file is Python code under the GIL; a shorter switch
    interval does not help), and cold no better than one; processes do (8: 22,500 files/s
    cold for files under 2 KiB). Hence processes for every read, against 2.4.2;
  - `calibrate.py` on the media tree (processes 1 / 4 / 16): files of 1–16 MiB 954 / 2,617 /
    3,229 MB/s whole, heads and tails 7,900 / 15,200 / 11,600 files/s; under 64 KiB 3,900 /
    8,600 / 6,500 files/s;
  - memory: tree 239 bytes per entry with digests (Digests: 322 before), analysis peak
    481 bytes per entry (747 before the compact keys); 10⁷ synthetic files (10.3·10⁶ entries,
    every kind of hash state): tree 13 s, funnel bookkeeping with nothing to read 14 s,
    analysis 49 s (4.7 µs per entry), text and JSON reports 10 s, peak RSS 4.7 GiB.
- *Choices made within the plan:*
  - partial digest: SHA-256 of the head and tail truncated to 128 bits, not xxh3 (the
    standard library only, and the cost per file is the system calls, not the hash); stored
    with its parameters (`partial_name()`); it only splits groups, never merges them;
  - the funnel works among *all* the snapshots of the catalog ("among the volumes known to the
    catalog", decision 5): a scan reads the files of other roots whose size is that of a file
    scanned, and stores their digests in their snapshots, so that scanning trees one after
    the other gives what scanning them together would;
  - candidates (unverified groups) only among files never hashed, keyed by size, partial
    digest and name: a hashed file of the size of a never-hashed one is not a candidate, but
    its uniqueness is not claimed either (`where`, the `not-hashed` issue);
  - processes rather than threads for every read (measured above), `forkserver` (the default
    of Python 3.14, safe with threads), reads in the calling process for small workloads and
    on hard disks (one reader in disk order);
  - the device profiles come from 2.4.1 and 2.9, not from the developer's disks;
  - `--rehash` reads again what the funnel needs, everything only with `--mode inventory`;
  - `DONTNEED` after every read (2.4.1), even of files that were in the page cache before;
  - "declared removable or backup" (decision 5) is the `[scan] inventory` list and the
    kernel's removable flag.
- *Residual limits found:*
  - **Not measured on the real disks** (see the exit criterion); the cold metadata walk on a
    hard disk (inode-ordered `lstat`, 2.4.3) is not implemented.
  - The metadata walk is one process (about 5 µs per entry here, 50 s per 10⁷), and an
    unchanged rescan costs about 20 µs per file (digest lookups 8 µs on a path-keyed volume,
    snapshot rewritten whole 4.6 µs, funnel bookkeeping 1.4–2 µs): about 3.5 minutes per 10⁷
    files; rewriting only what changed would save about a quarter.
  - Finding the externals scans the whole `node` table (no index on the size): seconds at 10⁷
    rows, even to rescan a small directory.
  - A large file whose head and tail match is read twice (partial, then whole).
  - Names stay one Python string per entry (about 60 bytes), and the walk keeps a dictionary
    of every file inode (hard links).

**Status of phase 4 (done, 2026-11-29).** Exit criterion met (on synthetic trees, as for
phase 3): the analysis of 10⁷ files with the containment takes 54 s (49 s before) and the
similar directories 3.8 s more, with a peak RSS of 4.58 GiB (471 bytes per entry, 481 before);
the containment property of the oracle holds (no `xfail` left).

- *Code* (the defects fixed carry a note in section 1):
  - `core.py`: `ClassIndex`, the entries of every class that has several, in preorder (one
    array sorted by class, with offsets and counts; `first_in`, `count_in` and `outside` by
    bisection); `Containment` (2.3.5): `lost`, `lost_bytes` and `freed` for every entry, each
    content counted at the lowest common ancestor of its copies (a walk up from its first copy
    until the subtree holds its last one), the bytes of each inode at the common ancestor of its
    hard links, then summed up the directories, in one pass over the entries;
    `Analysis.redundant`: the `Redundant` directories (top-most ones whose contents all exist
    elsewhere, or at least 95 % of their bytes, `ALMOST_REDUNDANT`), with their `Witness`es (the
    directories holding most of their copies, at most 3, `WITNESSES`) and their contents found
    nowhere else (`Unique`), from a walk of their subtree that stops at every entry with a copy
    outside; `with_min_size()` filters them too.
  - `compare.py` (new): `similar()`, the pairs of similar directories (`Similar`, `Side`), and
    `compare()`, the differences between two directories (`Comparison`, `Difference`,
    `DiffEntry`).
  - `report.py`: two sections after the duplicated directories (contents all elsewhere, almost
    all elsewhere), `redundant` in the JSON of `report` (a new key of format 1);
    `format_similar()`, `similar_to_json()`, `format_comparison()`, `comparison_to_json()`.
  - `cli.py`: `pydfm similar [--json] [--min-similarity PERCENT] [--min-size SIZE] [--limit N]
    [PATH...]` and `pydfm diff [--json] DIR_A DIR_B`; status 1 when pairs or differences are
    found, 3 when the analysis is partial or some contents are unknown.
- *Tests:* 255 tests, no `xfail` left, about 50 s. Oracle (each property also passed with 2,000
  examples): the containment is exact on plain trees and on any tree (aliases, overlapping
  roots, unreadable directories, symbolic links, special files); the redundant directories are
  exact (their unique contents too), top-most, and none is missed; the similarity of every pair
  reported is the brute-force one, and no pair is nested or of exact copies; the differences
  between two roots are true, and every file of one whose contents the other lacks is shown
  (the run with 2,000 examples found a directory shown as only in B although a file two levels
  below it was renamed from A: fixed, kept as an explicit example). New `test_compare.py` (threshold, size, limit, exclusions, pairs inside copies or inside a
  similar pair, a reorganized tree found by climbing, entries shared by many directories,
  incomplete and unverified sides; identical, renamed, modified, only-a/-b, renamed directories
  and names inside, extra copies, kinds and empty items, unknown contents, overlapping
  directories, `similar` and `compare` agreeing); `test_analysis.py`: the containment (scattered
  copies, exact copies, mutual witnesses, almost redundant, hard links, incomplete and
  unverified directories, unmounted witnesses, JSON, `--min-size`); `test_regressions.py`: B4
  (reorganized pictures, weighting by bytes), F3 (threshold, limit, rounding), F9 (`diff`);
  `test_cli.py`: `similar`, `diff`, their usage errors; `test_scale.py`: near copies of
  directories in the synthetic tree, 60 directories all similar to each other. The golden
  reports of `test1` to `test3` gain the new section (checked by hand).
- *Measured* (one thread, synthetic trees of `test_scale.py`): at 10⁶ entries, classes 2.1 s,
  class index 0.13 s, containment 0.38 s, groups 0.33 s, redundant directories 0.05 s, similar
  directories 0.3 s; at 10.3·10⁶ entries, analysis 54.3 s (5.3 µs per entry), reports 9.6 s,
  similar directories 3.8 s (3,668 pairs), peak RSS 4.58 GiB.
- *Choices made within the plan:*
  - the contents of the containment are the classes of the leaves, as in the oracle (empty
    files and directories, symbolic links and special files included); an entry that is not
    OK, and a file never hashed, is a content of its own (never elsewhere); a hard link
    elsewhere is a copy (the data survives) but frees nothing: `freed` is counted per inode
    (at the common ancestor of all its links, even those that changed during the scan), and a
    directory freeing nothing is not reported (hard-linked snapshots belong to the hard links
    section);
  - reported: the top-most directories (complete, verified, not empty items) all of whose
    contents exist elsewhere and that are not exact copies (groups), then those whose contents
    found nowhere else weigh at most 5 % of their bytes, these contents listed (one entry per
    content; 10 in the text report, all in JSON); fully redundant first, then by decreasing
    bytes freed. Witnesses: each byte is credited to the parent of one copy outside (the first
    one before the directory in preorder, else the first one after it). A copy in a volatile
    place (Trash, cache, snapshot) counts like any other until the rules of phase 6 (A12): the
    witnesses show where the copies are, and the report warns that deleting several redundant
    directories can lose data;
  - similarity: byte-weighted Jaccard index over the multisets of the contents of the non-empty
    regular files of the two subtrees, and containment both ways; files never hashed and entries
    not OK never match; an incomplete directory is compared on its known part and flagged (a
    similarity is never a deletion claim);
  - candidates: an inverted index over the entries of each directory (files by content,
    subdirectories by directory class; empty items, symbolic links and special files left
    out), at most 64 directories per entry (`MAX_SHARING`), at most 2·10⁶ pairs
    (`MAX_CANDIDATES`, the largest contents first); no minimum item size (the 64 KiB of 2.3.6
    would leave source trees out, and the cap of 64 directories already bounds the pair
    updates); a candidate is measured when its smaller side is at least `min_similarity` in the
    other at the first level; then, from each pair measured, the pairs (parent, parent),
    (parent, same) and (same, parent), as long as the sizes allow the threshold and the pair is
    similar or closer; a measure costs the entries of the smaller side (counts in the larger one
    by bisection in the class index);
  - left out: exact copies, a directory and its descendant, a directory and a copy of one of its
    own subdirectories (implied by a group), a pair whose classes were already shown (inside
    copies of duplicated directories), a pair whose parents are similar, a pair under a
    one-sided pair of ancestors at least as similar, and a pair with no more bytes in common
    than a more similar pair of one of its subdirectories; sorted by bytes in common;
  - `similar` is a subcommand of its own rather than a section of `report` (2.7): the threshold
    and the cost are the user's choice; defaults 50 % and 50 pairs;
  - `diff`: a walk by name; identical = the same layout (names included), collapsed; renamed =
    the same contents (relation C) elsewhere in the other directory, not one to one (extra copies
    are renamed too); modified = the same path, two leaves, neither content in the other
    directory; only in A or B = contents found nowhere in the other one, collapsed into their
    directory when nothing of it is there; empty items matched by path only; unknown = entries
    not OK and files never hashed. Status 1 when something differs (like `diff(1)`), 3 when
    something is unknown.
- *Residual limits found:*
  - Similar directories whose files are spread so that no pair of their subdirectories shares
    most of its first-level entries are not found (the candidates); prefix filtering or MinHash
    (2.3.6) if real trees need them.
  - Redundancy is judged one directory at a time (the trap of 2.3.5): mutual witnesses are shown,
    the planner of phase 6 will update the copies after each choice.
  - The containment, the class index and the measures are Python loops (about 0.5 µs per
    entry); `where` does not report the contents of a directory found nowhere else yet.

**Phase 5a: the TUI (specified on 2026-11-29, step 5a.0; steps 5a.1 to 5a.3 done on
2026-12-01, steps 5a.4 to 5a.6 on 2026-12-02, their statuses after the steps; the exit
criterion not met yet, and not measured on the developer's largest catalog: see the status of
step 5a.6).** What it
shows is in 2.7; how it is built is specified below, in steps that each fit one session and end
with all checks passing (`just lint`, `just mypy`, `just test`, `just deb`), this plan updated.

*Prerequisite (the developer, on the host: no root in the container):* rebuild both devcontainer
images. Their `Containerfile`s (`apps/pydfm/.devcontainer/` and the meta repo's
`.devcontainer/`) now install `python3-textual` 2.1.2 (its dependencies: `python3-rich`
13.9.4, `python3-markdown-it`, `python3-mdurl`, `python3-pygments`, `python3-platformdirs`,
`python3-typing-extensions`). Step 5a.1 does not need it (no UI import); 5a.2 and the next ones
do (pylint, mypy and the tests import Textual). Neither `python3-pytest-asyncio` (`App.run_test()` runs under a plain
`asyncio.run()`: checked) nor `pytest-textual-snapshot` (not packaged) is needed.

*Open questions of 5a.0, settled (the proposed answers adopted, and the simplest one for the
selection; to be confirmed by the developer):*
- **Load time:** no cache of the analysis in 5a (a new integrity surface, stale results); the
  analysis is loaded in a worker behind a progress screen, and its time and memory are measured
  in 5a.6 on the developer's largest catalog before anything else is decided.
- **Read-only:** the catalog is opened with `query_only`; no scan, no `forget`, and nothing
  written at all (no cache, no log, no state file); scans stay in the CLI.
- **Selection:** the paths of the command line only, as for `report` (the whole catalog without
  any); to see another selection, or a scan made meanwhile, quit and start again. "Where else is
  this?" searches the selection (the whole catalog when no path is given, as `where` does), and
  says so; "elsewhere" in the figures and flags means elsewhere in the selection too.
- **Outside interactions:** copying a path (OSC 52) and opening a directory in the file manager
  (`xdg-open`), as explicit keys, with the safety rules given below.
- **Display:** binary units (`report.format_size()`), percentages rounded down as in the report
  (100 % only when complete), every finding shown by figures and flag letters (colors only
  repeat them), a terminal of at least 80 × 24 (below, a notice replaces the views until the
  terminal grows).
- **Exit criterion, made precise:** "every interaction under 0.1 s" applies to browsing
  (opening, paging, sorting, filtering, jumping, "where else"), at 10⁷ entries, the query of the
  browsing layer and the filling of the table (9 ms for 200 rows) included. The computations
  whose cost grows with what they compare (the analysis itself, `similar`, a diff) run in a
  worker: the UI keeps answering within 0.1 s, shows their progress, and Escape cancels them.

*Facts checked in the sources of Textual 2.1.2 and by measurements (scratch, 2026-11-29):*
- Ctrl-C does not quit by default: `App.BINDINGS` quits on Ctrl-Q and only notifies "press
  ctrl+q to quit" on Ctrl-C, and `Screen` binds Ctrl-C to copying the selected text. The TUI
  binds Ctrl-C to quitting with `priority=True`.
- A `str` in a `DataTable` cell is parsed as markup (`default_cell_formatter()` calls
  `Text.from_markup()`), every notification too (`notify()` has no `markup` flag, toasts call
  `Text.from_markup()`), and `Static` and `Label` by default. Paths therefore go only into
  `rich.text.Text` objects (checked: a name `[b]x[/b]` stays literal), never into a
  notification.
- Thread workers run in the default executor of the event loop (`run_in_executor(None, ...)`):
  they cannot be interrupted, and leaving the app waits for them. Long computations poll for
  cancellation through their progress hook (below), otherwise quitting during a one-minute load
  would wait for its end.
- `App.copy_to_clipboard()` sends OSC 52 with `text.encode("utf-8")`: a path holding
  undecodable bytes (lone surrogates) would raise.
- A SQLite connection is bound to the thread that opened it: the loading worker opens its own.
- `App.run_test(size=...)` and its `Pilot` work in a plain test through `asyncio.run()`; a
  headless `DataTable` takes 9 ms to fill (`add_rows()`) with 200 rows of `Text`, 41 ms with
  1,000. Available and used: `App.MODES` and `switch_mode()` (one stack of screens per view),
  `push_screen()`, the help panel (`action_show_help_panel()`), `App.exit(return_code=...,
  message=...)`, `ENABLE_COMMAND_PALETTE`; `DataTable` binds Up, Down, Page Up, Page Down,
  Ctrl-Home, Ctrl-End, Home, End, Left, Right and Enter (the tree rebinds Left and Right).
- At 10⁷ files (the realistic tree of `test_scale.py`: 10.3·10⁶ entries, 804,798 groups,
  analysis 52 s, peak RSS 4.6 GiB): `locate()` takes 0.43 s (it scans every entry); the 333,333
  children of the root are listed in 12.5 ms, sorted by a key array in 75 ms (199 ms with tuple
  keys), their first 200 selected by `heapq.nlargest()` in 13 ms; filtering the groups by size
  takes 152 ms over the `Group` objects, 25 ms over an array; `compare()` of two small
  directories takes 27 ms (`_Measure` copies two arrays of the whole tree).

*Browsing layer (`src/pydfm/browse.py`, step 5a.1).* Plain data and indices of entries of
`analysis.tree`, no UI import: the web UI (5b) serves the same queries as JSON. A `Browser` is
built once per analysis (after `with_min_size()`), in O(N) with progress: the sizes of the
incomplete subtrees (a dictionary: the other entries use `classes.bytes` and `classes.files`),
the group of every content class (an `array` over the classes), the sections as ranges of
`analysis.groups` (they are sorted by section first), per section the sorted entries of the
members with their groups (filter `under`), arrays of the sizes and `names_differ` of the groups
(filters), the redundant directory of each entry concerned. Its queries:

    PAGE = 200
    ORDERS = ("size", "unique", "freed", "dup", "name")
    SECTIONS = ("directories", "files", "inside", "unverified", "hard-links")

    @dataclass(frozen=True)
    class Page(Generic[T]):    # a page of a list
        rows: tuple[T, ...]
        offset: int
        total: int             # the rows of the whole list

    @dataclass(frozen=True)
    class Item:                # an entry and its figures (the rows of the tree browser)
        entry: int
        name: str              # a root: its real path
        kind: str              # core.KIND_NAMES
        status: str            # "ok", or the kind of its issue (unreadable, alias, excluded...)
        state: str             # as Location.state: ok, incomplete, unverified, empty,
                               # not-compared
        size: int              # bytes of its regular files as scanned (every status, hard
                               # links once per path)
        files: int
        unknown: int           # bytes of the files whose contents are not known (status not OK)
        unique: int            # bytes found nowhere else in the analysis, which deleting it
                               # loses (Containment.lost_bytes; a file that is OK: its size
                               # when no other entry has its contents, or when never hashed)
        lost: int              # contents found nowhere else (Containment.lost: files, symbolic
                               # links, special files, empty directories; a file: 0 or 1)
        freed: int             # bytes that deleting it frees (Containment.freed; a file: its
                               # size when it is OK and no other link of its inode is analyzed)
        copied: bool           # an independent copy of the whole entry exists (Location.found)
        group: int | None      # its group in analysis.groups, when listed
        redundant: int | None  # its place in analysis.redundant
        mounted: bool          # whether its root is at its path now

    @dataclass(frozen=True)
    class Total:               # the children out of a page (the "other" of a treemap)
        count: int
        size: int
        files: int
        unknown: int
        unique: int
        freed: int

    @dataclass(frozen=True)
    class Listing:
        directory: Item
        page: Page[Item]
        rest: Total

    @dataclass(frozen=True)
    class Section:             # as the headers of the report
        name: str
        count: int
        bytes: int             # recoverable bytes (hard links: their size)

    @dataclass(frozen=True)
    class Where:               # Location (its state is item.state), its copies paged
        item: Item
        unverified: int
        copies: Page[Copy]

    class Browser:
        analysis: Analysis
        def __init__(self, analysis: Analysis, *, hooks: Hooks = NO_HOOKS) -> None: ...
        def roots(self) -> tuple[Item, ...]: ...                # the roots scanned
        def item(self, entry: int) -> Item: ...
        def parents(self, entry: int) -> tuple[int, ...]: ...   # its root first
        def entry_of(self, path: str) -> int | None: ...        # a path of analysis.tree
        def children(self, entry: int, *, order: str = "size", offset: int = 0,
                     limit: int = PAGE) -> Listing: ...
        def sections(self) -> tuple[Section, ...]: ...
        def groups(self, section: str, *, min_size: int = 0, names: str = "any",
                   under: int | None = None, offset: int = 0, limit: int = PAGE
                   ) -> Page[int]: ...
        def members(self, group: int, *, offset: int = 0,
                    limit: int = PAGE) -> Page[Member]: ...
        def group_of(self, entry: int) -> tuple[int, int] | None: ...
        def redundant(self, *, under: int | None = None, offset: int = 0,
                      limit: int = PAGE) -> Page[int]: ...
        def where(self, entry: int, *, offset: int = 0, limit: int = PAGE) -> Where: ...
        def issues(self, *, offset: int = 0, limit: int = PAGE) -> Page[Issue]: ...
        def similar(self, *, min_similarity: float, min_size: int,
                    hooks: Hooks = NO_HOOKS) -> tuple[Similar, ...]: ...
        def compare(self, first: int, second: int, *,
                    hooks: Hooks = NO_HOOKS) -> Comparison: ...
        def differences(self, comparison: Comparison, *, change: str | None = None,
                        offset: int = 0, limit: int = PAGE) -> Page[Difference]: ...

- `children()`: by decreasing figure (`dup` is the share of the bytes that have another copy,
  inside or outside: `(size - unknown - unique) / size`), `name` in the order of the tree
  (names as bytes), ties in the order of the tree; the first page by `heapq.nlargest()`, the
  others from the whole order, sorted once (a stable sort on a key array: 88 ms for the 333,333
  children of the synthetic root at 10⁷) and kept for the last 8 directories, so that the next
  pages cost O(page): a directory of c children costs O(c log c) once per order, under 0.1 s up
  to about 3·10⁵ children. `rest` sums the figures of the children out of the page (the
  `unique` and `freed` of the whole can be more: a content in two children is unique to their
  parent).
- `groups()`: indices of `analysis.groups` in the order of the report (of
  `analysis.hard_links` for `hard-links`), filtered by size per copy, names (`any`,
  `identical`, `differ`) and `under` (a member inside that directory); the last list filtered
  is kept, so that paging costs O(page). `members()`: the members of a group, paged (a set of
  hard links is shown from `HardLinks` itself). `group_of()`: the group listed for the contents
  of the entry, else the one of its nearest ancestor (an implied copy inside a duplicated
  directory), with the entry whose group it is.
- `redundant()`: indices of `analysis.redundant` (inside `under`).
- `where()`: the answer of `locate()`, paged; it costs the page, plus the subtree of the entry
  when some files of the analysis were never hashed (the count of `Location.unverified`): the
  TUI then runs it in a worker for a subtree of more than 10⁵ entries.
- `similar()` and `compare()`: the functions of `compare.py`; the similar pairs are kept per
  threshold and minimum size (the limit of the view only slices them, as the CLI does), the
  last 4 comparisons too. `differences()`: those of a comparison, of one kind of change, paged.

*Library changes (5a.1):*
- an `entry` field (the index in `analysis.tree`, `field(compare=False)`: analyses keep
  comparing by paths) in `Member`, `Redundant`, `Witness`, `Unique`, `Copy`, `Side` and
  `DiffEntry`, and `entries` in `HardLinks`: the views jump from them to the tree. The JSON
  formats do not change;
- `locate()` takes the copies from `ClassIndex` instead of scanning every entry (the same
  result, in scan order): `pydfm where` gains it too;
- progress hooks (`Hooks.progress`) in `Catalog.load()` and `Catalog.analyze()`, `analyze_tree()`,
  `Browser()`, `similar()` and `compare()`: new phases `load`, `analyze`, `browse`, `similar` and
  `compare`, the work done in `entries` and its total in a new field `total` when known (0
  otherwise; `step` numbers the passes of `analyze`), called at least every 10⁵ entries; a
  callback may raise to cancel (the TUI raises its own exception): it goes through, nothing is
  written, the catalog stays as it was.

*Tests of 5a.1 (`tests/test_browse.py`, the oracle, `test_scale.py`):* hand-made trees for every
figure and flag (incomplete, unverified, empty items, hard links inside and outside a
directory, symbolic links, an unmounted root); properties: the `size`, `files` and `unknown` of
a directory are the sums of those of its children, its `unique` and `freed` at least those sums,
and `unique`, `lost` and `freed` equal the containment of the oracle; in every order, a
sequence of pages lists every child once, sorted as specified, and `rest` totals the others;
the pages of a section are its groups in the order of the report, and each filter equals a
brute-force filter over the `Group` objects (`under`: by path); `where()` equals `locate()` as
it was (the entries of the same class, in scan order); the group of `group_of()` holds the
contents of the entry or of an ancestor. In `test_scale.py`, at `PYDFM_SCALE_FILES`: the time of
`Browser()` and the memory it adds (expected: a few bytes per entry, its arrays being per class
and per member), then the time of each query (the root's children in every order, page 2 and the
last page, every section with and without filters, `where` of a file and of the root,
`redundant`, `group_of`): asserted with margins at 10⁵, printed at 10⁷ (under 90 ms each for
the exit criterion).

*The application (`src/pydfm/tui.py`, steps 5a.2 to 5a.5):*
- **Command:** `pydfm tui [--catalog PATH] [--config PATH] [--min-size SIZE] [PATH...]`, with the
  selection and the minimum size of `report` (the `min_size` of the configuration included).
  Textual is imported only by this subcommand (`cli` imports `pydfm.tui` in it): when it is
  missing, `pydfm tui: error: the TUI needs Textual (apt install python3-textual)` and status 2.
  Status 2 too when standard input or output is not a terminal, and when the catalog is missing
  or cannot be opened (checked before the screen is taken over; the worker opens it again in its
  own thread). Status 0 after quitting, 2 after an internal error, whose traceback is printed
  once the terminal is restored (`App.exit(return_code=2, message=...)`; never 1, which means
  "found").
- **Loading screen:** `Catalog.analyze()`, `with_min_size()` and `Browser()` in a thread worker,
  showing the phase, the entries done, a bar when the total is known, and the time elapsed; the
  catalog is closed once loaded (the analysis is self-contained). Quitting during the load
  cancels the worker through its hook: the app exits within a second.
- **Views** (Textual modes, each with its own stack of screens; the footer shows the main keys):
  1. *Overview:* the roots (path, status, scan time, partly rescanned, mode, mounted or not);
     the counts of the head of the report; the findings: each section of groups with its count
     and its recoverable bytes ("up to"), the redundant directories (count, bytes freed, "each
     judged alone"), the hard links, the empty items (counts only, as in the report); the
     issues by kind, then all of them, paged (kind, path, detail). Enter opens a root in the
     tree, a finding in its view, the entry of an issue in the tree (when it is one).
  2. *Tree:* the children of the current directory (above the roots: the roots), in the manner
     of `ncdu`. Columns: Size, Unique, Freed, Dup, Flags, Name (`/` after a directory,
     ` -> target` after a symbolic link, the status of an entry that is not OK); above them,
     the path and the figures of the directory, and the order.
  3. *Groups:* fields for the section (with its count), the minimum size, the names (any,
     identical, differ) and "under the directory of the tree"; columns Recoverable, Size,
     Copies (+ implied), Files, Names, first member. Enter: the screen of the group (its
     members with their hard links and mounted state, its implied copies, verified or
     candidate); the section of hard links lists the paths of each set of links.
  4. *Redundant:* a field "under the directory of the tree"; columns Freed, Size, Unique (0 when
     fully redundant), Witnesses, Path. Enter: the screen of the directory (its witnesses with
     their bytes and mounted state, the other witnesses, its contents found nowhere else with
     their kind and size, and the warning that deleting several of them can lose data).
  5. *Similar:* fields for the minimum similarity (50 %), the minimum size (that of the
     selection) and the limit (50, 0 for all); Enter in a field computes the pairs in a worker
     (progress, Escape cancels); rows of two lines (A, then B): Similarity, Shared, share of A
     in B and of B in A, paths. Enter: the differences of the pair.

  Screens pushed on the current view (Escape returns): *group*, *redundant directory*, *where*
  (the path, kind, state, size and files of the entry, the files elsewhere never hashed of its
  sizes, then its copies: path, same data, names differ, mounted), *differences* (the two sides
  as rows, the similarity, the bytes shared and identical; a field for the kind of change: all,
  renamed, modified, only in A, only in B, unknown; rows: change, size, path in A, path in B;
  computed in a worker).
- **Keys:**

  | Keys | Where | Action |
  |---|---|---|
  | `1` to `5` | everywhere | the views: overview, tree, groups, redundant, similar |
  | Escape | everywhere | close the screen on top, cancel the computation running, or leave a field |
  | `q`, Ctrl-C, Ctrl-Q | everywhere (`q` outside a field) | quit |
  | `?`, F1 | everywhere | the keys of the view (help panel) |
  | Tab, Shift-Tab | views with fields | between the fields and the list (Enter in a field applies it) |
  | Enter | a row | open it: a directory (tree), a file (where else), a finding, a group, a redundant directory, a pair |
  | Right; Left, Backspace | tree | into the directory; up to its parent |
  | `s` | tree | the next order: size, unique, freed, dup, name |
  | `[`, `]` | groups | the previous, the next section |
  | `t` | a row naming an entry | show it in the tree |
  | `w` | id. | where else is it? |
  | `g` | id. | its group (or that of the duplicated directory holding it) |
  | `m`, `M` | id. | mark a directory for a diff; clear the mark |
  | `d` | id. | the differences between the marked directory and this one (neither inside the other) |
  | `c` | id. | copy its path |
  | `o` | id. | open its directory in the file manager |
  | `b` | differences | apply the keys of the entry to the other side |
  | Ctrl-Home, Ctrl-End | a list | its first, its last page |

  The rows naming an entry: the roots and issues of the overview, the tree, the members of a
  group, the redundant directories, their witnesses and contents found nowhere else, the copies
  of an entry, the sides of a diff and its differences (the side in A when there is one, else in
  B; `b` switches). In a field, the printable keys are the field's.
- **Display:** every path goes through `quote()` into a `Text`, never markup; a path too long for
  its column loses its beginning (`…/end/of/it`), and a line under every list shows the whole
  path of the highlighted row (wrapped), its kind, and its state or status in words
  ("unreadable: Permission denied", "not mounted: the path of its scan", "3 contents found
  nowhere else, 1.2 MiB"). Flags, at fixed positions: `=` an exact copy exists (`copied`), `*`
  every content exists elsewhere (`lost` is 0, complete, verified, not empty: deleting it loses
  nothing as of the scans), `R` a redundant directory of the report, `!` incomplete (the figures
  are those of the known part), `?` unverified (files never hashed), `e` empty item. Colors only
  repeat the flags; the command palette is disabled.
- **Lists:** a `PagedTable`, a `DataTable` holding one page (`PAGE` rows) of a query: moving
  past its end or its beginning loads the next or the previous page, and a line says "rows
  201–400 of 804,798". No widget holds a whole list.
- **Outside interactions:** `c` copies the path of the entry (OSC 52) only when
  `path.isprintable()` (no control or invisible character, no undecodable byte): otherwise the
  copy is refused, saying why (a copied path must be the exact path, and a newline in it would
  run a command when pasted into a shell); the message also says that some terminals ignore
  OSC 52. `o` opens in the file manager the directory of the entry (itself, or the parent of a
  file: never a file, which an application could modify) with `xdg-open` (an argument list, no
  shell, detached, its output discarded), only within a graphical session (`DISPLAY` or
  `WAYLAND_DISPLAY`), when the root of the entry is mounted and the path is still a directory:
  otherwise refused, saying why.

*Tests of the application (`tests/test_tui.py`, skipped when Textual is missing):* through
`App.run_test()` at 80 × 24 and 120 × 40, assertions on the data of the widgets (the `Text` of
the cells, the cursor, the stack of screens), never on screenshots, over small hand-made trees
scanned into a scratch catalog. The command: `--help`, Textual missing (its import made to
fail), no terminal, no catalog. The load: its progress, quitting with `q`, Ctrl-C and Ctrl-Q
during the load and after it (the app exits within a second), an internal error (status 2, its
message). Each view shows what the library answers (the sections of `to_json()`, `locate()`,
`similar()`, `compare()`), each key does what the table says, each jump lands on the right
entry; the page boundaries of a directory of 450 children; the names `[b]x[/b]`, `a\nb`, with
undecodable bytes or wide characters, shown literally and escaped; copying and opening refused
when they must be (`copy_to_clipboard()` and `subprocess` replaced); the notice below 80 × 24.

*Steps:*
- *5a.1 Browsing layer and library changes*, as above (no Textual), with what phase 4b adds
  (2.3.10, decision 14): the ignored entries and the atomic units in the rows (their state and
  flags), and the rules in effect in the overview.
- *5a.2 Skeleton:* the `tui` subcommand, the app, its loading screen, the overview, quitting,
  the `PagedTable`; `python3-textual` in the CI (`ci.yml`); the tests of the command and of the
  load.
- *5a.3 Tree browser and "where else is this?",* with copying and opening.
- *5a.4 Duplicate groups and redundant directories,* and the jumps between views.
- *5a.5 Similar directories and differences,* marks included.
- *5a.6 Finish:* Debian packaging (`Recommends: python3-textual` in the single binary package:
  decision 11 allows it, and apt installs the recommended packages by default;
  `python3-textual <!nocheck>` in `Build-Depends`, so that the TUI tests run during the build),
  man page (with the keys), README and `CLAUDE.md`; measurements of the exit criterion on the
  10⁷-file synthetic tree (the queries, the load, the memory), then on the developer's largest
  catalog (on the host: the load time, the RSS, a few interactions timed).

*Residual limit found while specifying:* `freed` (in the report and in the TUI) counts the bytes
of a file as freed when no other link of its inode is among the entries analyzed, but the scan
does not keep `st_nlink`: a hard link outside the trees analyzed (another root never scanned,
or a path excluded) is not seen, and the bytes are not freed. To fix with the exact per-inode
accounting of the planner (phase 6).

**Status of step 5a.1 (done, 2026-12-01).** The browsing layer and the library changes, as
specified above, with what phase 4b adds; no Textual import. 337 tests (23 new), about 85 s.
- *Code:*
  - `browse.py` (new): `Browser(analysis, hooks=)` and its queries as specified, with `Item`,
    `Total`, `Listing`, `Page`, `Section`, `Where`, `PAGE`, `ORDERS`, `SECTIONS`, `NAMES`,
    `CHANGES`. Built in O(N) (phase `browse`): the prefix sums of the sizes of the entries (the
    size of any subtree in O(1)), the kinds as bytes (the files of a subtree counted in C), the
    files not OK and the prefix sums of their sizes (`unknown`), the group of every content
    class (`array("i")` over the classes), per section its groups, their sizes and names, and
    its members sorted by entry with their groups (`under`), the redundant directory of each
    entry concerned. `children()`: the first and the last `WINDOW` (2,000) rows of an order
    selected with a heap (`nlargest`, `nsmallest` from the end: stable), the pages between them
    from a sort kept for the last 8 directories; `groups()` filters in one pass over the
    groups of the section (or over those with a member below `under`: a set of the groups of
    the members in the range, or every group of the section when the range holds them all);
    `where()` counts the files never hashed of the sizes of the entry from a counter of their
    sizes and the sorted links through which they are compared (the subtree of the entry, not
    every file never hashed); `similar()` and `compare()` kept for the last 4 keys; the
    caches are per query, safe for a worker and the UI thread.
  - `core.py`: the `entry` fields (keyword-only, `compare=False`) of `Member`, `Redundant`,
    `Witness`, `Unique` and `Copy`, `HardLinks.entries`; `locate()` from
    `ClassIndex.entries()`, its state, same data and copies shared with the browser
    (`state_of()`, `holds_same_data()`, `copy_of()`); `Containment` gives the figures of every
    entry: for a file, a symbolic link or a special file, `lost` 1 and `lost_bytes` its bytes
    when it is a content of its own, `freed` its size when it is a file OK without another link
    analyzed (the figures of the directories unchanged); the progress of `analyze_tree(hooks=)`
    (phase `analyze`: every loop over the entries, the classes or the groups is a pass, 25 of
    them without ignore rules).
  - `scan.py`: `Progress.total`; `Steps` (passes reported at their start and every
    `PROGRESS_STEP` items or so, the loops iterating `steps.range()` or `steps.each()`: without
    hook, the plain iterables, nothing counted) and `NO_STEPS`; `files_to_hash(steps=)`.
    `rules.py`: `Masks(steps=)` (the names searched, the candidates, the paths);
    `IgnoredDirectory.entry`. `compare.py`: `Side.entry`, `DiffEntry.entry`, `similar(hooks=)`,
    `compare(hooks=)`. `catalog.py`: `load(hooks=)` and `analyze(hooks=)` (phase `load`: the
    nodes loaded, total unknown, then the digests counted).
- *Tests:* `test_browse.py`: hand-made trees for every figure and flag (copies, hard links
  inside and outside a directory, a symbolic link, empty items, an unreadable file and
  directory, a preview, ignored entries and units, a root not mounted), the pages of a
  directory of 450 children in every order and window, errors, paths and parents, the similar
  pairs and comparisons kept, the entries of the objects of an analysis; two properties
  (Hypothesis): on any trees with hard links (and an overlapping root), the figures equal the
  oracle's (`Forest.entry_containment()`, new: per entry, hard links as copies), the sums of
  the children, the pages in every order (with `WINDOW` 2,000 and 3) and their rests, the
  sections and every filter against brute force, the redundant directories below each
  directory, `where` against `locate` and `locate` against the brute-force copies, `group_of`;
  in previews under rules (files never hashed, some first met in an ignored entry), `where`
  counts the files never hashed as `locate` does, and the figures add up. The progress of
  every phase (passes from 1, each starting at 0, at most `2 * PROGRESS_STEP` between reports,
  within their totals; the results unchanged), and its cancellation in each phase (the
  catalog, open read-only, byte for byte as it was). `test_scale.py`:
  `test_browser_at_scale`. Three deliberate mutations (ties of the first pages, `freed` of a
  linked file, the count of the files never hashed) are each caught.
- *Measured* (10.3·10⁶ entries, one thread, four runs): `Browser()` 2.2 to 2.9 s, +14 to 18
  bytes per entry (8 for the prefix sums, 4 per class, 1 for the kinds, 8 per member); every
  query of `test_browser_at_scale` under 90 ms: the first page of the 333,333 children of the
  root 55 to 76 ms (its children listed and their figures computed, by size or dup), the other
  orders 22 to 26 ms, page 2 and the last page 25 to 27 ms (101 to 126 ms with the whole sort
  first specified), the groups of a section filtered by size and names 31 ms (79 ms in two
  passes in C, 47 ms in one in Python: kept), under the root 0 ms (428 ms before the
  shortcut), `where`, `group_of`, `entry_of`, `redundant` a few ms. The hooks cost nothing
  measurable (10⁶ entries: ±3 %). The latency of a cancellation, the longest time between two
  reports of a phase: 0.3 s in the passes of Python loops, 0.9 s at worst in an operation in
  C (the sort of the groups 0.9 s, the statistics of the entries 0.7 s, the sorts of the
  classes and of the members 0.5 s), up to 1.3 s with a full collection of the garbage
  collector (about 1 s at 10⁷ entries, during the passes allocating the most); with
  `gc.disable()`, no such pause, and the analysis takes 55 s instead of 58 to 66 s.
- *Choices made within the plan (to confirm):*
  - `size` and `files` are physical (every regular file at or below the entry, every status, the
    ignored ones included: the sums of the children, as in `ncdu`); `ignored` and
    `ignored_bytes` (all the bytes of an ignored entry) are part of them; `unknown` leaves out
    the ignored files; `dup` is computed over the bytes compared, `(size - ignored_bytes -
    unknown - unique) / (size - ignored_bytes)`, 0 without bytes compared (an ignored entry);
    an entry strictly inside a unit has no `unique` nor `lost` (no content of its own: the unit
    is), its `freed` stays physical;
  - the sizes of the subtrees from prefix sums (8 bytes per entry) rather than `classes.bytes`
    and a dictionary of the incomplete subtrees: since phase 4b, `classes.bytes` leaves out the
    ignored bytes, and the prefix sums are exact for every entry, whatever its state;
  - the figures of the files (`unique`, `lost`, `freed`) come from `Containment`, extended to
    every entry (no memory, the same loop), rather than from the browser;
  - the first and the last pages of an order are selected with a heap (`WINDOW`), not taken
    from the whole order sorted at the second page as specified: a sort of 333,333 children
    takes 100 to 126 ms here (88 ms estimated), so only the pages between them sort, once;
  - `groups(under=)`, `redundant(under=)`: the directory itself included (at or below it);
    the names filter does not apply to the hard links (every set listed);
  - `group_of()` of an ignored entry is none (never a copy), without climbing;
  - `issues()` in the order of the report (the errors, the mount points, the entries
    excluded, each by path);
  - added to the specification: `Browser.path()`, `issue_kinds()` (the overview's "issues by
    kind"), `Item.detail` (the line of the status in words), `Item.target` (` -> target`),
    `Item.ignored`, `ignored_bytes`, `unit` and `inside_unit` (phase 4b), `Total.ignored_bytes`,
    `IgnoredDirectory.entry` (the overview jumps to the directories holding ignored entries);
  - progress: `entries` counts the items of the current pass (entries, classes, groups, pairs);
    fewer than `PROGRESS_STEP` items of a known number are counted when the loop takes them
    (reports at most every `2 * PROGRESS_STEP` items); the loading's total is not known (a
    count of the nodes would cost a scan of them);
  - `HardLinks.entries` and the `entry` fields are required keyword arguments (no default: an
    object of an analysis always knows its entry); the JSON formats do not change.
- *Residual limits:* a few operations in C report nothing while they run (the sorts of the
  classes, of the groups and of the members, the statistics of the entries: up to 0.9 s at
  10⁷ entries), nor the full collections of the garbage collector (about 1 s): quitting during
  a load can wait 1.3 s instead of the second planned (5a.2 may freeze or disable the
  collector while it loads, which also makes the analysis faster); `entry_of()` scans the
  children along the path (12 ms in the root of 333,333 children); the pages in the middle of
  the order of a directory of 333,333 children sort them once (about 0.1 s); `where()` with
  files never hashed costs the subtree of the entry (the TUI runs it in a worker beyond 10⁵
  entries, as planned).

**Status of step 5a.2 (done, 2026-12-01).** The skeleton of the application, as specified
above: the `tui` subcommand, the application, its loading screen, the overview, quitting, the
`PagedTable`; `python3-textual` in the CI. 365 tests (28 new), about 100 s.
- *Code:*
  - `tui.py` (new). `TuiApp`: the Textual modes `loading` (the default one, removed once
    loaded) and `overview`; the keys `q`, Ctrl-C and Ctrl-Q (priority bindings), `?` and F1
    (the help panel), Escape (closes it, or a screen pushed on a view), `1` (disabled during
    the load); no command palette. Its thread worker opens the catalog read-only in its own
    thread, analyzes the selection under the rules, applies the minimum size and builds the
    `Browser`, the garbage collector disabled meanwhile (the residual limit of 5a.1), then
    freezes the objects loaded (`gc.freeze()`): no later collection walks through them while
    browsing (a full collection takes about 1 s at 10⁷ entries; a load leaves no garbage
    cycle: none found by `gc.collect()` right after one). Its progress hook keeps the last
    report, and raises once quitting: the worker ends at its next report (Textual waits for
    its thread workers when exiting). `LoadingScreen`: the catalog, the selection, the phase
    in words ("Loading the snapshots of the catalog: N entries", "Analyzing, pass P: N of T",
    "Preparing the views, pass P: ..."), a bar when the total is known, the time elapsed,
    refreshed ten times a second from the last report. `OverviewScreen`, on a base of the
    views (a title line, a scrollable body, the line describing the highlighted row of the
    list focused, the keys; the body and that line replaced by a notice below 80 × 24, by a
    class of the application and CSS): the roots (path, the notes of the report), the head of
    the report (its rules in effect included), the findings (the five sections with their
    counts and bytes, the redundant directories with the bytes freed "each alone", the empty
    items, the entries ignored by each rule), the directories holding the most ignored
    entries (when any), the issues by kind (and whether the analysis is partial), then the
    issues (kind, path, detail); each list a `PagedTable`. `PagedTable`: a `DataTable` of one
    page of a query (`fetch(offset, limit)`), its rows built by `cells()` (a string always
    through `quote()` into a `Text`, a `Text` as it is), one flexible column (the paths),
    cropped by its beginning to the width left (`…/end/of/it`, wide characters counted;
    again on a resize, without querying again), the rows shown on its bottom border ("rows
    201–400 of 804,798"), Up, Down, Page Up and Page Down across the pages, Ctrl-Home and
    Ctrl-End to the first and the last page. `run()` runs the application, prints the message
    of an error that ended it once the terminal is restored, and returns its return code.
  - `cli.py`: the `tui` subcommand (`--min-size`, the paths, the rules), its checks before the
    screen is taken over (Textual importable: a failing import of `textual` or `rich` says
    "the TUI needs Textual (apt install python3-textual)", any other one stays an internal
    error; standard input and output terminals; the catalog opened read-only, then closed),
    and every nonzero return code of the application mapped to 2.
  - `report.py`: `root_notes()` and `summary_lines()`, extracted from the head of the text
    report (unchanged: golden reports) for the overview.
  - `pyproject.toml`: `textual~=2.1.2` in the `dev` group; `ci.yml`: `python3-textual` and
    `python3-mdit-py-plugins` in the job `check` (the metadata of Textual requires
    `markdown-it-py[plugins]`, hence `mdit-py-plugins`, which Debian's `python3-textual` does not
    depend on: the dry run of the dev group needs it).
- *Tests:* `test_tui.py` (28 tests, about 15 s, skipped without Textual): the command (`--help`,
  Textual missing, another failing import, no terminal on either stream, no catalog or not a
  catalog, its options and the `min_size` and rules of the configuration reaching the
  analysis, the catalog left byte for byte, an internal error and a catalog error during the
  load: status 2 and their messages), the load (the loading screen phase by phase; quitting
  with `q`, Ctrl-C and Ctrl-Q during the load and after it: the application ends within a
  second, its worker cancelled; the objects frozen once loaded), the overview at 80 × 24 and
  120 × 40 against the library (`to_json()`, `summary_lines()`, the issues in the order of
  `issues()`, the lines describing the rows), 250 issues paged, names (markup, a newline, an
  undecodable byte, wide characters) shown literally and escaped, `PagedTable` (the page
  boundaries of 450 rows at both sizes, each page fetched once and at most a page held; an
  empty list; paths cropped by their beginning, again after a resize), the keys panel, the
  notice below 80 × 24.
- *Checked:* `just lint`, `just mypy`, `just test`; `just deb -d` (`dpkg-checkbuilddeps` misses
  `build-essential` and `python3-all` in the meta repository's devcontainer, not needed by this
  `Architecture: all` package; the tests of the build pass, those of the TUI included where
  `python3-textual` is installed); the dev group against Debian's Python (`pip install --dry-run
  --no-index --group dev`, pip 26.3 with `--python`, the metadata of `python3-mdit-py-plugins`
  0.4.2 stood in): satisfied. A change of page of a `PagedTable` of six columns (its query and
  200 rows filled) takes 9 ms, a move within the page 0.04 ms (before rendering).
- *Choices made within the plan (to confirm):*
  - Textual in the `dev` dependency group, so that the job `classic` lints, type-checks and
    tests the TUI; no `tui` extra for the classic user installations yet (with the README,
    5a.6);
  - the rules options on `pydfm tui` too, as on every command but `forget` (the
    specification names `--catalog`, `--config` and `--min-size`);
  - after an error, the application exits with return code 1 (Textual's convention, also for
    its own crashes) and the command maps any nonzero code to 2; a `CatalogError` of the load
    prints "pydfm: error: ...", any other error "pydfm: internal error" and its traceback,
    printed by `run()` as it is once the terminal is restored, rather than through
    `App.exit(message=...)` (Rich wraps such a message to the width of its console: 80 columns
    when the standard error is not a terminal);
  - the objects loaded stay frozen until the end (the final collection at exit skips them
    too); the tests unfreeze them after each test;
  - the rows shown on the bottom border of each list rather than on a line of their own; the
    findings are a `PagedTable` too; Home and End keep the bindings of `DataTable`
    (horizontal: nothing to scroll here);
  - Enter does nothing yet in the overview: the views it opens come with steps 5a.3 and 5a.4.
- *Found (not fixed: outside the step):* the text reports print the details of the issues
  unescaped (`report._issues_lines()`: `{kind}: {quote(path)}: {detail}`), and some details hold
  paths (an alias: "same directory as PATH"; a possible alias: mount points and their sources):
  a name holding a newline or a control character reaches the terminal as it is. The TUI
  escapes them; to escape with `quote()` in the reports too.
- *Residual limits:* each list is filled twice when its view opens (at its mount with the
  narrowest flexible column, then at its first resize, without querying again); the mouse
  wheel scrolls within the page shown (the keys cross the pages); a failing import of `rich`
  alone is reported as Textual missing (`python3-textual` depends on it).

**Status of step 5a.3 (done, 2026-12-01).** The tree browser and "where else is this?", with
copying and opening, as specified above. 379 tests (14 new), about 110 s.
- *Code:*
  - `tui.py`: `TreeScreen` (the mode `tree`, key `2`), in the manner of `ncdu`: the children
    of a directory (above the roots: the roots), columns Size, Unique, Freed, Dup, Flags and
    Name (`/` after a directory, ` -> target` after a symbolic link, its status in parentheses
    when not OK); above them the path of the directory on one line, cropped by its beginning
    (`PathLine`), its figures and the order, whose column is marked in the header of the list
    (▼, ▲ for the names). Keys: `s` the next order (the same row highlighted), Right into the
    directory highlighted, Left and Backspace up (the row of the directory left highlighted;
    above the roots, the roots), Enter into a directory or "where else" for anything else; the
    columns and the flags explained in the keys panel (the help of its list). It opens on the
    children of the root when there is one, on the roots otherwise. The flags, at five
    positions: `=` copied; `*` nothing lost (state ok, `lost` 0, not inside a unit); `R`
    redundant; the state: `!` incomplete, `?` unverified, `e` empty, `i` ignored; `U` an
    atomic unit, `u` inside one; colors repeat them. `WhereScreen` (pushed on the current
    view; Escape, shown as "Back", returns): the whole path of the entry, its kind, status,
    size, files and state in words, the selection searched ("the whole catalog", or the paths
    given), the files elsewhere never hashed of its sizes (counted in a worker whenever some
    files of the analysis were never hashed, its progress shown; closing the screen or
    quitting cancels it through its hook), then its copies (Copy, Data `copy` or `linked`,
    Names `same` or `differ`, Mounted), paged. The rows naming an entry (`PagedTable(entry=)`:
    the roots, the directories holding ignored entries and the issues of the overview, the
    tree, the copies): Enter opens the entry (a directory in the tree, anything else in "where
    else"; the entry of an issue is shown in the tree), `t` shows it in the tree (the screens
    pushed on the tree closed), `w` where else, `c` copies its path (OSC 52) only when it
    `isprintable()`, `o` opens its directory (itself, or the parent of anything else) with
    `xdg-open` (an argument list, a new session, the standard streams on `/dev/null`, a thread
    waiting for it), only with `DISPLAY` or `WAYLAND_DISPLAY` set, its root mounted and the path
    a directory for `lstat` now; a refusal says why, in a notification that never holds a path
    (notifications are markup); a row naming no entry (a root not scanned, an issue of a path
    outside the tree) gets a notice; these keys are hidden on the lists naming no entries (the
    findings), and `t` in the tree. The line under the list describes the entry in words: its
    whole path, its kind (and target), status and detail, size and files, what is known of its
    contents ("3 contents found nowhere else, 1.2 MiB", "an exact copy exists elsewhere"...),
    then a redundant directory, an atomic unit, the ignored entries held, "not mounted: the
    path of its scan". `PagedTable`: `entry`, `position` (the row highlighted first),
    `reload(position)`, `set_columns()`; compact footers; `TuiApp.fail()` (an error in any
    worker ends the application as one of the load does), `hooks()`, `show_in_tree()`,
    `open_entry()`, `copy_path()`, `open_directory()`.
  - `browse.py`: `roots(order=)` (the roots in each order), `position(entry, order=)` (the
    position of an entry in the list holding it: among the children of its directory, its
    rank counted in one pass over their figures in C, or found in their order when sorted;
    among the roots for a root), `copies()` (the pages of the copies of `where()`, without its
    count), `where(hooks=)` (the count of the files never hashed reported by passes as the
    phase `where`, and cancellable); `scan.Progress` documents the phase.
- *Tests:* `test_tui.py` (13 new): the tree at 80 × 24 and 120 × 40 on a hand-made tree
  (copies, a redundant directory, a unique file, hard links, empty items, an ignored
  directory, a symbolic link, units): its rows, figures and flags, every order (the same row
  highlighted), into, up and to the roots, Enter on a root, a directory and a symbolic link;
  the pages of a directory of 450 children (Ctrl-End, into its last child and back to its page
  and row, every order); the flags of entries not known (an unreadable file and directory), of
  units and their entries, of the candidates of a preview; names shown literally and escaped
  in the tree; where else (the copies of `locate()`, `w` on a copy, `t` on a copy closing the
  screens pushed, a directory), the files never hashed counted in a worker as `locate()`
  counts them, the count cancelled by closing the screen and by quitting (within a second);
  the jumps of the overview (Enter on a root, on a root not scanned, on an issue, on a
  directory holding ignored entries; `t` and `w` on a root; the keys hidden on the findings);
  copying (a plain path copied; a newline, an undecodable byte and a zero-width space refused);
  opening (no graphical session, `DISPLAY`, `WAYLAND_DISPLAY`, a directory, a file, a directory
  replaced by a file, a root not mounted, `xdg-open` missing). `test_browse.py`: the positions
  in every order (pages of 450 children with every `WINDOW`, and the property against the
  oracle), the roots in every order, `copies()` against `locate()`, the progress of `where` and
  its cancellation, the errors. `test_scale.py`: `copies()`, `position()` in every order,
  `roots()`.
- *Measured* (10.3·10⁶ entries, the 333,333 children of the synthetic root): `position()` 2 ms
  once the order of the directory is known, and the page holding the entry 6 ms; a jump into a
  directory never listed costs its children and the figures of the order once, as its first
  page does (9 to 68 ms), and, when the entry lies between the first and the last 2,000 rows of
  the order, the sort of the children once per order (100 to 134 ms): up to 0.2 s for the
  first jump into the middle of such a directory, a few ms afterwards. `roots()`, `copies()`
  and `parents()`: under 0.1 ms.
- *Choices made within the plan (to confirm):*
  - the flags of phase 4b: `i` at the position of the states (ignored is one), `U` and `u` at a
    fifth position; `*` neither inside a unit (its `lost` 0 says nothing: the unit is the
    content) nor for an entry whose state is not ok;
  - Dup: the integer percentage of the figures, rounded down (100% only when every byte
    compared has a copy), blank without bytes compared (ignored entries, empty items, symbolic
    links); the hard links of a file count as copies of it there (its `unique` is 0), as in
    the browsing layer;
  - the roots sorted in the order of the view too (`roots(order=)`, added); the tree opens on
    the children of the single root, or on the roots when there are several;
  - `position()` and `copies()` added to the browsing layer (the jumps, and the pages of copies
    that must not count the files never hashed again), `where()` given hooks;
  - Enter on an issue shows its entry in the tree, highlighted, rather than opening it (an
    unreadable directory has no children to show); Enter on a symbolic link, a special file or
    an entry of unknown kind: where else (which says why nothing is compared);
  - where else counts the files never hashed in a worker whenever some files of the analysis
    were never hashed, whatever the size of the subtree (one path, the view never waits; the
    count is instant for small subtrees), rather than only beyond 10⁵ entries;
  - a mouse click on a row opens it, as Enter does (the selection of `DataTable`);
  - `o` refuses a symbolic link in place of the directory (`lstat`) and an `xdg-open` that
    cannot be run; a thread waits for `xdg-open`, so that it leaves no zombie;
  - the path of the directory of the tree on one line, cropped by its beginning (the whole
    path of each row is in the line under the list); the footers compact (the keys of the
    tree fit in 80 columns).
- *Residual limits:* the first jump to an entry in the middle of the order of a directory of
  some 10⁵ children sorts them (about 0.1 s, as the pages in the middle of 5a.1), up to 0.2 s
  with the figures of a directory never listed (a sort of packed integer keys, the figure and
  the position in one integer, is slower: 130 ms instead of 72 to 81 ms for 333,333 keys); a
  mouse click opens a row at once; the count of the files never hashed is cancelled at its
  next report (every 10⁵ entries: a few ms).

**Status of step 5a.4 (done, 2026-12-02).** The duplicate groups and the redundant
directories, and the jumps between views, as specified above. 391 tests (12 new), about
155 s.
- *Code:*
  - `tui.py`: `GroupsScreen` (the mode `groups`, key `3`): the groups of a section in the order
    of the report (`Browser.groups()`), with fields above the list: the section (a `Select`,
    each option with its count; `[` and `]` the previous and the next one, in a circle), the
    names (any, identical, differ; disabled on the hard links, every set listed), the minimum
    size of a copy (an `Input` in the syntax of `parse_size()`, empty for any size; Enter
    applies it; an invalid size is refused by a notification that never repeats what was
    typed: notifications are markup), and "under the directory of the tree" (a `Checkbox`: the
    groups with a copy at or below the directory that the tree view shows, named on a line
    above the list, followed when the tree shows another one; above the roots, every group).
    Columns Recoverable, Size, Copies (those listed, `+` those implied: `2 +1`), Files (of each
    copy of a directory), Names (`same`, `differ`) and First copy; for the hard links Size,
    Paths and First path. Enter opens the group: `GroupScreen` (pushed on the view; Escape
    returns): its section, its copies, size, names (identical except ignored entries), the
    copies implied inside the copies of duplicated parent directories, the bytes recoverable
    or that they are candidates, then its members, each followed by the other paths of its
    data (Data `linked`: hard links, or hard-linked copies of a directory), with Mounted and
    Notes (`unit`, `inside unit`, `+N ignored`), paged over the members and their paths (a
    prefix sum of the rows of the members when some have other paths, else the pages of
    `Browser.members()`); a set of hard links lists its paths, mounted or not.
    `RedundantScreen` (the mode `redundant`, key `4`): the warning that each directory is
    judged alone, "under the directory of the tree", columns Freed, Size, Unique (0 B when all
    of its contents exist elsewhere), Witnesses (every directory holding copies, the others
    included) and Path; Enter opens `RedundantDirectoryScreen` (pushed): its path, its size and
    files (+ its ignored entries), its contents found nowhere else, the bytes that deleting it
    frees ("only" when hard links elsewhere keep some), the warning, its witnesses (Directory,
    Bytes, Share of its bytes rounded down, Mounted) and the number of the others, then its
    contents found nowhere else (Kind: file, empty dir, symlink, special, unit; Size; Path).
    `g` on any row naming an entry (`TuiApp.show_group()`): the group of `Browser.group_of()`
    pushed on the current view, with a line saying how the entry belongs to it (a copy listed,
    the same data as one, a further copy implied by the copies of a duplicated parent
    directory, or inside a directory that is one of these), the row of that copy highlighted
    when listed; without a group, a notification says why (its state, a group not listed: below
    the minimum size or only inside units, candidates, no independent copy); on the group
    shown, "This is its group.". The overview: Enter on a finding opens its view, a section of
    the groups (`show_groups()`: the screens pushed on the view closed) or the redundant
    directories (`show_redundant()`); the empty items and the ignored entries, which have no
    view, answer with a notice saying where to look. The rows naming an entry now include the
    members and their other paths, the paths of a set of hard links, the redundant directories
    (Enter opens their screen, `t` shows them in the tree), their witnesses and contents found
    nowhere else. `_Filtered`, the base of the views with fields: Tab and Shift-Tab between the
    fields and the list, Escape leaves a field for the list (shown in the footer only in a
    field), the line under the list describes the field focused; the printable keys typed into
    the minimum size are the field's (Textual's `Input` consumes them: neither `q` nor the keys
    of the views act there). The keys of the views as one footer entry, `1-4 Views` (its
    tooltip in the keys panel names them; `2` to `4` hidden as system keys), and `[ ]`: every
    footer fits in 80 columns (the tree's 66 columns, a group's 72). `TuiApp.tree_directory()`;
    `PagedTable.set_columns()` may change the columns themselves.
  - `core.py`: `Member.same_data_entries` (the entries of `same_data`, a required keyword
    argument, `compare=False`), for the rows of the other paths of a member.
  - `browse.py`: `Browser.mounted(entry)`, public (it was private): the mounted state of the
    members and of their other paths.
- *Tests:* `test_tui.py` (12 new, 53 in all): the groups view at 80 × 24 and 120 × 40 (every
  section against the JSON report, `]` and `[` in a circle, the columns of the hard links, the
  field of the names disabled there, the lines describing the rows), its fields (Tab, the
  printable keys typed into the minimum size, an invalid size refused, a size applied, Escape
  back to the list, the names chosen with the keys of the `Select`, "under the directory of the
  tree" following the tree down, up and above the roots, then off), the screen of a group
  (members holding ignored entries, units, a member inside a unit and a copy implied, a hard
  link of a member as a row of its own, the paths of a set of hard links, Enter and `t` on a
  row), candidates (a preview) and copies of a volume not mounted, `g` (a copy listed, a file
  inside one, a copy implied, the same data as a copy, a file implied inside a unit, a file
  without copy, an ignored entry, the group shown), the redundant directories at both sizes
  (the rows against the JSON report, the screens of a fully and of an almost redundant
  directory with four witnesses and contents found nowhere else), their jumps and filter,
  Enter on each finding of the overview, the footers of every view within 80 columns.
  `test_browse.py`: `same_data_entries`, `mounted()`. Three deliberate mutations (the other
  paths of a member shown as copies, the filter not following the tree, `g` on the group
  shown pushing it again) are each caught.
- *Measured* (the realistic tree of `test_scale.py` at 10⁶ files: 1.03·10⁶ entries, 80,723
  groups, 45 redundant directories; 120 × 40, headless, the waits of the test pilot left
  out): the groups, a page (the query and its 200 rows filled) 13 to 55 ms, a move within the
  page under 1 ms, a change of section 11 to 65 ms (its first page filled); the redundant
  directories and the screen of a group of 11 members a few ms; the screen of a group scans
  its members when it opens, 7 to 12 ms per 10⁵ members. Textual then renders the cells shown
  (about 220 at 120 × 40): 60 to 80 ms more for a new page, which the tree of 5a.3 pays too
  (40 ms of query and fill, 60 ms of rendering): a page change takes 76 to 114 ms in all, a
  change of section up to 145 ms, around the 0.1 s of the exit criterion, whose measurements
  are those of 5a.6. Textual's `add_row()` resets the cursor, so that a fill posts one
  `PagedTable.Moved` per row: 200 lines describing the row shown, 3 to 4 ms.
- *Choices made within the plan (to confirm):*
  - the other paths of the data of a member listed as rows after it (Data `linked`), as in
    the text report, rather than in the line under the list: hence `Member.same_data_entries`
    (their mounted state and the keys of an entry on them);
  - the keys of the views shown as one footer entry, `1-4 Views`, so that the footers keep
    within 80 columns with `g` (`5` joins it in 5a.5);
  - the section and the names as `Select` widgets, the minimum size as an `Input`, "under the
    directory of the tree" as a `Checkbox`, on two lines without borders; Enter applies a
    field and leaves the focus in it; only the minimum size is a text field: on a `Select` or a
    `Checkbox`, the printable keys keep their meaning (`q` quits);
  - the minimum size of the field filters further than the selection's (`--min-size`, whose
    groups are not in the analysis), its placeholder showing the latter ("any" without);
  - "under the directory of the tree" follows the tree view when the list is shown again (from
    its first row); above the roots, every row;
  - the group rows name no entry (Enter opens the group; the keys of an entry are hidden on
    them); a finding without view answers Enter with a notice;
  - `g` pushes the group on the current view, whatever the view (Escape returns), and only
    says so on the group shown.
- *Found (not fixed: outside the step):* `CHANGES.rst` does not mention the TUI yet (steps 5a.2
  to 5a.4: the command, its views, `Browser.position()`, `copies()`, `mounted()`,
  `Member.same_data_entries`): with the README and the man page in 5a.6.
- *Residual limits:* the screen of a group scans its members when it opens (the rows of their
  other paths, the row of the entry asked: 7 to 12 ms per 10⁵ members); "under the directory
  of the tree" lists again from the first row when the tree moved; the overlay of a `Select`
  takes the printable keys to search its options (Textual's), not to act as keys; the first
  render of a page by Textual (60 to 80 ms at 120 × 40) and the one `Moved` per row filled
  (see *Measured*) are left to the measurements of 5a.6.

**Status of step 5a.5 (done, 2026-12-02).** The similar directories and the differences,
marks included, as specified above. 400 tests (9 new), about 175 s.
- *Code:*
  - `tui.py`: `SimilarScreen` (the mode `similar`, key `5`): the pairs of similar directories
    of `Browser.similar()`, by bytes in common, each on two lines (A, then B): Alike, Shared
    (the bytes, then the files), In other (the share of the bytes of each directory found in
    the other one), the side and the directories (` (incomplete)` and ` (not mounted)` after
    a path); fields above the list: the minimum similarity (a percentage, empty: 50%), the
    minimum size of both directories (the syntax of `parse_size()`, empty: that of the
    selection) and the limit (empty: 50, 0: all of them); searched in a worker when the view is
    first shown, then whenever Enter applies the fields (a search running for other values
    cancelled; a new limit only slices the pairs found, as the CLI does), its progress on the
    line above the list; Escape cancels it ("Search cancelled", Enter in a field searches
    again); an invalid value is refused by a notification naming the field. Enter on a pair:
    `DifferencesScreen` (pushed on the view; Escape leaves its field, then returns): the two
    directories as rows naming their entries (Side, Size, Files, Mounted, Notes `incomplete`
    and `+N ignored`, Directory), the bytes in common and identical at the same paths (as
    `pydfm diff`, and whether some contents are not known), the field of the kind of change
    (all, renamed, modified, only in A, only in B, unknown, each with its number), then the
    differences (Change, Size, In A, In B: their paths in each directory), compared in a worker
    (its progress shown; closing the screen or quitting cancels it). The keys of an entry act
    on the path in A of a difference (else in B); `b` switches to B (else A), the label of the
    column acted upon marked `•`. The marks: `m` on a row naming a directory marks it for a
    diff (named in the title of every view, cropped by its beginning: `_TitleLine`), `d` on
    another directory shows what differs between the marked one (A) and it (B), refused without
    mark, on anything but a directory, on the marked directory and when one is inside the other
    (a notification says why), `M` clears the mark (`TuiApp.mark`, `mark_directory()`,
    `diff_with_mark()`, `clear_mark()`). `_Fields`, the base of the screens with fields (Tab,
    Escape leaving a field, the line describing the field), extracted from `_Filtered`, which
    keeps the filter by the directory of the tree. `PagedTable`: rows of `row_height` lines (Page
    Up and Page Down move by the rows shown), several flexible columns sharing the width left,
    each line of their cells cropped by its beginning. The footers: `1-5 Views`, and `m d Diff`
    as one entry (`d` and `M` named in its tooltip).
  - No change of the library: the browsing layer of 5a.1 answers `similar()`, `compare()` and
    `differences()`.
- *Tests:* `test_tui.py` (9 new, 62 in all): the similar view at 80 × 24 and 120 × 40
  against `similar()` and `similar_to_json()` (two lines per pair, the names `[b]c` and `d\ne`
  shown literally and escaped, the lines describing the pairs), Enter on a pair against
  `compare()`; its fields (Tab, the printable keys typed into them, 75%, 1 KiB, a limit of 1
  then 0 without a new search, the invalid values refused naming their field, Escape back to
  the list); a search shown in progress, cancelled by Escape and by quitting (within a
  second); the differences at both sizes (`m` then `d`, the mark in the title, the two
  directories, the bytes in common and identical, each kind of change against
  `comparison_to_json()`), their keys (`b` then `t` landing on the path in B, Enter on a
  directory only in A, Escape leaving the field then closing the screen), the marks (`m` on a
  file, `d` without mark, on a file, on the marked directory, inside it and above it, `M`
  twice, the mark in the title of another view), a comparison cancelled by closing its screen
  and by quitting; the footers of the similar view and of the differences within 80 columns.
  Four deliberate mutations (`b` without effect on the side acted upon, a limit of 0
  showing no pair, `d` accepting a directory holding the marked one, the lines of a cell
  cropped as one text) are each caught.
- *Measured* (the realistic tree of `test_scale.py` at 10⁶ files: 1.03·10⁶ entries, 409 similar
  pairs; 120 × 40, headless): `similar()` 0.37 to 0.51 s; the view shows its pairs 1.0 to
  1.2 s after `5` the first time (the view made, the search in its worker; 0.3 s when the
  pairs are kept); the first page of 50 pairs is filled in 16 to 17 ms; a page of 200 pairs
  (the query and its 200 rows of two lines filled) 63 to 70 ms, half of it building the cells
  (Rich texts: 31 ms), then Textual's rendering and the messages of the fill 117 to 146 ms
  more, of which 4.5 ms for the 200 lines describing the row (the groups, measured the same
  way: 36 to 41 ms, then 144 to 199 ms); a move within the page 0.9 ms. The differences of a
  pair (two directories of 30 files, 33 differences) are shown 0.33 s after Enter, of which
  `compare()` 6 to 10 ms (0 ms once kept) and the filling of the differences 6 ms: on a small
  tree, pushing the screen of the differences takes 0.09 to 0.12 s and its comparison shows
  0.05 s later, pushing "where else" 0.06 to 0.13 s, costs of Textual left to the
  measurements of 5a.6, as its first render of a page.
- *Checked:* `just lint`, `just mypy`, `just test` (400 tests), `just deb -d` (as in 5a.2).
- *Choices made within the plan (to confirm):*
  - the similar view searches with the default values when first shown (50%, the minimum size
    of the selection, 50 pairs) rather than waiting for Enter in a field: the search runs in a
    worker, cancellable;
  - the fields of the similar view are empty by default, their placeholders showing the values
    used, as the minimum size of the groups; its minimum size may go below that of the
    selection (the minimum size of the pairs, as `pydfm similar --min-size`, not a filter of
    the groups loaded);
  - the list of the pairs is emptied while a search runs, and stays empty after a search
    cancelled ("Search cancelled"), rather than showing the pairs of other values;
  - the rows of the pairs name no entry (as the rows of the groups): Enter opens their
    differences, whose two directories name their entries; the files in common on the second
    line of Shared; the line describing a pair gives each directory on a line;
  - the differences: Size is that of the entry in A when there is one, else in B (a modified
    file: in A, both sizes in the line under the list), blank for an unknown entry, a symbolic
    link or a special file; the paths are relative to the directories compared (`.`: a
    directory compared whose own contents are not known); `b` acts on the list of the differences only (the two
    directories name their own entries), its side marked `•` in the label of its column;
  - the mark is shown in the title of the views (cropped by its beginning), not in the rows of
    the tree; `M` works on any view, not only on a row naming an entry; `d` keeps the mark
    (several comparisons with it) and compares whatever the states of the directories, as
    `pydfm diff` (an incomplete one on its known part, an unreadable one as unknown); the
    notifications never name a path (markup), the title does;
  - the footers: `m` and `d` as one entry `m d Diff` (`d` and `M` system keys, named in its
    tooltip), `o Open` shown in the keys panel only, and `t` described as "Tree" instead of "In
    tree", so that every footer keeps within 80 columns (the differences: 78).
- *Residual limits:* a search of the similar directories, and a comparison, are cancelled at
  their next progress report (their operations in C report nothing while they run: not
  measured at 10⁷ entries, with the measurements of 5a.6); the comparisons are kept for the last 4 pairs (`KEPT_RESULTS`): a fifth one opened again is
  computed again; the line describing a pair holds two lines of paths, cut beyond 4 lines with
  very long paths at 80 columns.

**Status of step 5a.6 (done, 2026-12-02; the exit criterion of phase 5a not met yet).** The
finish, as specified above: the Debian packaging, the man page, the README, `CLAUDE.md` (and
`CHANGES.rst`), and the measurements of the exit criterion on the 10⁷-file synthetic tree, with
a script to make them on the host over the developer's largest catalog. No change of `src/`
nor of the tests (400 tests).
- *Packaging:* `debian/control`: `Recommends: python3-textual` (decision 11; apt installs the
  recommended packages by default) and a sentence of the description on `pydfm tui`;
  `python3-textual <!nocheck>` in `Build-Depends`, so that the tests of the TUI run during the
  build. `pyproject.toml`: the `tui` extra (`textual~=2.1.2`), the counterpart of `Recommends`
  for the classic installations (left to this step by 5a.2): the README installs
  `"pydfm[tui] @ git+https://..."` with pipx (checked in the source of Debian's pipx 1.7.1: a
  PEP 508 requirement with an extra and a URL is passed to pip as it is) and with pip; the job
  `classic` of the CI installs `".[tui]"` and imports `pydfm.tui`. The installation with Debian
  13 packages only keeps `pip install --no-index --no-build-isolation .`, without the extra:
  Textual comes from `python3-textual` (the metadata of Textual require `mdit-py-plugins`,
  which the Debian package does not need: the extra would ask for `python3-mdit-py-plugins`
  too).
- *Documentation:* the man page: `pydfm tui` in the synopsis and the description, a section TUI
  (the load, the five views, "where else is it?", the flags of the tree, every key, the rows
  naming an entry), `--min-size` for `tui`, its exit statuses; the README: Textual among the
  dependencies, the installations (the `tui` extra, `python3-textual` for the installation
  with Debian 13 packages only, the `.deb` recommending it and its build needing it for the
  tests), `pydfm tui` in the usage; `CHANGES.rst`: the TUI, steps 5a.2 to 5a.6, with the
  library API of 5a.3 and 5a.4 (the finding of 5a.4); `CLAUDE.md`: the status, the extra,
  `benchmarks/tui.py`, a known limitation.
- *Measurement script* (`benchmarks/tui.py`, new): `pydfm tui` driven headless
  (`App.run_test()`, 120 × 40 by default) by its keys through every view: the overview, the
  tree (pages, orders, into and up, where else, a group), the groups (pages, a group and the
  jump of `t` from its first copy, each section, each field), the redundant directories, the
  similar directories (the search, the differences of a pair, `b`, a second search with keys
  pressed during it, then cancelled), a diff with a marked directory, Enter on a finding; each
  interaction timed from its key to the screen updated (its messages handled and its changes
  rendered, the writing to the terminal aside); the load by phase, the longest time between two
  progress reports of the load and of each computation (the latency of a quit or of a
  cancellation), the memory; `--quit-at` quits during the load and times the exit. Over the
  catalog and the configuration of `pydfm tui` (read-only), or over a synthetic catalog
  (`--synthetic FILES`: the realistic tree of `test_scale.py` written as one snapshot into a
  new catalog: 50 s and 1.01 GB at 10⁷ files). The keys are posted to the application rather
  than pressed by `Pilot.press()`, which waits 20 ms or more for the process to be idle; a
  worker computing is waited for without working (a busy wait, in the first run, took the GIL
  from the workers: the load took 405 s instead of 100 s, the search of the similar
  directories 23 s instead of 5 s).
- *Measured* (10⁷ files: 10,333,324 entries, 804,798 groups; the TUI headless at 120 × 40;
  three runs, the first with the busy wait, the third with a switch interval of the GIL of
  1 ms, each interaction within about 20 % of the others but a few short ones (a section 14 to
  54 ms) and the screens shown while a worker computes (the first show of the similar view
  0.23 to 0.51 s); the second run given):
  - the queries of the browsing layer (`test_browser_at_scale` at 10⁷, as in 5a.1):
    `Browser()` 2.39 s, +14.9 bytes per entry, every query under 61 ms (the first page of the
    333,333 children of the root by size 61 ms, by dup 51 ms, the groups of the files filtered
    29 ms, the others 27 ms or less);
  - the load: the overview shown 100.5 s after the start (the snapshots of the catalog 47.2 s,
    4.6 µs per entry, linear: 3.9 µs per entry at 10⁶ and 3·10⁶ alone; the analysis 50.5 s;
    the browser 2.5 s; the overview 0.23 s), the longest time between two progress reports
    0.78 s; 6.38 GiB resident once loaded, about 660 bytes per entry (peak 6.43 GiB), 6.70 GiB
    at the end of the browsing: the loading of the snapshots alone leaves 4.94 GiB resident
    (peak 5.38 GiB) for a tree of about 2.3 GiB (239 bytes per entry, phase 3), the memory of
    its loader freed but not given back, then the analysis peaks at 6.36 GiB (4.6 GiB for the
    analysis of a tree built in memory, `test_analysis_at_scale`);
  - a quit (`pydfm tui` itself in a pseudo-terminal of 120 × 40, from `q` to the end of the
    process): 0.96 s during the analysis, 2.56 s during the loading of the snapshots (headless:
    0.94 and 2.39 s); besides the next report (up to 0.45 s there), the 1.4 s left match a full
    collection of the collector, enabled again by `TuiApp._load()` while the objects loaded
    are still alive (held by the traceback of the cancellation: 1.85 s at 30 s into the load,
    7.1·10⁶ objects tracked), then they are freed (0.6 s); after the load, 0.01 s;
  - the interactions over 0.1 s (9 of 44): the first show of each view, `2` 0.33 s, `3`
    0.23 s, `4` 0.22 s, `5` 0.23 s (Textual composing the screen and rendering it, 0.11 to
    0.25 s even over 10⁴ files, then its first query); the screen of a diff, from a pair
    (Enter) 0.33 s, from the mark (`d`) 0.27 s (a new screen composed, and `compare()` in its
    worker: 0.05 to 0.07 s at 10⁷ entries, `_Measure` copying arrays of the whole tree); the
    jump of `t` from the first copy of the first group, into the middle of the order of the
    root's 333,333 children, 0.24 s (their sort once per order, 0.1 to 0.13 s: the limit of
    5a.3, and the switch of view); the order dup 0.12 s (its keys computed by a Python call
    per child, 51 ms, where unique and freed read arrays, 21 to 23 ms); a key pressed during
    a search of the similar directories 0.25 s at worst (the longest operations of `similar()`
    in C hold the GIL up to 0.6 s, the longest time between two of its reports, and a key
    waits for their end: a switch interval of the GIL of 1 ms instead of 5 does not help,
    0.32 s, the search taking 21 % longer);
  - the others (35 of 44): a move within a page 4 to 31 ms, a page of the tree or of the
    groups 61 to 86 ms, the first and the last page 75 to 86 ms, the other orders 80 to 86 ms,
    into a directory 27 ms and up 85 ms, where else (Enter on a file) 83 ms and back 44 ms, a
    group 72 ms, the sections 11 to 60 ms, the fields of the groups 34 to 63 ms, a redundant
    directory 83 ms, `b` 19 ms, the overview shown again 53 ms and Enter on a finding 78 ms;
    Textual renders a new page in 45 to 60 ms of these (a page of the tree over 10⁴ files:
    48 ms in all);
  - the computations: the pairs of similar directories shown 5.4 s after `5` (`similar()`
    5.05 s to its last report, in a worker; 3.8 s in memory in phase 4), the longest time
    between two of its reports 0.59 s, a search cancelled (Escape) ended 0.08 s later;
    `compare()` 0.05 to 0.07 s; the measurement itself 0.8 ms;
  - at 200 × 60 (12,000 cells instead of 4,800), Textual renders more: 21 interactions of 44
    over 0.1 s, a page of the tree 0.10 s, its last page 0.12 s, the orders 0.11 to 0.17 s, up
    0.11 s, a group 0.11 s, the back of a screen 0.10 to 0.11 s, the first show of the views
    0.22 to 0.41 s; the pages of the groups (0.07 s), where else (0.08 s) and the fields stay
    under 0.1 s.
- *Checked:* `just lint`, `just mypy`, `just test` (400 tests), `just deb -d` (as in 5a.2; the
  tests of the build pass, those of the TUI included): the package depends on `python3:any`
  and recommends `python3-textual`, dh-python leaving the extra (`Requires-Dist: textual~=2.1.2;
  extra == "tui"`) out of its dependencies, and installs the man page; the man page renders
  without warning (`man --warnings`), the README is valid reStructuredText (docutils);
  `benchmarks/tui.py`, outside the sources that `just` checks (as `calibrate.py`), passes
  pylint and mypy (strict).
- *Exit criterion of phase 5a:* not met yet. On the synthetic tree, everything is found and
  browsed, and, at 120 × 40, paging, filtering, opening a row, where else and the jumps within
  a view answer in under 0.1 s; but the order dup and a jump into the middle of a large
  directory, the first show of a view, the screens of a diff and the keys during a search take
  0.12 to 0.33 s, and at 200 × 60 most pages and orders take 0.1 to 0.17 s (mostly the
  rendering of Textual); a quit during the loading of the snapshots takes 2.6 s instead
  of a second (5a.2); and the developer's largest catalog is not measured yet.
- *Proposals (for the developer to decide; not done: outside the step):*
  1. a quit during the load: free the objects loaded before enabling the collector again (in
     `TuiApp._load()`, catch the cancellation, so that its traceback is dropped first):
     expected about 1 s (the next report, then the freeing);
  2. the order dup: its keys computed in C (`operator` functions mapped over the arrays of the
     figures) rather than by a Python call per child: expected under 0.1 s;
  3. the first show of a view: accept it as a part of the load (once per view and run), or
     build the views behind the loading screen (about 1 s more to the load);
  4. the size of the terminal: state the criterion at 120 × 40 (Textual renders a new page of
     200 × 60 in 60 to 85 ms), or render less (fewer columns refreshed per page);
  5. the screens of a diff: one screen of differences whose data are replaced rather than a new
     screen composed each time; `compare()` without copying the arrays of the whole tree;
  6. a jump into the middle of a large directory: accept it (once per directory and order), or
     sort the children of the largest directories when the browser is built;
  7. a key during a search of the similar directories: split the longest operations in C of
     `similar()` (the GIL released between their parts), or accept 0.25 s during a search of a
     few seconds;
  8. the memory: the peak of the loading of the snapshots (the loader's dictionary of the file
     inodes, whose keys, tuples and integers cost about 300 bytes per file here, 370 with
     real times: `sys.getsizeof()`) stays resident afterwards; a lighter loader (each inode
     mapped to its first entry, its facts read from the arrays of the tree) would lower both.
- *Choices made within the plan (to confirm):*
  - `Recommends: python3-textual` in the single binary package rather than a separate
    `pydfm-tui` package (decision 11 allows both: one package while the TUI is the only
    optional part); `python3-textual` in the description;
  - the `tui` extra, used by the classic installations of the README by default (as apt
    installs the recommended packages), and not by the installation with Debian 13 packages
    only;
  - the measurements headless (the writing to the terminal aside; in a terminal, the screen is
    also updated at most 60 times a second: up to 17 ms more), at 120 × 40, the keys posted to
    the application; the synthetic catalog written from the realistic tree (one root of one
    volume, never mounted) rather than scanned from files on disk (10⁷ files would not fit in
    the scratch space);
  - `benchmarks/tui.py` versioned, as `calibrate.py`, so that the developer runs the same
    measurements on the host.
- *Found (not fixed: outside the step):* the proposals above; the details of the issues of the
  text reports are still printed unescaped (found in 5a.2).
- *To run on the host* (the end of the exit criterion): `PYTHONPATH=src python3
  benchmarks/tui.py` from the source tree (`python3-textual` installed; it reads the catalog
  and the configuration of `pydfm tui`, as it does, and writes nothing; `--size` for the size
  of the terminal used), then `--quit-at 30`; the output to paste here.

**Phase 6: the safe actions (specified on 2026-12-02, step 6.0; the answers proposed below are
to be confirmed by the developer).** What the actions must guarantee is in I8 (2.1), 2.3.5,
2.3.7 and 2.3.10; how they are built is specified below, in steps that each fit one session and
end with all checks passing (`just lint`, `just mypy`, `just test`, `just deb`), this plan
updated. A different answer to one of the questions below changes the steps named with it.

*Prerequisite:* none. Steps 6.1 to 6.6 need no new package, and the solvers of the optional step
6.7 are already in both devcontainers.

*Principles.*
- **pydfm never deletes anything.** An action moves one entry, a file or a whole directory, to a
  *holding area* on its own mount, the Trash or a quarantine directory, by one atomic rename
  (decision 3): the space is freed when the user empties them, and until then everything can be
  put back (`pydfm undo`). No `unlink`, no copy across file systems.
- **Three independent gates.** A *planner* proposes the victims; the *verifier* proves the
  invariants below on the plan as a whole, from the catalog (and the small files of V3), and no
  plan is stored or applied without it, whatever made it (a planner, the optimizer of 6.7, the
  paths given by the user); the *apply* checks again on disk, right before each action, every
  fact that the proof uses (the victim and its subtree as scanned; a surviving copy as scanned,
  with the same bytes: I8), and skips an action whose facts changed. Plans are reviewed (`pydfm
  plan`, which acts on nothing) and approved (`pydfm apply`) on the command line.
- **The catalog may under-estimate the copies, never over-estimate them:** the apply removes
  the entries that it moves from their snapshots; an undo puts them back on disk and asks for a
  rescan.

*The invariants of a plan* (the rules of the verifier; the oracle of the tests checks them by
brute force). The *contents* of a victim are those of the containment (2.3.5): the classes of the
leaves inside it (regular files, empty ones included, symbolic links, special files, empty
directories), every atomic unit inside it as one content (nothing strictly inside a unit is a
content), and none of its ignored entries. A copy is *valid* when it is complete and verified
(its state `ok` or `empty`), not ignored, neither in a volatile place nor in a holding area, and
on a root mounted at its path.
- **V1, never the last copy:** every content of every victim keeps a valid copy outside all the
  victims, its *survivor*; a hard link of the same inode outside the victims is one (the data
  stays).
- **V2, units whole:** no victim lies strictly inside a unit; a victim that is a unit keeps an
  identical unit (relation N: V1 for its class) and is not a version-control unit (the built-in
  rules: one leaves only with its parent directory, a `.git` without its working tree being a
  broken checkout).
- **V3, references between units:** no unit outside the victims refers into one: Git's
  `objects/info/alternates`, the `gitdir:` of a `.git` file and `worktrees/*/gitdir`,
  Mercurial's `sharedpath` (the known limit of 2.3.10), read on disk (small files, with the
  checks of I5) when the plan is made and again when it is applied; the units of the roots not
  mounted cannot be read, and the plan says how many there are.
- **V4, kept and volatile:** no victim matches a keep pattern, lies inside an entry matching one,
  or holds one (the kept paths and patterns of 2.3.10); none is, lies in or holds a volatile place
  (ignored ones aside) or a holding area.
- **V5, completely known:** every victim of a `remove` or `dedupe` plan was listed completely by
  its scan (no directory unreadable, no mount point, alias or excluded entry inside it, its
  ignored entries included: the fast way of 2.3.10, `node_modules/` excluded and ignored, makes
  the directories holding it undeletable by pydfm), and, its ignored entries aside, every entry
  inside it is known (none unreadable, vanished or changed during the scan) and verified (no file
  never hashed); it is not ignored itself (that is cleaning, V7) nor a mount point, and its root
  is mounted.
- **V6, top-most:** no victim lies inside another (a path given inside another one is dropped,
  and said).
- **V7, cleaning:** the victims of a cleaning plan are top-most entries matching the ignore rules
  of the plan (not the directories ignored for holding only ignored entries), each listed
  completely by its scan and on a mounted root (as in V5), neither inside nor holding a unit, and
  passing the sanity check of its rule when it has one (2.3.10): a `__pycache__/` holds only
  `*.pyc` files whose source `../NAME.py` exists, a `NAME.py[co]` has its `NAME.py` beside it, a
  cache directory of `CACHEDIR.TAG` still holds a valid tag. V1 and V2 do not apply (ignored
  entries are no contents and no copies), V3, V4, V6 and V8 do.
- **V8, holding areas:** every victim has a holding area on its own mount (below), which the code
  of the holding areas checks when the plan is made and when it is applied.

*The questions of decision 15, settled (proposed answers, to be confirmed by the developer):*
1. **A copy on an unplugged volume: confirmed, it is no survivor.** A survivor is on a root
   mounted at its path when the plan is made (V1) and when it is applied (its bytes compared with
   the victim's: I8, decision 13). An unplugged backup disk may have rotted or changed since its
   scan, precisely the case where its copy would become the last one; the catalog is never a
   proof (I6); and plugging the disk in once per cleanup is cheap. The plans count what they
   leave out for this reason, by volume ("plug in VOLUME to plan N more entries, SIZE"). To
   revisit once inventories can be checked for bit rot (`pydfm verify`, 2.7, not planned yet): a
   volume checked recently could then count.
2. **Reflink deduplication: moved to phase 7**, with the hard links (I8, "on explicit request").
   Both are *space-sharing* actions, which keep every path but make it share its data with
   another one (shared extents, copied on write; or a shared inode, whose later edits change
   every path), a kind of plan of their own (no holding area; undoing one writes the data again,
   which needs the space freed). Reflinks do not exist on ext4, the file system of the
   developer's volumes (decision 1), and cannot be tested in the devcontainer (no btrfs or XFS
   mount, no root to make one): in phase 7, a CI job on the virtual machine of the runner (root
   there) can mount an XFS loop file. Phase 6 needs neither for its exit criterion.
3. **The MILP optimizer: step 6.7, optional** (as 4b.4), once the exit criterion is met with the
   greedy plans and these plans have been used on the developer's data: a dedupe plan reports the
   candidates refused because the copies of some of their contents all went with other victims,
   the sign of the overlapping backup sprawl where the optimizer pays (there the greedy plan
   frees 7 to 28 % less than the best one found, against 0.3 % on tree-shaped duplication:
   2.3.9). Then the comparison of HiGHS and CBC on the dense-sprawl instances (2.3.7), and an
   option `--optimize SECONDS` of the dedupe plans, whose plans the verifier checks as any other;
   the solver a `Suggests` of the `.deb`, imported by that option only.
4. **Where a plan is approved: on the command line only** (`pydfm plan`, `plans`, `apply`,
   `undo`). The TUI stays read-only (`query_only`, nothing written: its integrity surface and its
   tests unchanged), and helps choose the victims: `c` copies a path for `pydfm plan remove`. A
   plan builder in an interface (victims marked, the verifier's answer shown as they are) comes
   with the web UI (2.7, phase 5b), over the planning API of the library, then in the TUI if
   wanted.

*Further choices of this specification (to be confirmed):*
5. **Holding areas:** the Trash by default (the freedesktop.org specification, below), which the
   user knows and restores from in any file manager; a quarantine directory where the Trash
   cannot be used (the top directory of a mount not writable by the user and without an
   administrator's `.Trash`, as often for the internal disks of `fstab`), or for every victim
   (`--holding quarantine`). A victim with neither on its own mount is refused (V8).
6. **One list of kept patterns** (`[actions] keep`, `--keep`; the syntax of the rules) for both
   the reference roots of I8 and the kept paths and patterns of 2.3.10 (a reference root is a
   kept path): a kept entry is never a victim, nor is any directory holding one, and its copies
   are the first survivors chosen.
7. **Volatile places (fixes A12)**, built in and always in effect: every trash directory
   (`$XDG_DATA_HOME/Trash`, and `.Trash` and `.Trash-*` at the top directory of every mount), the
   quarantine directories, `/tmp`, `/var/tmp`, `$XDG_CACHE_HOME`, the cache directories of
   `CACHEDIR.TAG` (where the scans read the tags), the snapshot directories (named `.snapshots`,
   `timeshift` or `.zfs`); `[actions] volatile` and `--volatile` add patterns (rotating backups,
   such as rsnapshot's). Their copies are never survivors, and nothing in them is a victim. The
   reports keep counting every copy: an analysis proposes no deletion (the witnesses of a
   redundant directory show where its copies are, in the Trash as elsewhere).
8. **Plans are stored in the catalog** (schema version 4) **and short-lived:** a plan relies on
   the snapshots it was made from (its *basis*: the scan of every root analyzed), and is
   *outdated* as soon as one of them changes (a scan, a `forget`, another plan applied) but by
   its own actions; `pydfm apply` then refuses it ("make it again"). The survivors are not
   stored: the apply finds them again in the same basis. A plan is never read from a file
   (`--json` is an output).
9. **A plan analyzes the whole catalog** (as `where`): the survivors may be anywhere; its paths
   only choose its victims.
10. **`st_nlink` recorded** by the scan (regular files), so that the bytes freed are exact per
    inode: an inode with links outside the analysis frees nothing (the residual limit of 5a.0,
    `freed` in the report and the TUI included; the recoverable bytes of the groups stay an
    upper bound, phase 1). The snapshots made before version 4 do not know it, and the plans say
    so.
11. **A `remove` plan is all or nothing:** when the paths given cannot all go, no plan is made,
    and every violation is reported (each content whose valid copies would all go, with the
    victims holding them), rather than a part of the request dropped.
12. **Approval:** `pydfm apply PLAN` shows the summary of the plan and asks for `yes` on a
    terminal (`--yes` for scripts; without either, refused); `--check` makes every check and
    comparison of the apply but moves and writes nothing (the dry run of I8 on disk, `pydfm
    plan` being the dry run over the catalog).
13. **What a victim loses besides its data is reported, not compared:** its name and organization
    when its survivors have others (relation N against C: "kept under other names"), and its
    metadata (modes, owners, times, extended attributes: relation M of 2.3.1, never compared).
    Among equivalent survivors, the oldest file (`mtime_ns`) is kept, most likely the original.
14. **No `--paranoid` analysis** (I4): the bytes are compared where it matters, right before each
    action.

*Facts checked (scratch, 2026-12-02):*
- The Trash specification 1.0 (2014-01-02, https://specifications.freedesktop.org/trash/latest/):
  the home trash `$XDG_DATA_HOME/Trash` for the files of its file system; for another mount,
  `$topdir/.Trash/$uid` when the administrator's `$topdir/.Trash` has the sticky bit and is not a
  symbolic link (`$uid` created at once when missing), else `$topdir/.Trash-$uid` (created at
  once when missing); when neither can be used, the implementation trashes into the home trash
  (a copy, across file systems) or refuses, and never erases without confirmation. The info file
  `info/NAME.trashinfo` comes first, created with `O_EXCL` (another name when taken), then the
  entry is moved to `files/NAME`; `[Trash Info]`, `Path=` (the bytes of the path escaped as in
  URLs, RFC 2396; relative to `$topdir` in a top directory trash, absolute only in the home
  trash), `DeletionDate=YYYY-MM-DDThh:mm:ss` in local time; a name in `files/` never gives the
  original path (the info file does); `directorysizes` is an optional cache.
- `os.rename()` silently replaces an existing file; `renameat2(..., RENAME_NOREPLACE)` (glibc
  2.41, through `ctypes`) fails with `EEXIST` instead, and takes directory descriptors
  (`os.rename()` takes descriptors, but no flags).
- Moving a directory to another parent needs write permission on the directory itself (its
  `..`): `EACCES` for a directory of mode 0555, which can still be renamed in place.
- A rename between two mounts of one file system (a bind mount: the same `st_dev`) fails with
  `EXDEV`: a holding area must be on the victim's mount, not only on its file system.
- `python3-highspy` 1.10.0, `python3-pulp` 2.7.0 with `coinor-cbc` 2.10.12 (`PULP_CBC_CMD`) and
  `python3-scipy` 1.15.3 are in both devcontainers (for 6.7).

*Holding areas (`src/pydfm/actions.py`).*
- *Trash:* the home trash for the victims on the mount of `$XDG_DATA_HOME/Trash`, otherwise the
  trash of the top directory of the victim's mount (its mount point, from
  `/proc/self/mountinfo`), as the specification says (the directories created with mode 0700,
  opened without following symbolic links, owned by the user); never the home trash by a copy;
  a read-only mount has none. The info file first, then the move; `directorysizes` not
  maintained (an optional cache: to add if a file manager shows wrong sizes). The user empties
  the Trash (a file manager, `gio trash --empty`, `trash-empty`).
- *Quarantine:* `[actions] quarantine`, directories owned by the user, each serving the victims
  of its own mount: a victim goes to `QUARANTINE/PLAN/PATH`, `PATH` its path from the mount point
  (the directories created with mode 0700), so that the layout alone says where it came from;
  emptied by the user (`rm -r QUARANTINE/PLAN`).
- The holding area of every victim is found when the plan is made (the plan names it, and the
  directories it will create) and again when it is applied. The tests give their own (`Areas`):
  no test touches a real trash.

*Plans (`src/pydfm/plan.py`) and the verifier (`src/pydfm/verify.py`).* Plain data over an
`Analysis` (the index of each entry in `analysis.tree`, as in the browsing layer), computed in
O(N) passes with progress (phases `plan` and `verify`), cancellable as the analysis is. The
verifier imports nothing of the planners: it judges the entries of the victims alone, from the
classes, the class index and the masks of the analysis, and returns every violation found, not
only the first.

    @dataclass(frozen=True)
    class Roles:
        keep: tuple[str, ...] = ()        # never victims, nor the directories holding them
        volatile: tuple[str, ...] = ()    # added to BUILTIN_VOLATILE
        holding: str = "trash"            # or "quarantine"
        quarantine: tuple[str, ...] = ()  # one directory per mount

    @dataclass(frozen=True)
    class Victim:
        entry: int                        # in analysis.tree
        path: str
        kind: str
        size: int                         # its regular files, the ignored ones included
        files: int
        freed: int                        # the inodes all of whose st_nlink links go
        ignored: int                      # its ignored entries, which go with it
        ignored_bytes: int
        witnesses: tuple[Witness, ...]    # where its survivors are (as in 2.3.5)
        names_differ: bool                # some contents kept under other names
        holding: str                      # where it goes

    @dataclass(frozen=True)
    class Refusal:                        # a victim refused, or a candidate left out
        entry: int
        path: str
        rule: str                         # V1 ... V8
        detail: str                       # the content, unit, pattern or volume concerned

    @dataclass(frozen=True)
    class Plan:
        kind: str                         # remove, dedupe or clean
        victims: tuple[Victim, ...]       # in the order of application (preorder)
        refused: tuple[Refusal, ...]
        freed: int
        rules: Rules
        roles: Roles
        basis: tuple[Basis, ...]          # every root analyzed: its catalog id, scan, times
        waiting: tuple[Waiting, ...]      # what each unplugged volume would allow

    # pydfm.plan
    def plan_remove(analysis, paths, roles, *, hooks=NO_HOOKS) -> Plan: ...
    def plan_dedupe(analysis, directories, roles, *, min_size=1, hooks=NO_HOOKS) -> Plan: ...
    def plan_clean(analysis, directories, roles, *, ignore_rules=None, hooks=NO_HOOKS
                   ) -> Plan: ...                       # ignore_rules: those asked (V7)
    # pydfm.verify
    def verify(analysis, kind, victims, roles, *, ignore_rules=None, hooks=NO_HOOKS
               ) -> tuple[Refusal, ...]: ...            # () when accepted
    def survivors(analysis, victims, roles, entry) -> Sequence[int]: ...
    # pydfm.actions (plan: its number in the catalog)
    def apply(catalog, plan, *, areas=DEFAULT_AREAS, check=False, hooks=NO_HOOKS) -> Outcome: ...
    def undo(catalog, plan, paths=(), *, areas=DEFAULT_AREAS, hooks=NO_HOOKS) -> Outcome: ...

- `plan_remove()`: the victims are the entries at the paths given (V6 applied); the plan is made
  only if `verify()` accepts it, otherwise its refusals are the violations (question 11).
- `plan_dedupe()`: the candidates are the top-most entries inside the directories given that are
  neither kept, volatile, ignored nor inside a unit, complete and verified, freeing at least
  `min_size` bytes, and all of whose contents have a valid copy outside them (the containment of
  2.3.5 counted over the valid copies only); greedy, as in 2.3.7: by decreasing bytes freed (ties:
  the copy least preferred as a survivor first), a candidate is accepted when every content that
  it holds keeps a valid copy outside the victims accepted so far (the valid copies of each
  content counted, the count decreased by each victim accepted), and a candidate refused is
  replaced by its children that are candidates; then `verify()`. Its refusals list the candidates
  left out, with the contents whose copies all went with other victims (question 3).
- `plan_clean()`: the top-most entries matching the ignore rules asked (every one in effect by
  default) inside the directories given, with V7.
- `survivors()`: the valid copies of the contents of an entry outside the victims, the preferred
  first: the kept ones, then those outside the directories of the plan, then the oldest file,
  then the first in preorder.

*The catalog (schema version 4, migrated from 3 by the first command opening it for writing).*
`node.nlink` (the `st_nlink` of a regular file; NULL in the snapshots made before), and the plans
with their journal:

    CREATE TABLE plan (
        id INTEGER PRIMARY KEY,
        created_ns INTEGER NOT NULL,
        kind TEXT NOT NULL,          -- remove, dedupe or clean
        status TEXT NOT NULL,        -- proposed, applying, applied, partial, undone, outdated
        request TEXT NOT NULL,       -- JSON: the paths, options, rules and roles, the version
        basis TEXT NOT NULL,         -- JSON: every root analyzed, with its scan and times
        summary TEXT NOT NULL        -- JSON: the counts and bytes
    ) STRICT;
    CREATE TABLE action (
        plan_id INTEGER NOT NULL REFERENCES plan (id),
        position INTEGER NOT NULL,   -- the order of application
        volume_id INTEGER NOT NULL REFERENCES volume (id),
        fs_path BLOB NOT NULL,       -- the victim, in its file system
        kind INTEGER NOT NULL,
        ino INTEGER NOT NULL,
        parent_ino INTEGER NOT NULL,
        size INTEGER NOT NULL,
        freed INTEGER NOT NULL,
        status TEXT NOT NULL,        -- planned, moving, moved, skipped, restoring, restored
        holding BLOB,                -- where it goes, or went, in the same file system
        detail TEXT,                 -- why it was skipped, or not restored
        done_ns INTEGER,
        PRIMARY KEY (plan_id, position)
    ) STRICT, WITHOUT ROWID;

The `action` rows are the journal: `synchronous = FULL` on the connection of an apply or an undo
(2.5); one apply or undo at a time per catalog (an advisory lock on a file beside it, which the
system releases if the process dies, excluded from the scans as the files of the catalog are).
`pydfm plan`, `apply` and `undo` write to the catalog, besides `scan` and `forget`; `plans`
reads it, as `report` does.

*The apply (`actions.apply()`, `pydfm apply`).*
1. A plan is applied when it is `proposed`, or `applying` or `partial` (an interrupted or
   partial apply resumes), and its basis unchanged but by its own actions (otherwise refused:
   outdated); its analysis is loaded again (the same rules), and its remaining victims verified
   again.
2. The victims go by batches (1,000 at most, or about two seconds of work), in the order of the
   plan: the actions of a batch are marked `moving`, with the names chosen in their holding
   areas, in one synchronous commit; then, for each victim:
   1. its path is opened one directory at a time (`O_DIRECTORY | O_NOFOLLOW`): from the mount
      point to the root of its snapshot, directories of the same device; below, each one checked
      against the snapshot (kind and inode); its parent is kept open, so that no symbolic link or
      replaced directory on the way is followed afterwards;
   2. its subtree is walked as the scan walks it (`scandir` of a descriptor, one `lstat` per
      entry): every entry of the snapshot there and no other one, each of the same kind, inode,
      size, `mtime_ns` and `ctime_ns`, on the same device (no mount point); inside the entries
      matching an ignore rule, only the kinds and the device (a cache rewritten since the scan
      goes with its victim), a cache directory of `CACHEDIR.TAG` still tagged;
   3. each of its contents is compared with a survivor, the first of `survivors()` still as in
      its snapshot (opened the same way) whose data equal the victim's: two regular files
      compared byte for byte, chunk by chunk, both checked as in I5 (`fstat` before and after:
      the same state, the whole size read); a symbolic link by its target, a special file by
      its type and device number, an empty file or directory by its `lstat`, a unit entry by
      entry against the surviving unit; a hard link of the victim's inode by its inode alone;
   4. it is moved: the info file of the Trash created under the name chosen (`O_EXCL`; another
      one if taken meanwhile), then `renameat2(parent, name, holding, new_name,
      RENAME_NOREPLACE)` between the two directory descriptors (where the file system refuses
      the flag, `EINVAL`, the victim is skipped: never `os.rename()`).

   Any check that fails skips the victim (its info file removed), with the reason: changed since
   the scan, no survivor left as scanned, different bytes (reported apart: a digest collision or
   a faulty read, never expected), permission denied, no holding area.
3. The outcomes of the batch (`moved`, with the holding path, or `skipped`) and the removal of the
   moved victims from their snapshots (their key ranges; a victim that is a root: the root
   forgotten), with the time of the change in their roots (`updated_ns`, which outdates the
   other plans), in one synchronous transaction.
4. Progress (phase `apply`: the bytes compared, the victims done); Ctrl-C stops the comparison
   running, ends the batch as in 3 and exits with 130, `pydfm apply PLAN` resuming. The plan
   ends `applied` (every victim moved) or `partial` (some skipped: a plan made after a rescan may
   take them). An action left `moving` by a crash or a power cut is settled by the next `apply`
   or `undo` of its plan, from the disk: the victim at its path with its inode was not moved (an
   info file created for it is removed); found at its holding path, it was (`moved`, its
   snapshot updated); found nowhere, it is reported.

The apply reads every byte of the victims and of their survivors (the price of I8: about twice
the bytes of the victims); reading a survivor once for all the victims of its content in a batch,
and the size of the chunks on a hard disk, are left to the step.

*Undo (`actions.undo()`, `pydfm undo PLAN [PATH...]`).* The victims moved (those at the paths
given, or all), in the reverse order: one still at its holding path (the same inode), whose
original parent is still the same directory (`parent_ino`) and whose name is free, is moved back
by `renameat2(RENAME_NOREPLACE)`, then its info file removed; journaled as the apply
(`restoring`, then `restored`); reported: restored, already back (at its path with its inode:
restored from a file manager), gone (the Trash emptied), blocked (its name taken, its parent
gone). The undo works from the journal and the disk alone, whatever the catalog says; the entries
restored stay out of the snapshots until rescanned (the copies under-estimated, never
over-estimated), and it gives the directories to rescan (their files are read again: the renames
changed their `ctime`).

*Command line.*

    pydfm plan remove [OPTIONS] PATH...
    pydfm plan dedupe [OPTIONS] [--min-size SIZE] DIR...
    pydfm plan clean [OPTIONS] [--rule RULE]... DIR...
    pydfm plans [--json] [--all] [PLAN]
    pydfm apply [--yes] [--check] PLAN
    pydfm undo [--yes] PLAN [PATH...]

`OPTIONS`: `--json`, `--all`, `--keep PATTERN`, `--volatile PATTERN`, `--holding
trash|quarantine`, and the rules (`--ignore`, `--no-ignore`, `--ignore-cache-tags`, `--atomic`);
`--rule` names an ignore pattern in effect, or `CACHEDIR.TAG` for the cache directories; every
subcommand takes `--catalog` and `--config`, and the configuration gains `[actions]` (`keep`,
`volatile`, `holding`, `quarantine`). The directories of `dedupe` and `clean` are required (`/`
for everything): the scope of a plan that moves files is always explicit. `pydfm plan` prints
the number of the plan, its holding areas (and the directories to create), its totals (victims,
bytes freed, bytes kept by other links), its 50 largest victims by bytes freed (all with
`--all`; every one in JSON), each with where its contents are kept, the names lost and the
ignored entries going with it, what was left out and why, what waits for an unplugged volume,
the scan times of its basis, and the command to apply it; `pydfm plans` lists the plans (number,
kind, status, victims, bytes, date), or shows one with its journal. Exit statuses: `plan` 0 when
there is nothing to do (no plan stored), 1 when a plan is stored, 3 when a `remove` plan is
refused; `apply` and `undo` 0 when everything was done, 3 when some victims were skipped or not
restored, 130 on Ctrl-C; 2 for a usage or internal error everywhere (an unknown or outdated plan,
an apply without `--yes` nor a terminal).

*Tests.* The oracle (`oracle.py`) gains the invariants by brute force over a `Forest`: the valid
copies of each content outside a set of victims, the units and their references, the kept and
volatile patterns, the holding areas, the bytes freed per inode. Properties (`test_plan.py`, on
the trees of the properties of the rules, with hard links inside and outside the analysis
(`st_nlink`), units referring to each other, volatile and kept directories, roots not mounted,
unreadable entries): the verdict of `verify()` on any set of victims equals the oracle's (the
same violations); every plan of the three planners is accepted; a dedupe plan is maximal (each
candidate left out would break V1); the bytes freed are the oracle's; end to end, an accepted
plan applied to the scratch trees, then rescanned, leaves every content of the original trees
(their ignored entries aside) with a copy outside the holding areas, and an undo restores the
trees (layout and contents). Scenarios (`test_actions.py`), with a change injected right before
the move (hooks of the apply): a file of a victim rewritten with the same size and times (its
bytes), appended, replaced by a symbolic link; a new entry in a victim; an ancestor replaced by
a symbolic link; a survivor changed, deleted or replaced; the holding area replaced by a symbolic
link, its name taken meanwhile; a mount inside a victim (`unshare -Urm`); interruptions at every
point of a batch (a hook raising `KeyboardInterrupt`, a process killed), then the recovery; the
Trash (info files, names taken, an administrator's `.Trash` with or without the sticky bit or as
a symbolic link, `.Trash-$uid` created); permissions (a directory of mode 0555, a parent not
writable); A12 (copies only in the Trash, a cache, a snapshot directory) as a regression test;
the motivating cases of 2.3.10 (a clone's `.git` never alone, an exact copy of a whole project
removed, a clone whose `.git` differs refused, alternates pointing into a victim); an orphan
`.pyc` kept; survivors unplugged; the command line (the confirmation, `--yes`, `--check`, the
statuses, an outdated plan).

*Exit criterion, made precise:* the verdict of the verifier equals the oracle's on any trees and
sets of victims, and every plan of the planners is accepted (also with several thousand examples
each); on disk, no plan applied loses a content and every undo restores the trees, with the
changes and the interruptions above injected; a dedupe plan of the 10⁷-file synthetic tree is
made and verified in less time than its analysis.

*Steps:*
- *6.1 Tests first:* the oracle and the properties of the invariants, the scenarios, A12, all
  `xfail` (strict, reason "phase 6") until the next steps make them pass; the API expected
  through `support.py` (to adapt there if it differs, as in 4b.1).
- *6.2 The facts and the verifier* (fixes A12): `st_nlink` (the scan, `Tree.nlink` for the files
  with several links, `node.nlink`, the exact `freed` of the containment), the catalog schema
  version 4 (its tables created), `Roles` and the volatile places, `verify.py` (V1 to V7,
  `survivors()`, the references of V3 read on disk).
- *6.3 The planners and the plans:* `plan.py` (remove, dedupe, clean), the holding areas found
  (V8), the plans stored, `pydfm plan` and `pydfm plans` (text and JSON), `[actions]`.
- *6.4 The apply:* `actions.py` (the Trash and the quarantine, the checks, the comparisons and the
  moves), the journal, the snapshots updated, `pydfm apply` (`--check`, `--yes`, progress,
  Ctrl-C); the rules of `CLAUDE.md` for the actions (never `pydfm apply` outside a scratch tree,
  the holding areas of the tests).
- *6.5 Undo and recovery:* `pydfm undo`, the actions left `moving` settled, the end-to-end
  properties.
- *6.6 Finish:* the man page (the plans, the holding areas, the volatile places, the warnings),
  the README, `CLAUDE.md`, `CHANGES.rst`; the measurements (a dedupe plan of the 10⁷-file
  synthetic tree: planner, verifier, memory; the apply on a scratch tree of 10⁵ files: bytes
  compared and victims per second); the exit criterion checked.
- *6.7 (optional) The MILP optimizer:* question 3.

*Known limits, accepted:* between the last comparison and the move, a survivor rewritten in that
instant is not seen (the victim is in its holding area, not lost); the units of the roots not
mounted are not read for V3; a survivor inside a unit counts (2.3.10: a video kept by
`.git/lfs/objects/`, which `git lfs prune` may remove; flagged in the plan); the metadata of the
victims is never compared (question 13); a plan is as recent as its scans (the apply skips what
changed: rescan, then plan again).

## 3. Prospective: Changes of Technical Stack

Reference point: the *corrected* Python version of section 2 (I/O funnel, device-aware
threads, SQLite catalog), not the current code.

### 3.1 Where the Time Goes Once the Algorithm Is Right

Order of magnitude for an 8 TB volume of 10⁷ files with 10 % of redundant paths, with the
corrected Python version (model of 2.4.1 and measured ceilings of 2.9):

| Phase | HDD | SATA SSD | NVMe | Does the language matter? |
|---|---|---|---|---|
| Metadata scan, cold | seek-bound; hours if unordered (to be measured) | minutes *(est.)* | minutes *(est.)* | no: device latency |
| Metadata scan, warm (rescans) | ≈ 30 s with one process, ≈ 10 s with several | same | same | a little: a native walker would take a few seconds |
| Content reads, first scan (funnel) | ≈ 10 h *(model: adaptive, sorted by physical offset)* | ≈ 50 min *(model)* | ≈ 15 min (measured ceilings: 3.8 GB/s, 20k files/s) | only on NVMe, for the head + tail pass: Python's per-file overhead caps it at 12–22k files/s, far below the device's random-read capacity |
| Analysis (2.3) | 17 s | 17 s | 17 s | no |
| Rescan, nothing changed | metadata only: ≈ 1 min if the metadata cache is warm (128 GB), hours if cold (to be measured) | ≈ 1 min | ≈ 1 min | barely |

So a native engine would save almost nothing on an HDD, about 10 % on a SATA SSD, and perhaps
half of the first scan on an NVMe (mostly the head + tail pass, which a native engine could run
at the device's random-read rate), i.e. 5–10 minutes.
What a native language really brings is elsewhere: compact memory by default, no GIL to work
around, and a single binary.

The lesson of the existing tools agrees: on the fclones author's benchmark (1.46·10⁶ files,
316 GB, NVMe, cold cache), the C tools jdupes, fdupes and rdfind (5–6 min) are as far behind
fclones (35 s, Rust) as the Python dupeGuru (7 min 50 s), while the C rmlint (2 min 28 s) is
close to the Rust czkawka (2 min 09 s); on an independent HDD benchmark (1.5·10⁵ files, cold),
the C dupd (49 s) beats fclones (124 s). **The algorithm and the I/O strategy dominate; the
language comes second**, except for very large numbers of small files on fast SSDs, where the
per-file overhead of the interpreter becomes visible.

### 3.2 Candidates

| Option | What it brings over corrected Python | What it costs |
|---|---|---|
| **Hybrid Python + Rust** (PyO3 + maturin) | The hot loop (parallel walk, `lstat`, ordered reads, hashing) in Rust without the GIL, writing compact records straight into the catalog; Python keeps the analysis, the planner (SciPy/HiGHS), the web server and the tests. Proven pattern (`blake3`, `pydantic-core`, `polars` are built this way). | Two languages, an FFI boundary to design (batches, not one Python object per file), and, with decision 8, a compiled `.deb` (`python3-maturin` 1.8.3 and `cargo` are packaged in Debian 13; the Rust crates must then be vendored or come from Debian). |
| **Full Rust rewrite** | Everything above, plus a single static binary, compact memory everywhere (a file record in a few tens of bytes), strong typing for an integrity-critical tool, existing reference code (fclones: per-device pools, FIEMAP ordering, reflink). `cargo` 1.85 is packaged in Debian 13. | A rewrite, slower iteration on the analysis and the UI (the web frontend stays a JS SPA anyway), smaller pool of contributors. |
| **Go** | Simpler language, goroutines well suited to concurrent I/O, fast builds, static binaries, an excellent standard HTTP server for the UI, `fastwalk` (parallel walk), CGo-free SQLite (`modernc.org/sqlite`). `golang` 1.24 is packaged in Debian 13. | Garbage-collected memory (more than Rust), no easy embedding into Python (a separate process), thinner ecosystem for FIEMAP/dedupe ioctls. |
| **Reuse fclones as the file-level engine** | A battle-tested funnel with per-device pools and HDD ordering, for free: `fclones group --format json` gives the duplicate groups and every other file is unique; pydfm keeps the directory layer, the similarity analysis, the planner and the UI. | An external binary (not packaged in Debian), no byte-by-byte verification (pydfm must verify before acting anyway), a weaker cache validation (mtime in ms + length), and pydfm still needs its own metadata scan (types, errors, directory structure): only the hashing stage is saved. |
| C, C++, Zig | Nothing that Rust does not bring more safely. | Memory safety, productivity. |

### 3.3 Recommendation

1. **Build the corrected Python version first.** It fixes every integrity defect and most of
   the performance gap, since the bottlenecks are the storage and the algorithm. Keep a strict
   boundary: the scan engine writes the catalog, everything else reads it.
2. **Measure on the real volumes** (batch 2 below) against the device limits and against
   fclones/rmlint on the same trees.
3. **If, and only if,** the Python scan stays far from the device limits (typically on NVMe with
   millions of small files), write the scan engine in Rust behind the same catalog schema, as a
   PyO3 module (or a standalone binary writing the catalog). This hybrid is the most pragmatic
   step: it targets the only part where the language matters and keeps the Python ecosystem for
   the rest.
4. A full rewrite (Rust, or Go if simplicity matters more than peak efficiency) only makes sense
   if pydfm should become a single self-contained binary or a long-running service.

## 4. Decisions (answers of the developer, 2026-11-28)

1. **File systems: ext4.** Nothing in pydfm requires another one. What btrfs or XFS (with
   reflink, the default of current `mkfs.xfs`) would add: deduplication by shared extents
   (`FIDEDUPERANGE`), the safest possible action since the kernel compares the bytes itself and
   every path keeps working; and on btrfs, data checksums (bit-rot detection), snapshots (an
   undo point before a cleanup) and cheap change listings (`find-new`, `send --no-data`). On ext4
   the actions are limited to the Trash, a quarantine directory, or hard links. Changing the
   file system of an existing volume is a migration of its own, not worth it for pydfm alone.
2. **Disks: internal SATA and NVMe.** No USB bridge to work around; the HDD strategy stays
   supported but is not the priority.
3. **Actions:** approved by the user (possibly by batch), or automatic only if easily
   reversible; integrity first. This is I8: plan → verifier → user approval → apply with a
   journal; on ext4, "reversible" means Trash or quarantine, never a direct `unlink`.
4. **Duplicates are defined by contents only** (names ignored), with side effects handled and
   reported (names, structure, hard links, symlinks, metadata that would be lost): the C
   relation of 2.3.1, the N relation only as a label in the report.
5. **Re-hash only when the metadata says the file changed.** Agreed: it is I6. One correction:
   the mtime alone is not enough (tag editors, `rsync -t`, `cp -p`, `touch -r` restore it, and
   the coarse timestamps of Linux 6.12 make "modified just after hashing" invisible), hence
   size + `mtime_ns` + `ctime_ns` + inode, and the racy-timestamp rule. The question was about
   something else: should the first scan hash *every* file (complete inventory), or only the
   files that may have a duplicate (the funnel of 2.3.2, which skips files of unique size)? With
   answer 6, this matters (see there). **Decided:** three levels, chosen per volume, with the
   difference explicit in every interface:
   - *Preview* (metadata only, minutes, no read): groups by size and name, labelled
     "unverified";
   - *Analysis* (the funnel): exact duplicates among the volumes known to the catalog, reading
     only what can be a duplicate;
   - *Inventory*: every file fully hashed; needed for a volume that will be unplugged (answer
     6), and allows later bit-rot checks.
   Analysis and Inventory are *equally exact* for the volumes present: they differ by coverage
   for future comparisons, not by reliability (avoid calling Analysis "quick" in the UI). The
   catalog records the hash state of every file (none, partial, full) and the mode of every
   volume; unplugged inventoried volumes take part in the size groups (a new file whose size
   matches theirs gets hashed); a comparison involving an unplugged volume that was only
   analyzed reports "N files of volume X never hashed: uniqueness not established", never
   "unique". An analyzed volume can be upgraded to an inventory incrementally. Default:
   Inventory for volumes declared removable or backup, Analysis otherwise.
6. **One central catalog in the user's home, remembering unplugged disks.** Understood
   correctly. Consequences: volumes identified by file-system UUID with paths relative to the
   mount point (2.5); pydfm follows the XDG Base Directory specification (no more `~/.pydfm*`):
   the catalog lives in `$XDG_DATA_HOME/pydfm/`, i.e. `~/.local/share/pydfm/` (data, not cache: it holds
   the only knowledge of unplugged disks, so it must be backed up and not be wiped like a
   cache); and to answer "is this file also on my unplugged backup disk?", the files of that
   disk must have been fully hashed while it was plugged in, even those whose size was unique
   at that time: hence the inventory mode of answer 5.
7. **Near-duplicates: later, not in the MVP.** Metadata-only differences (tags, EXIF) in a
   version after the MVP: no vector database needed, a second "payload" hash that skips the tags is enough
   (2.3.8). Content differences (re-encoding) even later: perceptual hashes and audio
   fingerprints are compact binary codes searched by Hamming distance (BK-tree or multi-index
   hashing), which fits in RAM at 10⁷ files; a vector database (or a library such as FAISS)
   only becomes useful for semantic similarity with learned embeddings.
8. **Dependencies: Debian 13 packages only** (no PyPI, no `pipx`, no `uv`). The first answer
   allowed PyPI for reputable and actively maintained libraries; it was revised once running
   pydfm in a Podman container was ruled out (2.8): pydfm must install natively on Debian 13.
   Consequences in 2.8 (SHA-256 instead of BLAKE3, HiGHS or CBC instead of CP-SAT, a `.deb`
   package, development tools from Debian too). **Clarified on 2026-11-30:** the rule is that
   Debian 13 suffices, not that PyPI is forbidden to everyone. Every requirement (runtime, build,
   development) is available as a Debian 13 package at the version required (`~=` that version,
   checked by the CI with `pip --no-index`). Other users may install pydfm the classic way, from
   PyPI (pipx, pip, an editable installation for developers: first in the README); the
   developer, on their machine, and this development environment use only the installation with
   Debian 13 packages, without root and with nothing from PyPI (2.8).
9. **CLI + JSON first, maybe a TUI, then a Svelte web UI; the business core is an independent
   Python library.** Adopted: a `pydfm` library (scan, catalog, analysis, plans, without any UI
   dependency) with a documented API returning plain data, and thin front-ends on top (CLI,
   TUI, web server). Yes, it eases a partial move to Rust: the engine can be replaced behind
   the same API and the same catalog schema (3.3). **Revised on 2026-11-29:** the TUI is no
   longer optional: a fully functional read-only TUI comes first (phase 5a), then the web UI
   (phase 5b), both on the same browsing layer of the library.
10. **Python 3.13**, Debian 13's interpreter (`requires-python >= 3.13`). The first answer was
    3.14; revised with decision 8. What 3.14 would have brought is mostly the officially
    supported free-threaded build (threads running Python code in parallel), worth a few
    minutes per 10⁷ files on NVMe and nothing on HDD, and processes give the same parallelism
    on 3.13 (2.4.2); `asyncio` brings nothing for file I/O. The code does not rely on the GIL,
    and is also tested on 3.14 so that the next Debian release is a non-event.
11. **Yes:** keep the PyPI name `pydfm`, next version `4.0`, remove the Tk GUI, the Debian
    directory and `TODO.md`. **Decided:** a single command `pydfm` with subcommands
    (`pydfm scan`, `pydfm report`, later `pydfm tui` and `pydfm serve`), the TUI and web
    front-ends as optional parts whose dependencies are `Recommends`/`Suggests` of the `.deb`
    (or separate binary packages), and no `pydfm-nox` alias: 4.0 is a major version, and the old command has had practically no users
    since 2017. A `-cli` suffix would only be useful if the bare name were taken by another
    front-end.
12. **Yes:** a Rust component is acceptable later, if the measurements call for it.
13. **Content hash: SHA-256 by default** (I4). Collision resistance against attacks is not the
    goal in itself, but speed is not the bottleneck either: one core of SHA-256 is 4–10 times
    faster than an HDD or a SATA SSD, and on NVMe every hash measured (MD5, twice slower than
    SHA-256 here, included) reached the device ceiling with 8–16 threads; a full inventory of
    8 TB costs about one core-hour, hidden behind the 35 minutes of reading. SHA-256 also
    resists the publicly circulating colliding files and is interoperable. Configurable and
    recorded in the catalog; xxh3-128 as an option for CPUs without SHA acceleration (where
    SHA-256 drops to 0.4–0.5 GB/s per core), xxh3 for the head + tail prefilter, never a 64-bit
    hash for identity; byte-by-byte comparison before any action whatever the algorithm. To
    check in batch 2: SHA-256 at the cold NVMe ceiling (deduced from MD5, not measured).
14. **Ignored entries, atomic units and cleaning (2026-11-30).** The developer's three
    proposals (entries whose absence or difference does not matter, generated files cleaned
    automatically, version-control directories never touched) are adopted as challenged and
    specified in 2.3.10, with the answers proposed there: *ignored* entries are analyzed as if
    deleted beforehand (never copies, never poisoning; a directory holding only ignored entries
    is ignored too; nothing ignored by default, a recommended list in the documentation);
    version-control directories (`*.git`, `.hg`, `.svn`, `.bzr`, built in) are *atomic units*,
    one content each and never acted upon partially, rather than never touched (kept paths and
    patterns, phase 6, are for that), and a directory holding a `.git` is not a unit itself;
    cleaning comes only as plans of phase 6, over ignored entries. Phase 4b comes before step
    5a.1, with `CACHEDIR.TAG` as its last, optional step.
15. **Phase 6 before phase 5b (2026-12-02).** The safe actions come before the web UI, as the
    roadmap follows the priorities (integrity before comfort). Phase 6 relies only on finished
    phases (the analysis, the catalog, and phase 4b, whose cleaning plans of ignored entries
    2.3.10 already describes), whereas the web UI relies on phase 6 (its cleanup plan builder,
    the security of a local server that can delete files: 2.7), and is thus specified with the
    actions in place. The open points of phase 5a (the proposals of step 5a.6, the
    measurements on the host) do not block phase 6. It starts with its specification (step
    6.0, as 5a.0), in a session of its own, which settles the questions raised by this
    decision, each with a proposed answer for the developer to confirm:
    - a copy on an unplugged volume: I8 and decision 13 require comparing the bytes of each
      victim with its surviving copy right before acting, so an inventoried copy on an
      unplugged backup disk does not allow deleting the local one; to confirm, or to relax
      (the digests of the catalog alone, stated in the plan);
    - reflink deduplication (`FIDEDUPERANGE`): absent from ext4, the file system of the
      developer's volumes (decision 1), and not testable in the devcontainer (no btrfs or XFS
      mount, and no root to make one): in phase 6, or moved to phase 7;
    - the MILP optimizer: in phase 6, with the comparison of HiGHS and CBC (2.3.7), or later
      (the greedy plan is within 0.3 % of the optimum on tree-shaped duplication, 7 to 28 %
      below the best solution on dense backup sprawl: 2.3.9);
    - where a plan is approved: on the command line only (`pydfm plan`, `pydfm apply`), or
      also in the TUI, which would no longer be read-only.

**Still open:** the web UI (phase 5b) is to be written in Svelte (decision 9), whose build tools
come from npm, not Debian: building the static files at development time and shipping only
the result in the `.deb` keeps the runtime Debian-only; to be confirmed when phase 5b starts.
The open questions of the TUI (phase 5a) are settled in its specification (2.10, after the
status of phase 4), to be confirmed by the developer; those of decision 15 in the specification
of phase 6 (2.10, after the statuses of phase 5a), with the further choices made there, to be
confirmed by the developer too.

## 5. Proposed Next Batches

1. **Batch 1 (done):** this analysis, `CLAUDE.md` and this plan.
2. **Batch 2: decisions and measurements on real hardware.** Section 4 answered; measure the
   current and reference tools on a copy (or a read-only mount) of a real volume, on the real
   disks (an HDD in particular: the devcontainer only sees an NVMe and has no root for
   `drop_caches`). The devcontainer image now provides the reference tools (`rmlint`,
   `jdupes`, `fdupes`, `rdfind`, `czkawka-cli`, `fclones`), `hyperfine`, `fio`, `iostat` and the
   Rust toolchain (Go and Redis are not needed). Cold-cache figures still need root
   (`drop_caches`): run those on the host. Version the scripts of
   this analysis on the way (reproduction harness, random oracle, prototype, benchmarks): they
   were written in a temporary directory.
3. **Batch 3 onwards:** the phases of the roadmap (2.10), one phase per batch, each starting by
   its tests. Phase 0 done on 2026-11-29 (status at the end of 2.2), phases 1, 2 and 3 on
   2026-11-29, phase 4 on 2026-11-29 (status in 2.10; phase 3 still needs its measurements on
   the real disks). Phase 5a (the TUI) specified on 2026-11-29 (step 5a.0, in 2.10 after the
   status of phase 4). Phase 4b (ignored entries and atomic units, 2.3.10) specified and
   decided on 2026-11-30, before phase 5a (decision 14); its step 4b.1 (the tests) done the
   same day, its steps 4b.2 (the analysis), 4b.3 (the interfaces) and 4b.4 (`CACHEDIR.TAG`) on
   2026-12-01 (statuses at the end of 2.3.10). Steps 5a.1 (the browsing layer, without Textual),
   5a.2 (the skeleton of the Textual application) and 5a.3 (the tree browser and "where else is
   this?") done on 2026-12-01, steps 5a.4 (the duplicate groups, the redundant directories and
   the jumps between views), 5a.5 (the similar directories and the differences, marks
   included) and 5a.6 (the finish: Debian packaging, man page, README, `CLAUDE.md`, the
   measurements of the exit criterion on the synthetic tree) on 2026-12-02 (statuses in 2.10,
   after the steps of phase 5a). Phase 6 (the safe actions) put before phase 5b on 2026-12-02
   (decision 15), and specified the same day (step 6.0, in 2.10 after the statuses of phase 5a:
   its steps 6.1 to 6.7, and a proposed answer to each of its questions, those of decision 15
   first). Next: the developer's answers to these questions, then step 6.1 (the tests first)
   and the next steps of phase 6, then phase 5b (the web UI), one session per step. Still open
   meanwhile, without blocking phase 6: the developer's decisions on what the
   measurements of 5a.6 found (the interactions over 0.1 s, the quit during the load: its
   proposals), and the measurements on the host (phase 3 on the real disks,
   `benchmarks/calibrate.py`; phase 5a on the largest catalog, `benchmarks/tui.py`).

## Appendix: Reproduction Campaign (2026-11-28)

Each defect tagged *[verified]* was reproduced by building a minimal tree in a scratch
directory and running `PYTHONPATH=. python3 scripts/pydfm-nox --nodb <tree>` (or with a scratch
`--db`, or `HOME` redirected to a scratch directory for the default cache). The statistics on
random trees (section 1 introduction, B1, B3) come from a brute-force oracle written during the
same analysis, to be rewritten as the property-based tests of 2.2. The scenarios, to be turned
into regression tests (T3), now in `tests/test_regressions.py` (phase 0):

| Case | Tree | Result of pydfm 3.0.dev3 | Defects |
|---|---|---|---|
| symlinked root | `data/`, `data_link -> data`, args `data data_link` | `data == data_link` | A1 |
| bind mount | `mount --bind data data_bind` (`unshare -Urm`) | `data == data_bind`; same `(st_dev, st_ino)` | A1 |
| unreadable subdir | `P1 = P2 + secret/` (mode 000) | `P1 == P2`, one warning | A2, B2 |
| unreadable root | `ur` (mode 000) given with `u1 == u2` | `ur` skipped without any warning, exit 0 | A2, B2 |
| symlink | `P1 = P2 + link` | `P1 == P2` | A3 |
| special files | `P1 = {fifo, socket}`, `P2 = {2 empty files}` | `P1 == P2` | A4 |
| empty dir vs empty file | `P1 = {x/}`, `P2 = {x}` | `P1 == P2` | A5 |
| digest as content | `P1 = {S/{empty}}`, `P2 = {F = "d41d8cd9..."}` | `P1 == P2` | A6 |
| MD5 collision | Wang et al. 2004 pair in `A/` and `B/` | `A == B` | A7 |
| names differ | same 2 contents, different names | `P1 == P2`, nothing said | A10 |
| hard links | `a/song.mp3`, `b/song.mp3` same inode | reported as duplicate | A11 |
| hard-linked tree | `cp -al snap snap_copy` | `snap == snap_copy`, "DUPLICATED DIRECTORY" | A11 |
| internal duplicates | `P == Q`, each with `f == g` and `sub1 == sub2` | only `P == Q` | B1 |
| root member | `R1 == R2`, root `R3` = copy of `R1/sub` | only `R1 == R2`; `R3` nowhere | B1 |
| EXAMPLE2 | docstring of `remove_redundant_entries` | redundant file groups | B3 |
| unreadable file | one file mode 000 | `PermissionError`, no report | C1 |
| file moved during scan | 4 × 400 MB sparse files, a file renamed after 0.6 s | `FileNotFoundError`, no report | C2 |
| symlink + duplicates | `P1 != P2` sharing a file, symlink in P1 | `KeyError`, no report | C3 |
| unreadable subdir + duplicates | same with `secret/` | `KeyError`, no report | C4 |
| non-UTF-8 name | `caf\xe9.txt` | crash with the cache; crash on print with `en_US.UTF-8` | C5 |
| cache | 2 runs, same `--db` | 3/3 files rehashed on run 2 | D1 |
| `--db` | non-existent path | `error: ... is not a file` | D3 |
| empty items | 4 projects with `.keep` and `build/cache/` | `build/` dirs "duplicated", projects 50 % alike | F2 |
| newline in a name | `b/x\nc/report.txt` | printed as two paths | F4 |
| atime | file with atime 3 days old | atime updated by the scan | E10 |
