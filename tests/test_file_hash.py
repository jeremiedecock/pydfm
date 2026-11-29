"""Unit tests of the file hash functions (module ``pydfm.file_hash``)."""

from collections.abc import Callable

import pytest
from support import DATA_DIR

from pydfm import file_hash

# Known digests of tests/data/test_file.{txt,bin,empty}.
DIGESTS = {
    "md5sum": (
        "335387a52cfc8f1d3fda510b12dfc200",
        "8c1379aa4207f5b4b801a49b75e826c8",
        "d41d8cd98f00b204e9800998ecf8427e",
    ),
    "sha1sum": (
        "b4283c4fbc88317115315f876743fd7580c29d4b",
        "ff7bbd6d6841f319537b3ed8dc9f1236afd931b3",
        "da39a3ee5e6b4b0d3255bfef95601890afd80709",
    ),
    "sha256sum": (
        "53fabd3b1665f9aa789fd9473d93312d4f80ee16ad7eff73c6f59845ca476d94",
        "313e519e72b34ff63fc0bc1a4d0ed056244e2d3af8863be89b3bc37f280a8282",
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    ),
    "sha512sum": (
        "cda20ce1aad439986c151cc7b5002cee5c9cf5997381623ff6988e6d221d9696"
        "8c71b79b6bab80226a262b8831538a6427cdd798ecabca76ed2de54b04081921",
        "91af89302f34c9a477162836afbc6cd74b70216ffe6c5c04165aafdf81a2540e"
        "6908d46e5ea53247d2ece695fad84a99662fbdd8632357701285bc01c0cca8c6",
        "cf83e1357eefb8bdf1542850d66d8007d620e4050b5715dc83f4a921d36ce9ce"
        "47d0d13c5d85f2b0ff8318d2877eec2f63b931bd47417a81a538327af927da3e",
    ),
}


@pytest.mark.parametrize("function_name", sorted(DIGESTS))
@pytest.mark.parametrize(
    "index, file_name", enumerate(["test_file.txt", "test_file.bin", "test_file.empty"])
)
def test_known_digests(function_name: str, index: int, file_name: str) -> None:
    function: Callable[[str], str] = getattr(file_hash, function_name)
    assert function(str(DATA_DIR / file_name)) == DIGESTS[function_name][index]


@pytest.mark.parametrize("chunk_size", [1, 7, 2**12, 2**20])
def test_chunk_size_does_not_change_the_digest(chunk_size: int) -> None:
    path = str(DATA_DIR / "test_file.bin")
    assert file_hash.sha256sum(path, chunk_size) == DIGESTS["sha256sum"][1]
