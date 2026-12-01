"""Tests of the configuration file (pydfm.config)."""

from pathlib import Path

import pytest

from pydfm.config import Config, ConfigError, default_config_path, load_config, parse_size


@pytest.mark.parametrize(
    "text, size",
    [(0, 0), (1000, 1000), ("1000", 1000), ("4 KiB", 4096), ("4k", 4096), ("1.5G", 3 << 29)]
    + [("2 MB", 2_000_000), (" 7 b ", 7), ("1TiB", 1 << 40)],
)
def test_parse_size(text: str | int, size: int) -> None:
    assert parse_size(text) == size


@pytest.mark.parametrize("text", ["", "lots", "-1", "1 PB", "1.2.3", True, -5])
def test_parse_invalid_size(text: str | int) -> None:
    with pytest.raises(ValueError, match="invalid size"):
        parse_size(text)


def test_default_config_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert default_config_path() == str(tmp_path / "pydfm" / "config.toml")
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_config_path() == str(tmp_path / ".config" / "pydfm" / "config.toml")


def test_missing_default_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert load_config() == Config()
    with pytest.raises(ConfigError, match="no configuration file"):
        load_config(str(tmp_path / "missing.toml"))


def test_full_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", "/home/u")
    path = tmp_path / "config.toml"
    path.write_text(
        'catalog = "~/catalog.sqlite"\n'
        '[scan]\nexclude = [".git", "*.tmp"]\ncross_mounts = true\nmode = "preview"\n'
        'inventory = ["~/backup", "/media/disk"]\n'
        '[report]\nmin_size = "1 MiB"\n'
        '[rules]\nignore = ["__pycache__/", "*.py[co]"]\nignore_cache_tags = true\n'
        'atomic = ["*.photoslibrary/"]\n'
    )
    assert load_config(str(path)) == Config(
        catalog="/home/u/catalog.sqlite",
        exclude=(".git", "*.tmp"),
        cross_mounts=True,
        min_size=1 << 20,
        mode="preview",
        inventory=("/home/u/backup", "/media/disk"),
        ignore=("__pycache__/", "*.py[co]"),
        ignore_cache_tags=True,
        atomic=("*.photoslibrary/",),
    )


@pytest.mark.parametrize(
    "content, message",
    [
        ("catalog = 1", "catalog must be a string"),
        ("unknown = 1", "unknown key: unknown"),
        ("[scan]\nexcludes = []", r"unknown key in \[scan\]: excludes"),
        ("[scan]\nexclude = '*.tmp'", "exclude must be a list of strings"),
        ("[scan]\ncross_mounts = 'yes'", "cross_mounts must be true or false"),
        ("[scan]\nmode = 'quick'", "mode must be one of preview, analysis, inventory"),
        ("[scan]\ninventory = '/media'", "inventory must be a list of strings"),
        ("[report]\nmin_size = 'lots'", "invalid size"),
        ("[rules]\nignore = '*.pyc'", r"\[rules\] ignore must be a list of strings"),
        ("[rules]\natomic = [1]", r"\[rules\] atomic must be a list of strings"),
        ("[rules]\nignore_cache_tags = 1", r"\[rules\] ignore_cache_tags must be true or false"),
        ("[rules]\nignored = []", r"unknown key in \[rules\]: ignored"),
        ("scan = 1", r"\[scan\] must be a table"),
        ("[scan", "cannot read the configuration file"),
    ],
)
def test_invalid_config(tmp_path: Path, content: str, message: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(content)
    with pytest.raises(ConfigError, match=message):
        load_config(str(path))
