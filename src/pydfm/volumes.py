# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""Identify the file systems (volumes), so that a disk mounted elsewhere is still recognized.

A volume is identified by its file-system UUID, asked to the kernel (``FS_IOC_GETFSUUID``,
Linux 6.5, unprivileged) or found in ``/dev/disk/by-uuid`` (udev), and paths are given
relative to the file system (:meth:`VolumeInfo.fs_path`), not to a mount point.
"""

__all__ = ["STABLE_INODES", "VolumeInfo", "anonymous_volume", "identify_volume"]

import fcntl
import os
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from pydfm.scan import Mount, mount_of

STABLE_INODES = frozenset({"ext2", "ext3", "ext4", "xfs", "f2fs"})
"""File systems whose inode numbers identify a file for its whole life (not reassigned at
mount time). Elsewhere (btrfs, whose subvolumes reuse inode numbers, FAT, FUSE, network file
systems...) the digests of a catalog are keyed by path."""

FS_IOC_GETFSUUID = 0x8011_1500
"""``_IOR(0x15, 0, struct fsuuid2)``: the UUID of a file system."""


@dataclass(frozen=True)
class VolumeInfo:  # pylint: disable=too-many-instance-attributes
    """A file system as seen through one of its mounts."""

    key: str
    """What identifies it in a catalog: ``uuid:UUID`` (``uuid:UUID/FSID`` for a btrfs
    subvolume), or ``mount:TYPE:SOURCE:ROOT:POINT`` when it has no UUID."""
    uuid: str | None
    fstype: str
    source: str
    mount_point: str
    mount_root: str
    """The directory of the file system mounted at ``mount_point``."""
    stable_inodes: bool
    """Whether inode numbers identify the files (:data:`STABLE_INODES`)."""

    def fs_path(self, path: str) -> str:
        """The path inside the file system of ``path`` (absolute, real, on this volume)."""
        relative = os.path.relpath(path, self.mount_point)
        return os.path.normpath(os.path.join(self.mount_root, relative))


def _open_directory(path: str) -> int | None:
    """A descriptor of the directory ``path``, or of its closest parent on the same device
    that can be opened (``path`` may be unreadable)."""
    try:
        device = os.stat(path).st_dev
    except OSError:
        return None
    while True:
        try:
            return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            parent = os.path.dirname(path)
            try:
                if parent == path or os.stat(parent).st_dev != device:
                    return None
            except OSError:
                return None
            path = parent


def fs_uuid(path: str) -> str | None:
    """The UUID of the file system holding the directory ``path`` (``FS_IOC_GETFSUUID``)."""
    fd = _open_directory(path)
    if fd is None:
        return None
    try:
        answer = fcntl.ioctl(fd, FS_IOC_GETFSUUID, bytes(17))
    except OSError:
        return None
    finally:
        os.close(fd)
    length = answer[0]
    raw = answer[1 : 1 + length]
    if not raw.strip(b"\0"):
        return None
    return str(uuid.UUID(bytes=raw)) if length == 16 else raw.hex()


def udev_uuid(source: str, by_uuid: str = "/dev/disk/by-uuid") -> str | None:
    """The UUID that udev gives to the block device ``source``."""
    if not source.startswith("/dev/"):
        return None
    try:
        device = os.path.realpath(source)
        names = os.listdir(by_uuid)
    except OSError:
        return None
    for name in sorted(names):
        if os.path.realpath(os.path.join(by_uuid, name)) == device:
            return name.lower()
    return None


def identify_volume(path: str, mounts: Sequence[Mount] | None) -> VolumeInfo:
    """Identify the file system of the directory ``path`` (absolute, real)."""
    mount = None if mounts is None else mount_of(mounts, path)
    if mount is None:
        mount = Mount(device="", root="/", point="/", fstype="unknown", source="")
    found = fs_uuid(path) or udev_uuid(mount.source)
    if found is not None:
        key = f"uuid:{found}"
        if mount.fstype == "btrfs":  # Subvolumes share the UUID, not their inode numbers.
            key += f"/{os.statvfs(path).f_fsid:x}"
    elif mounts is None:
        key = f"dev:{os.stat(path).st_dev}"
    else:
        key = f"mount:{mount.fstype}:{mount.source}:{mount.root}:{mount.point}"
    return VolumeInfo(
        key=key,
        uuid=found,
        fstype=mount.fstype,
        source=mount.source,
        mount_point=mount.point,
        mount_root=mount.root,
        stable_inodes=found is not None and mount.fstype in STABLE_INODES,
    )


def anonymous_volume(info: VolumeInfo, device: int) -> VolumeInfo:
    """A volume of its own for ``device``, seen through the mount of ``info``: keyed by path,
    never merged with another (a second file system with the same UUID, a file on a device
    of its own)."""
    return VolumeInfo(
        key=f"dev:{device}@{info.key}",
        uuid=None,
        fstype=info.fstype,
        source=info.source,
        mount_point=info.mount_point,
        mount_root=info.mount_root,
        stable_inodes=False,
    )
