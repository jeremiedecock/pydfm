#!/usr/bin/python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""Measure how pydfm reads a real disk, to calibrate pydfm.devices.PROFILES (PLAN.md 2.4).

Run it on the host, on a directory of each disk (it only reads; the pages of the files read
are dropped from the page cache, so that each measurement is cold for the file contents)::

    PYTHONPATH=src python3 benchmarks/calibrate.py /media/disk/photos
    PYTHONPATH=src python3 benchmarks/calibrate.py --scan /media/disk/photos

1. A sample of the files of the directory, by size class, is read whole and by its head and
   tail with 1, 2, 4... reader processes: files per second and MB/s, cold.
2. With ``--scan``, ``pydfm scan`` of the directory in analysis and in inventory mode, into a
   catalog in a temporary directory (deleted afterwards), and an unchanged rescan. The
   metadata cache cannot be dropped without root: run ``sync; echo 3 | sudo tee
   /proc/sys/vm/drop_caches`` before, for a cold walk (``--drop-caches`` does it with sudo).

The output is meant to be pasted into PLAN.md (status of phase 3).
"""

import argparse
import os
import random
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor

from pydfm.devices import device_of
from pydfm.scan import (
    PARTIAL_BLOCK,
    FileState,
    files_to_hash,
    mount_of,
    read_digests,
    read_mounts,
    read_partial,
    scan,
)

SIZE_CLASSES = [
    ("< 64 KiB", 0, 64 << 10),
    ("64 KiB - 1 MiB", 64 << 10, 1 << 20),
    ("1 - 16 MiB", 1 << 20, 16 << 20),
    (">= 16 MiB", 16 << 20, 1 << 62),
]

type Sample = list[tuple[str, tuple[int, int, int, int, int]]]


def _evict(sample: Sample) -> None:
    for path, _ in sample:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        except OSError:
            continue
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)


def _read_all(batch: Sample, whole: bool) -> int:
    done = 0
    for path, state in batch:
        try:
            if whole:
                read_digests(path, FileState(*state))
            else:
                read_partial(path, FileState(*state))
        except Exception:  # pylint: disable=broad-exception-caught
            continue
        done += 1
    return done


def _measure(sample: Sample, readers: int, whole: bool) -> tuple[float, float]:
    """Files per second and MB per second, cold."""
    _evict(sample)
    size = sum(state[2] if whole else min(state[2], 2 * PARTIAL_BLOCK) for _, state in sample)
    batches = [sample[i : i + 16] for i in range(0, len(sample), 16)]
    start = time.perf_counter()
    if readers == 1:
        done = _read_all(sample, whole)
    else:
        with ProcessPoolExecutor(readers) as pool:
            done = sum(pool.map(_read_all, batches, [whole] * len(batches)))
    elapsed = time.perf_counter() - start
    return done / elapsed, size / elapsed / 1e6


def calibrate(directory: str, files: int, readers: list[int]) -> None:
    """Part 1: reads of a sample of the files of ``directory``."""
    mounts = read_mounts()
    device = device_of(None if mounts is None else mount_of(mounts, os.path.realpath(directory)))
    print(f"Device: {device.kind}, disks {', '.join(device.disks) or '?'}", end="")
    print(f", removable: {device.removable} (pydfm uses {device.readers} readers,", end="")
    print(f" whole reads up to {device.whole_max >> 10} KiB)")
    start = time.perf_counter()
    tree = scan([directory])
    print(f"Walk: {len(tree):,} entries in {time.perf_counter() - start:.1f} s")
    candidates = files_to_hash(tree)
    rnd = random.Random(0)
    for label, low, high in SIZE_CLASSES:
        found = [index for index in candidates if low <= tree.size[index] < high]
        chosen = rnd.sample(found, min(files, len(found)))
        if len(chosen) < 20:
            continue
        sample: Sample = [
            (
                tree.path(i),
                (tree.dev[i], tree.ino[i], tree.size[i], tree.mtime_ns[i], tree.ctime_ns[i]),
            )
            for i in chosen
        ]
        mean = sum(state[2] for _, state in sample) / len(sample)
        print(f"\nFiles {label}: {len(sample)} of {len(found):,}, mean {mean / 1e6:.2f} MB")
        print("| readers | whole: files/s | whole: MB/s | head + tail: files/s |")
        print("|---|---|---|---|")
        for count in readers:
            whole = _measure(sample, count, True)
            partial = _measure(sample, count, False) if label != "< 64 KiB" else (0.0, 0.0)
            text = f"{partial[0]:,.0f}" if partial[0] else "-"
            print(f"| {count} | {whole[0]:,.0f} | {whole[1]:,.0f} | {text} |")


def _pydfm(*args: str) -> tuple[float, str]:
    start = time.perf_counter()
    command = [sys.executable, "-m", "pydfm", *args]
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    lines = [line for line in done.stdout.splitlines() if line.startswith(("Read", "Not", "Heads"))]
    return time.perf_counter() - start, "\n    ".join(lines)


def scans(directory: str, drop_caches: bool) -> None:
    """Part 2: pydfm scans of ``directory`` into a temporary catalog."""
    with tempfile.TemporaryDirectory(prefix="pydfm-calibrate-") as tmp:
        for mode in ("analysis", "inventory"):
            catalog = os.path.join(tmp, f"{mode}.sqlite")
            if drop_caches:
                subprocess.run(
                    ["sudo", "sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"], check=True
                )
            elapsed, summary = _pydfm("scan", "--mode", mode, "--catalog", catalog, directory)
            print(f"\npydfm scan --mode {mode}: {elapsed:.1f} s\n    {summary}")
            elapsed, _ = _pydfm("scan", "--mode", mode, "--catalog", catalog, directory)
            print(f"  unchanged rescan: {elapsed:.1f} s")
            elapsed, _ = _pydfm("report", "--catalog", catalog, directory)
            size = os.path.getsize(catalog)
            print(f"  report: {elapsed:.1f} s; catalog {size / 1e6:.1f} MB")


def main() -> None:
    """Parse the command line and measure."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", maxsplit=1)[0])
    parser.add_argument("directory")
    parser.add_argument("--files", type=int, default=500, help="files per size class")
    parser.add_argument("--readers", default="1,2,4,8,16,32", help="reader counts to measure")
    parser.add_argument("--scan", action="store_true", help="also time pydfm scan and report")
    parser.add_argument("--drop-caches", action="store_true", help="drop all caches (sudo)")
    args = parser.parse_args()
    calibrate(args.directory, args.files, [int(count) for count in args.readers.split(",")])
    if args.scan:
        scans(args.directory, args.drop_caches)


if __name__ == "__main__":
    main()
