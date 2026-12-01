# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""The configuration file of the ``pydfm`` command (TOML), all keys optional::

    # $XDG_CONFIG_HOME/pydfm/config.toml (~/.config/pydfm/config.toml)
    catalog = "~/pydfm/catalog.sqlite"   # default: $XDG_DATA_HOME/pydfm/catalog.sqlite

    [scan]
    exclude = [".cache", "*.tmp", "~/.local/share/Trash"]
    cross_mounts = false
    mode = "analysis"                    # preview, analysis or inventory
    inventory = ["/media/backup"]        # roots at or inside these: inventory by default

    [report]
    min_size = "1 MiB"

    [rules]                              # PLAN.md 2.3.10, see pydfm.rules
    ignore = ["__pycache__/", "*.py[co]", ".mypy_cache/", ".pytest_cache/", ".ruff_cache/"]
    ignore_cache_tags = false            # true: directories with a valid CACHEDIR.TAG too
    atomic = ["*.photoslibrary/"]        # added to the built-in *.git, .hg, .svn and .bzr

The options of the command line take precedence (``--exclude``, ``--ignore`` and ``--atomic``
add patterns to these, ``--ignore-cache-tags`` sets ``ignore_cache_tags``, ``--no-ignore``
drops the ignore rules of the file, ``ignore_cache_tags`` included).
"""

__all__ = ["Config", "ConfigError", "default_config_path", "load_config", "parse_size"]

import os
import re
import tomllib
from dataclasses import dataclass
from typing import Any

from pydfm.contents import MODES


class ConfigError(Exception):
    """The configuration file cannot be used."""


@dataclass(frozen=True)
class Config:  # pylint: disable=too-many-instance-attributes
    """The settings read from the configuration file."""

    catalog: str | None = None
    """Path of the catalog (``~`` expanded), ``None`` for the default one."""
    exclude: tuple[str, ...] = ()
    cross_mounts: bool = False
    min_size: int = 0
    mode: str | None = None
    """What a scan reads (``preview``, ``analysis`` or ``inventory``), ``None`` for the
    default (``inventory`` for the roots inside :attr:`inventory` and on removable disks,
    ``analysis`` otherwise)."""
    inventory: tuple[str, ...] = ()
    """Directories whose roots are inventoried by default (backups, disks to unplug)."""
    ignore: tuple[str, ...] = ()
    """The ignore rules (:class:`~pydfm.rules.Rules`)."""
    ignore_cache_tags: bool = False
    """Whether the directories holding a valid ``CACHEDIR.TAG`` are ignored too."""
    atomic: tuple[str, ...] = ()
    """The atomic rules, added to the built-in ones (:class:`~pydfm.rules.Rules`)."""


_UNITS = {
    "": 1,
    "B": 1,
    "K": 1 << 10,
    "KIB": 1 << 10,
    "M": 1 << 20,
    "MIB": 1 << 20,
    "G": 1 << 30,
    "GIB": 1 << 30,
    "T": 1 << 40,
    "TIB": 1 << 40,
    "KB": 10**3,
    "MB": 10**6,
    "GB": 10**9,
    "TB": 10**12,
}

_SIZE = re.compile(r"\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]*)\s*")


def parse_size(text: str | int) -> int:
    """A size in bytes: ``1000``, ``"4 KiB"``, ``"1.5G"`` (binary: ``K``, ``KiB``... decimal:
    ``KB``, ``MB``...)."""
    if isinstance(text, int) and not isinstance(text, bool) and text >= 0:
        return text
    match = _SIZE.fullmatch(text) if isinstance(text, str) else None
    if match is None or match[2].upper() not in _UNITS:
        raise ValueError(f"invalid size: {text!r} (e.g. 1000, 4 KiB, 1.5G, 2 MB)")
    return int(float(match[1]) * _UNITS[match[2].upper()])


def default_config_path() -> str:
    """``$XDG_CONFIG_HOME/pydfm/config.toml`` (``~/.config/pydfm/config.toml``)."""
    config_home = os.environ.get("XDG_CONFIG_HOME", "")
    if not os.path.isabs(config_home):
        config_home = os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(config_home, "pydfm", "config.toml")


def load_config(path: str | None = None) -> Config:
    """Read the configuration file at ``path`` (by default :func:`default_config_path`, which
    may be missing)."""
    explicit = path is not None
    path = default_config_path() if path is None else path
    try:
        with open(path, "rb") as file:
            data = tomllib.load(file)
    except FileNotFoundError as error:
        if explicit:
            raise ConfigError(f"no configuration file at {path}") from error
        return Config()
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"cannot read the configuration file {path}: {error}") from error
    try:
        return _parse(data)
    except (TypeError, ValueError) as error:
        raise ConfigError(f"{path}: {error}") from error


def _table(data: dict[str, Any], name: str, keys: set[str]) -> dict[str, Any]:
    table = data.get(name, {})
    if not isinstance(table, dict):
        raise TypeError(f"[{name}] must be a table")
    unknown = sorted(set(table) - keys)
    if unknown:
        raise ValueError(f"unknown key in [{name}]: {', '.join(unknown)}")
    return table


def _parse(data: dict[str, Any]) -> Config:
    unknown = sorted(set(data) - {"catalog", "scan", "report", "rules"})
    if unknown:
        raise ValueError(f"unknown key: {', '.join(unknown)}")
    catalog = data.get("catalog")
    if catalog is not None and not isinstance(catalog, str):
        raise TypeError("catalog must be a string")
    scan = _table(data, "scan", {"exclude", "cross_mounts", "mode", "inventory"})
    exclude = _strings(scan, "scan", "exclude")
    cross_mounts = scan.get("cross_mounts", False)
    if not isinstance(cross_mounts, bool):
        raise TypeError("[scan] cross_mounts must be true or false")
    mode = scan.get("mode")
    if mode is not None and mode not in MODES:
        raise ValueError(f"[scan] mode must be one of {', '.join(MODES)}")
    report = _table(data, "report", {"min_size"})
    rules = _table(data, "rules", {"ignore", "ignore_cache_tags", "atomic"})
    ignore_cache_tags = rules.get("ignore_cache_tags", False)
    if not isinstance(ignore_cache_tags, bool):
        raise TypeError("[rules] ignore_cache_tags must be true or false")
    return Config(
        catalog=None if catalog is None else os.path.expanduser(catalog),
        exclude=exclude,
        cross_mounts=cross_mounts,
        min_size=parse_size(report.get("min_size", 0)),
        mode=mode,
        inventory=tuple(os.path.expanduser(path) for path in _strings(scan, "scan", "inventory")),
        ignore=_strings(rules, "rules", "ignore"),
        ignore_cache_tags=ignore_cache_tags,
        atomic=_strings(rules, "rules", "atomic"),
    )


def _strings(table: dict[str, Any], name: str, key: str) -> tuple[str, ...]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise TypeError(f"[{name}] {key} must be a list of strings")
    return tuple(value)
