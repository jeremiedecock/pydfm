---
name: run
description: Use when pydfm must be run, tested, linted, packaged or checked end-to-end in this devcontainer (e.g. to verify that a change works on a real directory tree). Covers building scratch trees (never the developer's data), running the CLI from the source tree without touching HOME, the test and lint recipes, and the .deb build.
---

# Running pydfm (agent workflow)

pydfm is a command line tool and a library: there is no server to start. Everything runs with
Debian's `/usr/bin/python3` and Debian packages, from the source tree, without installing
anything. The only installation allowed here is the developer's, with Debian 13 packages only
(see "Check an installation" below and `CLAUDE.md`): never the classic ones of the README,
never `pip` without `--no-index`.

## Never on real data

Run pydfm only on trees built for the purpose in a scratch directory:

```bash
tree="$(mktemp -d)"
mkdir -p "$tree"/{P1,P2} && echo same > "$tree/P1/a" && echo same > "$tree/P2/a"
```

Special cases: `mkfifo`, `ln -s`, `ln` (hard links), `chmod 000` (works: the agent is not
root; give the permissions back before `rm -rf`), a non-UTF-8 name with
`python3 -c "open(b'$tree/caf\xe9.txt', 'wb')"`, a bind mount inside a user namespace with
`unshare -Urm sh -c 'mount --bind A B && PYTHONPATH=src python3 -m pydfm scan --catalog C A B'`.

## Run the CLI

pydfm writes only its catalog (`$XDG_DATA_HOME/pydfm/catalog.sqlite` by default), and the
home directory is shared with other devcontainers: always use a scratch catalog, with
`--catalog` on every command or `XDG_DATA_HOME` pointing to a scratch directory (and
`XDG_CONFIG_HOME` too, so that no configuration file of the developer applies).

```bash
export XDG_DATA_HOME="$(mktemp -d)" XDG_CONFIG_HOME="$(mktemp -d)"
just run scan "$tree"              # PYTHONPATH=src /usr/bin/python3 -m pydfm scan "$tree"
just run scan "$tree"              # again: nothing is read ("not read again: N files")
just run report "$tree"            # the duplicates, from the catalog
just run report --json "$tree" | jq .
just run where "$tree/P1"          # every copy of P1
just run similar "$tree"           # the pairs of similar directories
just run diff "$tree/P1" "$tree/P2"  # what differs between two directories
```

The exit status tells what was found: 0 nothing, 1 duplicates (or similar pairs, differences,
copies), 2 usage or internal error, 3 partial scan or analysis, 130 interrupted. Live progress appears on stderr
only when it is a terminal. From Python, with `PYTHONPATH=src`: `pydfm.catalog.Catalog`
(`Catalog(":memory:")` for experiments: `scan()`, `analyze()`, `locate()`), or
`pydfm.core.analyze()` (in memory, no catalog), `pydfm.compare.similar()` and `compare()` on
an analysis, and `from pydfm.report import format_text, to_json`. Files just written are *racy* for 3 s (`RACY_MARGIN_NS`): a second scan right away
reads them again; pass `hooks=Hooks(clock=lambda: time.time_ns() + 3600 * 10**9)` to pretend
that time has passed. Mount points below a root are not entered (`--cross-mounts` enters
them): to test them without root, bind-mount in a user namespace as above, or pass fake mounts
to `pydfm.scan.scan(roots, mounts=[...])`.

The report order is deterministic (entries in name order, groups by decreasing recoverable
bytes): two runs on the same tree give the same report.

## Tests, lint, types

| Command | What |
|---|---|
| `just test` | the whole suite (about 30 s); `just test tests/test_cli.py -k version` for a subset |
| `just test-quick` | without the synthetic scale tests (about 10 s faster) |
| `just coverage` | tests with a coverage report (terminal, and HTML in `htmlcov/`) |
| `just lint` | isort and black checks, then pylint (`just format` reformats) |
| `just mypy` | strict type checking of `src` and `tests` |
| `just check` | lint, mypy and tests, like the CI |

`xfail` tests are expected (one per known defect not fixed yet, strict): a test that
unexpectedly passes (XPASS) fails the run and means that a defect is fixed, so remove its
marker (see `CLAUDE.md`, "Tests"). Golden reports: `PYDFM_UPDATE_GOLDEN=1 just test tests/test_golden.py`, then review
the diff.

## Debian package

`just deb` copies the tree (tracked and untracked files, not the ignored ones) to a temporary
directory, runs `dpkg-buildpackage -us -uc -b` there (the tests run during the build) and
copies the `.deb` to `dist/`. Extra arguments go to `dpkg-buildpackage` (e.g. `just deb -d`
when a build dependency is missing from the container). Inspect it with
`dpkg-deb -c dist/*.deb`; installing it needs root (ask the developer).

## Check an installation

The installation with Debian 13 packages only (README), with Debian's Python (`python3` may be
another one in the PATH), from a copy of the tree (`pip` builds in the source directory) into
a scratch directory, never the shared home:

```bash
work="$(mktemp -d)" && cp -a . "$work/src"
/usr/bin/python3 -m venv --system-site-packages "$work/venv"
(cd "$work/src" && "$work/venv/bin/pip" install --no-cache-dir --no-index --no-build-isolation .)
"$work/venv/bin/pydfm" --version
# Debian 13 satisfies every requirement of the dev group (as the CI checks):
(cd "$work/src" && "$work/venv/bin/pip" install --dry-run --no-cache-dir --no-index --group dev)
```

The classic installations of the README (pipx, pip and PyPI, editable with the dev group)
download from PyPI: only the CI runs them (job `classic`).

## Clean up

`just clean` removes the build, test and cache artifacts; remove the scratch trees you created
(`chmod -R u+rwx "$tree" && rm -rf "$tree"`).
