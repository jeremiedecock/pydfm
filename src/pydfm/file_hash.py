# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""Compute the hash (message digest) of a file.

See https://docs.python.org/3/library/hashlib.html for more information.
"""

__all__ = ["compute_files_hash", "md5sum", "sha1sum", "sha256sum", "sha512sum"]

import hashlib
import os

# 4 KiB reads (E4 in PLAN.md: 1 MiB reads or hashlib.file_digest are free to adopt).
DEFAULT_CHUNK_SIZE = 2**12


def compute_files_hash(
    hash_generator: "hashlib._Hash", file_path: str, chunk_size: int = DEFAULT_CHUNK_SIZE
) -> str:
    """Return the hexadecimal digest of the file at ``file_path``.

    A path that is not a regular file (FIFO, socket, device...) is not read: the digest of
    the empty content is returned (defect A4 in PLAN.md).
    """
    if os.path.isfile(file_path):  # A4: non-regular files silently hash as empty.
        with open(file_path, "rb") as fd:
            data = fd.read(chunk_size)
            while len(data) > 0:
                hash_generator.update(data)
                data = fd.read(chunk_size)

    return hash_generator.hexdigest()


def md5sum(file_path: str, chunk_size: int = DEFAULT_CHUNK_SIZE) -> str:
    """Return the MD5 digest of the file at ``file_path``."""
    return compute_files_hash(hashlib.md5(), file_path, chunk_size)


def sha1sum(file_path: str, chunk_size: int = DEFAULT_CHUNK_SIZE) -> str:
    """Return the SHA-1 digest of the file at ``file_path``."""
    return compute_files_hash(hashlib.sha1(), file_path, chunk_size)


def sha256sum(file_path: str, chunk_size: int = DEFAULT_CHUNK_SIZE) -> str:
    """Return the SHA-256 digest of the file at ``file_path``."""
    return compute_files_hash(hashlib.sha256(), file_path, chunk_size)


def sha512sum(file_path: str, chunk_size: int = DEFAULT_CHUNK_SIZE) -> str:
    """Return the SHA-512 digest of the file at ``file_path``."""
    return compute_files_hash(hashlib.sha512(), file_path, chunk_size)
