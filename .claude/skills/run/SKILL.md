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
`unshare -Urm sh -c 'mount --bind A B && PYTHONPATH=src python3 -m pydfm --nodb A B'`.

## Run the CLI

```bash
just run --nodb "$tree"            # PYTHONPATH=src /usr/bin/python3 -m pydfm --nodb "$tree"
```

**Always pass `--nodb`** (or `--db` on a pre-created file in a scratch directory, or set `HOME`
to a scratch directory): otherwise pydfm creates its cache `~/.pydfm.{dat,dir,bak}` in the
shared home directory. From Python: `from pydfm.core import analyze, report` with
`PYTHONPATH=src`.

The report order depends on the directory listing order and on Python's string hash seed:
compare two runs with `PYTHONHASHSEED=0`, or compare sorted outputs.

## Tests, lint, types

| Command | What |
|---|---|
| `just test` | the whole suite (about 20 s); `just test tests/test_cli.py -k version` for a subset |
| `just test-quick` | without the synthetic scale tests (about 10 s faster) |
| `just coverage` | tests with a coverage report (terminal, and HTML in `htmlcov/`) |
| `just lint` | isort and black checks, then pylint (`just format` reformats) |
| `just mypy` | strict type checking of `src` and `tests` |
| `just check` | lint, mypy and tests, like the CI |

`xfail` tests are expected (one per known defect, strict): a test that unexpectedly passes
(XPASS) fails the run and means that a defect is fixed, so remove its marker (see `CLAUDE.md`,
"Tests"). Golden reports: `PYDFM_UPDATE_GOLDEN=1 just test tests/test_golden.py`, then review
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
