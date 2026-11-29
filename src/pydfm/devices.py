# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""The storage under each file system, which decides how its files are read (PLAN.md 2.4.1).

A file system is traced from its mount (``/proc/self/mountinfo``: its device number, or the
block device it is mounted from) through ``/sys/dev/block`` and the ``slaves/`` of LVM,
dm-crypt and md devices to the physical disks: an NVMe disk, a solid-state disk
(``queue/rotational`` 0) or a hard disk (``queue/rotational`` 1). Overlayfs, network and
FUSE file systems give no answer (``unknown``); so may USB bridges, which often report SSDs as
rotational: :class:`ReadPolicy` lets the user say what the device is.

Each kind of device gets its number of concurrent readers and the size up to which a file
whose size is shared is read whole rather than first by its head and tail (a seek costs as
much as transferring about access time × bandwidth). File systems on the same physical
disks share their readers: two partitions of one hard disk are never read in parallel.
"""

__all__ = [
    "DEVICE_KINDS",
    "PROFILES",
    "Device",
    "Profile",
    "ReadPolicy",
    "device_of",
    "physical_disks",
]

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass

from pydfm.scan import Mount

DEVICE_KINDS = ("hdd", "ssd", "nvme", "unknown")


@dataclass(frozen=True)
class Profile:
    """What a kind of device gets."""

    readers: int
    """Files read at the same time."""
    whole_max: int
    """Files of a shared size up to this many bytes are read whole at once (and hashed in
    full); larger ones are first compared by their head and tail."""


PROFILES = {
    # One reader in physical order; a seek (8-13 ms) costs as much as reading about 2 MiB.
    "hdd": Profile(readers=1, whole_max=2 << 20),
    # AHCI, queue depth 32: about 4-8 readers saturate a SATA SSD.
    "ssd": Profile(readers=8, whole_max=256 << 10),
    # 16-32 readers for files of a few hundred KiB (measured, PLAN.md 2.9); the head and tail
    # pass was not faster than whole reads for 200 KiB files.
    "nvme": Profile(readers=16, whole_max=1 << 20),
    # Overlayfs, network, FUSE: as an SSD.
    "unknown": Profile(readers=8, whole_max=256 << 10),
}
"""What each kind of device gets (to be calibrated on real disks, PLAN.md 2.10 phase 3)."""


@dataclass(frozen=True)
class Device:
    """The storage of a file system."""

    kind: str
    """``hdd``, ``ssd``, ``nvme`` or ``unknown`` (:data:`DEVICE_KINDS`)."""
    disks: tuple[str, ...]
    """The physical disks (names in ``/sys/block``), empty when unknown."""
    removable: bool = False
    """Whether the kernel says that a disk is removable (``/sys/block/*/removable``)."""
    readers: int = PROFILES["unknown"].readers
    whole_max: int = PROFILES["unknown"].whole_max

    @property
    def pool(self) -> tuple[str, ...] | None:
        """What identifies the readers shared by every file system on the same disks (``None``
        when unknown: one pool per file system)."""
        return self.disks or None


@dataclass(frozen=True)
class ReadPolicy:
    """How the files are read: the user's overrides of what :func:`device_of` finds."""

    device_type: str | None = None
    """``hdd``, ``ssd`` or ``nvme``: the kind of every device read (e.g. behind a USB
    bridge)."""
    readers: int | None = None
    """Files read at the same time on each device."""

    def apply(self, device: Device) -> Device:
        """``device`` with the overrides of this policy."""
        kind = self.device_type or device.kind
        profile = PROFILES[kind]
        return Device(
            kind=kind,
            disks=device.disks,
            removable=device.removable,
            readers=max(1, self.readers or profile.readers),
            whole_max=profile.whole_max,
        )


DEFAULT_POLICY = ReadPolicy()


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="ascii") as file:
            return file.read().strip()
    except (OSError, ValueError):
        return None


def physical_disks(
    sys_path: str, listdir: Callable[[str], list[str]] = os.listdir
) -> list[str] | None:
    """The physical disks under the block device at ``sys_path`` (a directory of
    ``/sys/class/block``, e.g. ``/sys/dev/block/254:1``), following ``slaves/``."""
    real = os.path.realpath(sys_path)
    if not os.path.isdir(real):
        return None
    try:
        slaves = listdir(os.path.join(real, "slaves"))
    except FileNotFoundError:
        slaves = []
    except OSError:
        return None
    if slaves:
        disks: list[str] = []
        for slave in sorted(slaves):
            found = physical_disks(os.path.join(real, "slaves", slave), listdir)
            if found is None:
                return None
            disks.extend(disk for disk in found if disk not in disks)
        return disks
    if os.path.exists(os.path.join(real, "partition")):
        real = os.path.dirname(real)  # A partition: its disk is the parent directory.
    return [os.path.basename(real)]


def _block_device(mount: Mount) -> str | None:
    """``major:minor`` of the block device holding the file system of ``mount``."""
    major = mount.device.partition(":")[0]
    if major not in ("", "0"):
        return mount.device
    # btrfs and others give an anonymous device number: use the device mounted.
    if mount.source.startswith("/dev/"):
        try:
            st = os.stat(mount.source)
        except OSError:
            return None
        if stat.S_ISBLK(st.st_mode):
            return f"{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}"
    return None


def device_of(mount: Mount | None, sys_dir: str = "/sys") -> Device:
    """The storage of the file system mounted by ``mount``."""
    unknown = Device("unknown", ())
    block = None if mount is None else _block_device(mount)
    if block is None:
        return unknown
    disks = physical_disks(os.path.join(sys_dir, "dev", "block", block))
    if not disks:
        return unknown
    kinds = set()
    removable = False
    for disk in disks:
        base = os.path.join(sys_dir, "block", disk)
        rotational = _read(os.path.join(base, "queue", "rotational"))
        removable |= _read(os.path.join(base, "removable")) == "1"
        if rotational == "1":
            kinds.add("hdd")
        elif rotational == "0":
            kinds.add("nvme" if disk.startswith("nvme") else "ssd")
        else:
            kinds.add("unknown")
    # The slowest disk sets the pace (an LVM volume over an SSD and a hard disk).
    kind = next(kind for kind in ("hdd", "unknown", "ssd", "nvme") if kind in kinds)
    profile = PROFILES[kind]
    return Device(kind, tuple(disks), removable, profile.readers, profile.whole_max)
