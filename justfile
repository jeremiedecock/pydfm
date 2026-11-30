# justfile with some convenient quick ways to do common things.
# Run `just` (or `just help`) to list all the available recipes.

###############################################################################
## VARIABLES ##################################################################
###############################################################################

# Debian's Python (3.13 on Debian 13) and its python3-* packages (PLAN.md, decision 8), or the
# Python of the active virtual environment (an editable installation with the dev group, see
# the README). Override with `PYTHON=/usr/bin/python3.14 just test`, for instance.
PYTHON := env("PYTHON", if env("VIRTUAL_ENV", "") != "" { env("VIRTUAL_ENV", "") + "/bin/python" } else { "/usr/bin/python3" })

# Source directories checked by the formatters and linters
SOURCES := "src tests"


###############################################################################
## RECIPES ####################################################################
###############################################################################

# List all the available recipes (default)
help:
    @just --list

# Remove all build, test, coverage and Python artifacts
clean:
    -@echo "Remove generated files"
    -@rm -rvf build dist .pybuild src/*.egg-info
    -@rm -rvf .mypy_cache .pytest_cache .hypothesis htmlcov .coverage .coverage.*
    -@rm -rvf debian/.debhelper debian/debhelper-build-stamp debian/files debian/pydfm
    -@rm -vf debian/*.substvars debian/*.debhelper debian/*.debhelper.log
    -@find src tests -type d -name "__pycache__" -prune -exec rm -rf {} +

# Generate coverage report using pytest
coverage-pytest:
    {{PYTHON}} -m pytest --cov --cov-report=term

# Generate coverage report (HTML in htmlcov/)
coverage: coverage-pytest
    {{PYTHON}} -m coverage html

# Build the Debian package in a temporary copy of the tree (the .deb is copied to dist/)
deb *ARGS:
    #!/usr/bin/env bash
    set -euo pipefail
    build_dir="$(mktemp -d)"
    trap 'rm -rf "${build_dir}"' EXIT
    mkdir "${build_dir}/pydfm"  # dpkg-buildpackage writes its output in the parent directory.
    # The tracked and untracked files, except the ignored ones and the deleted ones.
    git ls-files --cached --others --exclude-standard -z \
        | while IFS= read -r -d '' path; do [[ -e "${path}" ]] && printf '%s\0' "${path}"; done \
        | xargs -0 cp -a --parents -t "${build_dir}/pydfm"
    (cd "${build_dir}/pydfm" && dpkg-buildpackage -us -uc -b {{ARGS}})
    mkdir -p dist
    cp -v "${build_dir}"/*.deb dist/

# Reformat the code with black and isort
format:
    {{PYTHON}} -m isort {{SOURCES}}
    {{PYTHON}} -m black {{SOURCES}}

# Run linters on the project (formatting checks and pylint)
lint:
    {{PYTHON}} -m isort --check-only --diff {{SOURCES}}
    {{PYTHON}} -m black --check --diff {{SOURCES}}
    {{PYTHON}} -m pylint {{SOURCES}}

# Check for type errors
mypy:
    {{PYTHON}} -m mypy

# Run pydfm from the source tree (e.g. `just run scan --catalog /tmp/c.sqlite DIRECTORY`)
run *ARGS:
    PYTHONPATH=src {{PYTHON}} -m pydfm {{ARGS}}

# Run the tests
test *ARGS:
    {{PYTHON}} -m pytest {{ARGS}}

# Run the tests, without the synthetic scale tests (about 10 s faster)
test-quick *ARGS:
    {{PYTHON}} -m pytest -m "not scale" {{ARGS}}

# Run every check of the CI (lint, mypy, tests)
check: lint mypy test

# Remove trailing spaces
trailing-spaces:
    find src tests -name "*.py" -exec perl -pi -e 's/[ \t]*$//' {} \;
