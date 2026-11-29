"""Shared fixtures and Hypothesis profiles.

Hypothesis profiles (``HYPOTHESIS_PROFILE`` environment variable): ``dev`` (default) and
``ci`` (derandomized, for CI and package builds: the same examples on every run).
"""

import os
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest
from hypothesis import settings
from support import Entry, make_tree, restore_permissions

settings.register_profile("dev", max_examples=200, deadline=None)
settings.register_profile("ci", max_examples=200, deadline=None, derandomize=True)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))

TreeBuilder = Callable[[Mapping[str, Entry]], Path]


@pytest.fixture(name="tree")
def tree_fixture(tmp_path: Path) -> Iterator[TreeBuilder]:
    """Return a function creating entries in ``tmp_path`` and returning ``tmp_path``.

    The unreadable directories it creates get their permissions back at teardown.
    """
    unreadable: list[Path] = []

    def build(spec: Mapping[str, Entry]) -> Path:
        unreadable.extend(make_tree(tmp_path, spec))
        return tmp_path

    yield build
    restore_permissions(unreadable)


@pytest.fixture(name="home")
def home_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """An empty directory to use as ``HOME`` for the command line runs."""
    return tmp_path_factory.mktemp("home")
