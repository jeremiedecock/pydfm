Changelog
=========

4.0 (unreleased)
----------------

Development version: see ``PLAN.md`` for the roadmap and the known defects.

Phase 0 (safety net), the analysis and its report being unchanged:

- ``src/`` layout and ``pyproject.toml`` (setuptools) instead of ``setup.py``; Python 3.13 or
  later, type hints checked by mypy (strict), formatting with black and isort, linting with
  pylint.
- A single ``pydfm`` command (console entry point, also ``python3 -m pydfm``) replacing the
  ``pydfm-nox`` script; the Tk GUI (the former ``pydfm`` script) is removed.
- One library function, ``pydfm.core.analyze()``, instead of the pipeline copied in each
  script; ``pydfm.core.report()`` formats its result.
- Tests: one regression test per verified defect (``xfail`` until fixed), a brute-force
  oracle with property-based tests (Hypothesis), golden reports of ``tests/data``, synthetic
  scale tests.
- Debian packaging with dh-python (``debian/``), replacing ``misc/debian/`` and
  ``debian8-dist.sh``; ``misc/tools/check`` removed (its unique count was wrong).
- A ``justfile``, a ``debian:trixie`` development container, GitHub Actions CI, and
  instructions for AI agents (``CLAUDE.md``, ``.claude/skills/``).

Phase 1 (a correct read-only analyzer):

- New analysis: exact canonical classes of files and directories (no more false duplicates
  from symbolic links, special files, empty or unreadable directories, digest confusions or
  MD5 collisions), SHA-256 content digests, groups shown once per distinct position (no
  duplicate hidden inside duplicated directories or with a root, groups collapsed).
- Integrity: roots resolved and scanned once, aliases (bind mounts) and hard links reported
  as the same data, mount points not entered by default (``--cross-mounts``), entries that
  cannot be read or that change during the scan recorded and never claimed as duplicates,
  files opened without following links, blocking or updating their access time.
- Robustness: no error aborts the run any more; exit statuses 0 (nothing found), 1
  (duplicates found), 2 (usage or internal error), 3 (partial analysis).
- New report: sizes, copies, names identical or not, sorted by recoverable bytes, sections
  for the duplicates inside duplicated directories, hard links, empty items, errors and mount
  points not entered; escaped paths; ``--json``; progress on stderr.
- Removed: the digest cache (``--db``, ``--nodb``, ``--printdb``, ``--cleardb``; the catalog
  of phase 2 replaces it), the directory likeness (phase 4 replaces it), the
  ``pydfm.file_hash`` and ``pydfm.database`` modules. Library API: ``pydfm.core.analyze()``,
  ``pydfm.report.format_text()`` and ``to_json()``.

Phase 2 (catalog and incremental scans):

- Subcommands: ``pydfm scan ROOT...`` (into a catalog), ``pydfm report [PATH...]``,
  ``pydfm where PATH...`` (every copy of a file or of a directory's contents) and
  ``pydfm forget ROOT...``; the form ``pydfm DIRECTORY...`` is gone.
- A SQLite catalog in ``$XDG_DATA_HOME/pydfm/catalog.sqlite`` (``--catalog`` to choose
  another one): volumes identified by file-system UUID (a disk mounted elsewhere keeps its
  catalog, an unplugged one stays known), a snapshot of each root (a rescan of a part of a root
  replaces that part), the digests of the files read.
- Incremental scans: a file is read again only when its inode, size, ``mtime`` or ``ctime``
  changed, or when it had changed within a few seconds of being read (racy timestamps);
  ``--rehash`` reads everything. The digests are committed every two seconds: an interrupted
  or crashed scan resumes when run again.
- ``scan --exclude PATTERN`` (names, or absolute paths; the directories holding excluded
  entries are never duplicates), ``report --min-size SIZE``, a configuration file
  (``$XDG_CONFIG_HOME/pydfm/config.toml``: catalog, excludes, cross mounts, minimum size).
- Reports from the catalog show when each root was scanned; a directory or file met twice
  because it moved between the scans of two roots is never reported as its own duplicate.
- Library API: ``pydfm.catalog.Catalog`` (``scan()``, ``analyze()``, ``locate()``,
  ``forget()``), ``pydfm.core.locate()``, ``pydfm.config``, ``pydfm.volumes``.

Phase 3 (scale and speed):

- The I/O funnel: files of a unique size are not read, large ones are compared by their head
  and tail first, only the candidates are hashed in full; among every snapshot of the
  catalog (the files of other trees are read when needed, if mounted).
- Scan modes (``--mode``): ``preview`` (nothing read, candidates only), ``analysis``,
  ``inventory`` (everything, by default on removable disks and in the configured
  ``inventory`` directories); unverified candidates in the report.
- Reads by several processes per disk (one in disk order on hard disks), kind of disk
  detected from sysfs (``--device-type``, ``--readers``), ``posix_fadvise`` so that a scan
  does not flush the page cache.
- Less memory (about 480 bytes per entry at the peak of an analysis); a synthetic 10⁷-file
  scale test; ``benchmarks/calibrate.py``; catalog schema version 2 (version 1 is upgraded by
  the first scan).

Phase 4 (similarity and containment):

- The report lists the directories whose contents all exist elsewhere without being exact
  copies, then those whose contents almost all exist elsewhere (at least 95 % of their bytes)
  with what is found nowhere else, each with the directories holding its copies and the bytes
  its deletion would free (``redundant`` in the JSON report).
- ``pydfm similar [PATH...]``: the pairs of similar directories, by bytes in common (contents
  of the files, names and organization ignored), with ``--min-similarity``, ``--min-size``,
  ``--limit`` and ``--json``.
- ``pydfm diff DIR_A DIR_B``: what was renamed or moved, modified, or is only in one of two
  directories, with ``--json``.
- Library API: ``pydfm.compare`` (``similar()``, ``compare()``), ``Analysis.redundant`` and
  ``Analysis.containment`` in ``pydfm.core``.

Phase 4b (ignored entries and atomic units):

- Ignore rules (``--ignore PATTERN``, ``--no-ignore``, ``ignore`` in the new ``[rules]`` table
  of the configuration; nothing ignored by default, a recommended list in the README and the
  man page): the ignored entries are analyzed as if they had been deleted (never compared,
  never a copy, never making their directories incomplete nor the analysis partial), and a
  scan does not read their files (but in inventory mode), nor those of the other snapshots
  that the rules ignore. The reports show the copies "identical except ignored entries", with
  the number and bytes of the ignored entries of each copy (also for the redundant directories,
  ``where``, ``similar`` and ``diff``), and what each rule ignores with the directories holding
  the most.
- The cache directories (``--ignore-cache-tags``, ``ignore_cache_tags`` in ``[rules]``): the
  directories holding a valid ``CACHEDIR.TAG`` (https://bford.info/cachedir/, written by
  pytest, mypy, ruff and cargo) are ignored too, a scan with this rule reading the first 43
  bytes of these files and recording the cache directories in the catalog (a report with the
  rule over a scan without it compares them, and says so).
- Version-control directories (``.git``, bare repositories ``NAME.git``, ``.hg``, ``.svn``,
  ``.bzr``) are atomic units: one content each, compared whole (names included); nothing
  inside them is reported by itself any more (the duplicates found only inside repositories
  are counted, the copies inside one and the units in a group are flagged), they are never
  redundant directories, and a directory holding one is redundant only if an identical one
  exists elsewhere. ``--atomic PATTERN`` (``atomic`` in ``[rules]``) adds units.
- Every report, text and JSON, states the rules in effect; each root shows the rules of its
  scans when they differ (the files that they ignored are then never hashed).
- ``scan --exclude`` patterns ending with ``/`` match directories only (``build/`` was read as
  the path ``$PWD/build``).
- Catalog schema version 3: the rules of the scans of each snapshot (versions 1 and 2 are
  upgraded by the first scan), and the cache directories found by the scans with the rule.
- Library API: ``pydfm.rules`` (``Rules``, ``Masks``); ``ignore`` and ``atomic`` patterns and
  ``ignore_cache_tags`` for ``Catalog.scan()``, ``Catalog.analyze()``, ``Catalog.locate()``
  and ``pydfm.core.analyze()``; ``Root.rules``, ``ScanResult.rules`` and ``issues``,
  ``Analysis.ignored_directories``, ``pydfm.core.files_to_read()``, the ``files`` of
  ``read_contents()``; ``scan(cache_tags=True)``, ``Tree.tagged`` and ``read_cache_tag()`` in
  ``pydfm.scan``.

Phase 5a, step 5a.1 (the browsing layer of the TUI, without Textual):

- ``pydfm.browse.Browser``: the queries of the views of the coming TUI (and web UI) over an
  analysis, as plain data, paged: the figures of any entry (size, files, bytes not known, bytes
  found nowhere else and freed by its deletion, ignored bytes, share of duplicated bytes,
  copies, group, atomic units), the children of a directory sorted by any figure, the groups
  of each section of the report filtered by size, names and directory, the redundant
  directories, every copy of an entry, the issues, the similar directories and the
  differences between two directories; under 0.1 s per query on the 10⁷-file synthetic tree.
- Progress hooks with cancellation (a callback raising an exception) for the loading of a
  catalog, the analysis, the browser, ``similar()`` and ``compare()``: phases ``load``,
  ``analyze``, ``browse``, ``similar`` and ``compare``, by passes (``Progress.step`` and the
  new ``Progress.total``).
- ``pydfm where`` (``locate()``) finds the copies of an entry from the index of the classes
  instead of scanning every entry.
- Library API: the index of their entries in the tree analyzed (``entry``, ``entries``) in the
  groups' members, hard links, redundant directories, their witnesses and contents found
  nowhere else, copies, sides and entries of a comparison, and the directories holding ignored
  entries (the JSON formats do not change); ``Containment`` figures for every entry;
  ``pydfm.core.state_of()``, ``copy_of()`` and ``holds_same_data()``; ``Catalog.load()`` and
  ``analyze()``, ``analyze_tree()``, ``similar()`` and ``compare()`` take ``hooks``.

Phase 5a, steps 5a.2 to 5a.6 (the TUI):

- ``pydfm tui [PATH...]``: a read-only front-end in the terminal (Textual), over what
  ``report``, ``similar``, ``diff`` and ``where`` tell of the paths given or of the whole
  catalog, with their rules and minimum size. It loads the analysis showing its progress, then
  shows five views: the overview (the roots, the head of the report, the findings, the issues),
  the tree in the manner of ``ncdu`` (the bytes of each entry found nowhere else, freed by its
  deletion, and the share with a copy, sorted by any of them, with flags), the duplicate groups
  by section filtered by size, names and directory, the redundant directories with their
  witnesses, and the similar directories with what differs between two of them; "where else is
  this?" for any entry, and keys jumping from any entry to the tree, its copies, its group, or a
  diff with a marked directory. Every list is paged; the computations whose cost grows with
  what they compare run in the background, cancellable. Copying a path (OSC 52) and opening a
  directory in the file manager (``xdg-open``) are refused when unsafe. See ``man pydfm`` for
  the keys.
- Textual is needed by ``pydfm tui`` only: the ``tui`` extra (``pipx install "pydfm[tui] @
  git+https://..."``), ``Recommends: python3-textual`` in the Debian package (also needed by
  the tests that its build runs), and in the ``dev`` dependency group.
- Library API: ``Browser.roots(order=)``, ``position()``, ``copies()`` and ``mounted()``,
  ``Browser.where()`` with progress hooks (phase ``where``); ``Member.same_data_entries``;
  ``pydfm.report.root_notes()`` and ``summary_lines()`` (the head of the text report).
- ``benchmarks/tui.py``: times the load, the memory and the interactions of the TUI over a
  catalog (or over a synthetic one of any size).

0.1 (2010-02-16)
----------------

Initial version.


0.2 (?)
-------

Changes:

- ?


0.3 (2015-11)
-------------

Changes:

- change the package name (from `clonefinder` to `pydfm`)
- miscellaneous updates and bug fixes

