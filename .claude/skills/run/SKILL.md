---
name: run
description: Use when pydfm must be run, tested, linted, packaged or checked end-to-end in this devcontainer (e.g. to verify that a change works on a real directory tree). Covers building scratch trees (never the developer's data), running the CLI from the source tree without touching HOME, the test and lint recipes, and the .deb build.
---

# Running pydfm (agent workflow)

pydfm is a command line tool and a library: there is no server to start. Everything runs with
Debian's `/usr/bin/python3` and Debian packages, from the source tree, without installing
anything (never `pip install`, see `CLAUDE.md`).

## Never on real data

Run pydfm only on trees built for the purpose in a scratch directory:

```bash
tree="$(mktemp -d)"
mkdir -p "$tree"/{P1,P2} && echo same > "$tree/P1/a" && echo same > "$tree/P2/a"
```

Special cases: `mkfifo`, `ln -s`, `ln` (hard links), `chmod 000` (works: the agent is not
root; give the permissions back before `rm -rf`), a non-UTF-8 name with
`python3 -c "open(b'$tree/caf\xe9.txt', 'wb')"`, a bind mount inside a user namespace with
`unshare -Urm sh -c 'mount --bind A B && PYTHONPATH=src python3 -m pydfm A B'`.

## Run the CLI

```bash
just run "$tree"                   # PYTHONPATH=src /usr/bin/python3 -m pydfm "$tree"
just run --json "$tree" | jq .     # the same data as JSON
```

pydfm writes nothing anywhere (no cache since phase 1; the catalog of phase 2 will live in
`$XDG_DATA_HOME/pydfm/`: then set `HOME` or `XDG_DATA_HOME` to a scratch directory). The exit
status tells what was found: 0 nothing, 1 duplicates, 2 usage or internal error, 3 partial
analysis. Live progress appears on stderr only when it is a terminal. From Python:
`from pydfm.core import analyze` and `from pydfm.report import format_text, to_json`, with
`PYTHONPATH=src`. Mount points below a root are not entered (`--cross-mounts` enters them):
to test them without root, bind-mount in a user namespace as above, or pass fake mounts to
`pydfm.scan.scan(roots, mounts=[...])`.

The report order is deterministic (entries in name order, groups by decreasing recoverable
bytes): two runs on the same tree give the same report.

## Tests, lint, types

| Command | What |
|---|---|
| `just test` | the whole suite (about 20 s); `just test tests/test_cli.py -k version` for a subset |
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

## Clean up

`just clean` removes the build, test and cache artifacts; remove the scratch trees you created
(`chmod -R u+rwx "$tree" && rm -rf "$tree"`).
