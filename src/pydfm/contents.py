# SPDX-License-Identifier: MIT
# Copyright (c) 2010-2026 Jérémie Decock

"""Which files are read, and how: the I/O funnel and the readers (PLAN.md 2.3.2 and 2.4).

Usage::

    from pydfm.contents import read_contents
    from pydfm.scan import scan

    tree = scan(["/path/to/tree"])
    read_contents(tree)  # Sets tree.digest and tree.partial.

A file needs its content compared only with the files of the same size (PLAN.md 2.3.2):

1. a file whose size no other file has is unique without any read;
2. the files of a shared size are compared by a *partial digest* of their first and last
   :data:`~pydfm.scan.PARTIAL_BLOCK` bytes, unless they are small enough to be read whole at
   once (:attr:`~pydfm.devices.Device.whole_max`, which depends on the device): those are
   hashed in full right away;
3. the files whose size and partial digest match another one are hashed in full.

Steps 1 and 2 only *split* groups (other sizes or heads and tails imply other contents), only
step 3 can tell that two files are the same, so that a claim never rests on a partial digest.
The analysis (:mod:`pydfm.core`) applies the same rules: a file without a full digest is
unique when no other file shares its size, or its size and partial digest.

Three *modes* say how much is read, per root (decision 5):

- ``preview``: nothing; the files of a shared size are left *unverified*;
- ``analysis``: the funnel, among the files of the tree and the *externals* (the files of the
  other snapshots of a catalog, read too when their volume is mounted);
- ``inventory``: every file in full, so that a disk can be compared later, once unplugged.

Each physical device gets its own readers (:mod:`pydfm.devices`): reader *processes* (with
small files, the work per file under the GIL makes threads slower than a single one), at
most as many files of a device being read at a time as it has readers, by batches; the files
of a hard disk are read one at a time, in the order of their data on the disk. Few files are
read in the calling process. The results are handled in the calling process (which owns the
catalog); the hook :attr:`~pydfm.scan.Hooks.before_open` is called there before a file is
handed to a reader, and the time recorded for a read (the racy rule) is taken before.
"""

__all__ = ["MODES", "Externals", "physical_offset", "read_contents", "tree_devices"]

import fcntl
import multiprocessing
import os
import signal
import stat
import struct
from collections import defaultdict, deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from dataclasses import dataclass, field

from pydfm.devices import DEFAULT_POLICY, Device, ReadPolicy, device_of
from pydfm.scan import (
    NO_HOOKS,
    PARTIAL_BLOCK,
    ContentError,
    FileState,
    Hooks,
    Kind,
    Mount,
    Progress,
    ReadCancelled,
    Status,
    Stop,
    Tree,
    files_to_hash,
    mount_of,
    read_digests,
    read_mounts,
    read_partial,
)

MODES = ("preview", "analysis", "inventory")
"""From the least read to the most read."""

_PREVIEW, _ANALYSIS, _INVENTORY = range(3)

type OnResult = Callable[[int, bytes | None, bytes, int], None]
"""Called with a file (an entry of the tree, or ``-1 - j`` for the external ``j``), its digest
(``None`` when only its head and tail are known), its partial digest, and the time just
before it was opened (:attr:`~pydfm.scan.Hooks.clock`)."""


@dataclass
class Externals:
    """Files from elsewhere (the other snapshots of a catalog) that take part in the size
    groups of a scan, with what is known of their contents."""

    path: list[str | None] = field(default_factory=list)
    """Where the file is now, ``None`` when it cannot be read (volume not mounted, preview)."""
    facts: list[tuple[int, int, int, int]] = field(default_factory=list)
    """``(ino, size, mtime_ns, ctime_ns)`` as recorded: a file found otherwise is not read."""
    device: list[Device] = field(default_factory=list)
    digest: dict[int, bytes] = field(default_factory=dict)
    partial: dict[int, bytes] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.path)

    def add(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        path: str | None,
        facts: tuple[int, int, int, int],
        device: Device,
        digest: bytes | None,
        partial: bytes | None,
    ) -> int:
        """Add a file and return its number."""
        number = len(self.path)
        self.path.append(path)
        self.facts.append(facts)
        self.device.append(device)
        if digest is not None:
            self.digest[number] = digest
        if partial is not None:
            self.partial[number] = partial
        return number


NO_EXTERNALS = Externals()

FS_IOC_FIEMAP = 0xC020_660B
"""``_IOWR('f', 11, struct fiemap)``."""
_FIEMAP_HEADER = struct.Struct("=QQIIII")
_FIEMAP_EXTENT_SIZE = 56


def physical_offset(path: str) -> int | None:
    """Where the data of the file at ``path`` starts on its disk (``FS_IOC_FIEMAP``)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        request = _FIEMAP_HEADER.pack(0, (1 << 64) - 1, 0, 0, 1, 0) + bytes(_FIEMAP_EXTENT_SIZE)
        answer = fcntl.ioctl(fd, FS_IOC_FIEMAP, request)
    except OSError:
        return None
    finally:
        os.close(fd)
    if _FIEMAP_HEADER.unpack_from(answer)[3] == 0:  # fm_mapped_extents: no data (sparse).
        return None
    return int(struct.unpack_from("=Q", answer, _FIEMAP_HEADER.size + 8)[0])


PARALLEL_MIN_FILES = 2_000
PARALLEL_MIN_BYTES = 256 << 20
"""Fewer files and bytes to read are read in the calling process: starting reader processes
would cost more than it saves."""

BATCH_FILES = 64
BATCH_BYTES = 16 << 20
"""Files read by a reader process for one request (fewer when they are large)."""

MAX_PROCESSES = 32
"""Reader processes at most, whatever the number of devices."""


@dataclass(frozen=True)
class _Job:
    ref: int
    full: bool


type _Task = tuple[str, tuple[int, ...], bool, bool]
"""What a reader gets for a file: its path, what it must be (a state of the tree, or the
facts ``(ino, size, mtime_ns, ctime_ns)`` recorded of an external file, checked by
``lstat``), whether it is external, and whether to read it whole."""

type _Outcome = tuple[bytes | None, bytes] | tuple[int, str] | None
"""``(digest or None, partial digest)``, ``(status, detail)`` if it could not be read, or
``None`` for an external file that is not as recorded any more (it is left as it is)."""


def _read_task(task: _Task, block: int, stop: Stop | None) -> _Outcome:
    """Read the file of ``task`` (in a reader process, or in the calling one)."""
    path, known, external, full = task
    if external:
        try:
            st = os.lstat(path)
        except OSError:
            return None
        expected = FileState.of(st)
        if expected[1:] != known or not stat.S_ISREG(st.st_mode):
            return None
    else:
        expected = FileState(*known)
    try:
        if full:
            return read_digests(path, expected, stop, block)
        return None, read_partial(path, expected, block)
    except ContentError as error:
        return int(error.status), error.detail


_STOP: Stop | None = None
"""In a reader process: set when the scan stops."""


def _start_reader(stop: Stop) -> None:
    """Initialize a reader process."""
    global _STOP  # pylint: disable=global-statement
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C is for the scan, which stops us.
    _STOP = stop


def _read_batch(tasks: list[_Task], block: int) -> list[_Outcome]:
    """Read the files of ``tasks`` (in a reader process), until asked to stop."""
    outcomes = []
    for task in tasks:
        if _STOP is not None and _STOP.is_set():
            break
        try:
            outcomes.append(_read_task(task, block, _STOP))
        except ReadCancelled:
            break
    return outcomes


class _Reads:  # pylint: disable=too-many-instance-attributes
    """The state of one :func:`read_contents`."""

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        tree: Tree,
        externals: Externals,
        modes: bytearray,
        devices: Callable[[int], Device],
        hooks: Hooks,
        on_result: OnResult | None,
    ) -> None:
        self.tree = tree
        self.externals = externals
        self.modes = modes
        self.devices = devices
        self.hooks = hooks
        self.on_result = on_result
        self.failed: dict[int, ContentError] = {}

    # What is known of a file ---------------------------------------------------

    def size(self, ref: int) -> int:
        """The size of the file ``ref``."""
        return self.tree.size[ref] if ref >= 0 else self.externals.facts[-1 - ref][1]

    def digest(self, ref: int) -> bytes | None:
        """Its digest, if known."""
        return self.tree.digest.get(ref) if ref >= 0 else self.externals.digest.get(-1 - ref)

    def partial(self, ref: int) -> bytes | None:
        """Its partial digest, if known."""
        return self.tree.partial.get(ref) if ref >= 0 else self.externals.partial.get(-1 - ref)

    def readable(self, ref: int) -> bool:
        """Whether it may be read now."""
        if ref >= 0:
            return self.modes[ref] != _PREVIEW
        return self.externals.path[-1 - ref] is not None

    def device(self, ref: int) -> Device:
        """The device holding it."""
        return self.devices(ref) if ref >= 0 else self.externals.device[-1 - ref]

    # The funnel ----------------------------------------------------------------

    def first_step(self, ref: int, shared: bool) -> _Job | None:
        """What to read of ``ref`` first: whole (small files, inventory), or its head and tail
        (to be compared with the files of the same size)."""
        if not self.readable(ref):
            return None
        has_digest = self.digest(ref) is not None
        if ref >= 0 and self.modes[ref] == _INVENTORY and not has_digest:
            return _Job(ref, True)
        if not shared or self.partial(ref) is not None:
            return None
        if has_digest:  # From a catalog of version 1: its partial digest only.
            return _Job(ref, False)
        whole = self.size(ref) <= max(2 * PARTIAL_BLOCK, self.device(ref).whole_max)
        return _Job(ref, whole)

    def run(self, refs: list[int]) -> None:
        """Classify ``refs`` with as few reads as possible."""
        counts: dict[int, int] = defaultdict(int)
        for ref in refs:
            counts[self.size(ref)] += 1
        shared = [ref for ref in refs if counts[self.size(ref)] > 1]
        del counts
        jobs = []
        shared_set = set(shared)
        for ref in refs:
            if (job := self.first_step(ref, ref in shared_set)) is not None:
                jobs.append(job)
        del shared_set
        self.read(jobs, step=1)
        groups: dict[tuple[int, bytes], int] = defaultdict(int)
        # A digest without its partial digest (a catalog of version 1, a volume not mounted)
        # can only be compared with digests: the files of its size need theirs.
        compared_in_full = set()
        for ref in shared:
            if ref in self.failed:
                continue
            if (partial := self.partial(ref)) is not None:
                groups[(self.size(ref), partial)] += 1
            elif self.digest(ref) is not None:
                compared_in_full.add(self.size(ref))
        second = []
        for ref in shared:
            if ref in self.failed or self.digest(ref) is not None or not self.readable(ref):
                continue
            partial = self.partial(ref)
            if self.size(ref) in compared_in_full or (
                partial is not None and groups[(self.size(ref), partial)] > 1
            ):
                second.append(_Job(ref, True))
        self.read(second, step=2)

    # Reading -------------------------------------------------------------------

    def read(self, jobs: list[_Job], step: int) -> None:
        """Run ``jobs`` with the readers of each device, and handle their results here."""
        if not jobs:
            return
        pools: dict[object, tuple[Device, list[_Job]]] = {}
        for job in jobs:
            device = self.device(job.ref)
            key = device.pool or ("device", id(device))
            pools.setdefault(key, (device, []))[1].append(job)
        for device, pool_jobs in pools.values():
            if device.kind == "hdd":  # In the order of the data on the disk.
                pool_jobs.sort(key=self._disk_order)
        progress = _ProgressCounter(self, jobs, step)
        large = len(jobs) >= PARALLEL_MIN_FILES or progress.bytes_needed() >= PARALLEL_MIN_BYTES
        if large and any(device.readers > 1 for device, _ in pools.values()):
            self._read_in_processes(list(pools.values()), progress)
        else:
            for _, pool_jobs in pools.values():
                for job in pool_jobs:
                    started = self.hooks.clock()
                    task = self._task(job)
                    self.handle(job, _read_task(task, PARTIAL_BLOCK, None), started)
                    progress.done(job)
        progress.finish()

    def _disk_order(self, job: _Job) -> tuple[int, int]:
        offset = physical_offset(self._path(job.ref))
        if offset is None:  # Unmapped, or not supported: the inode number as a proxy.
            ino = self.tree.ino[job.ref] if job.ref >= 0 else self.externals.facts[-1 - job.ref][0]
            return 1, ino
        return 0, offset

    def _batches(self, jobs: list[_Job]) -> "deque[list[_Job]]":
        batches: deque[list[_Job]] = deque()
        batch: list[_Job] = []
        size = 0
        for job in jobs:
            batch.append(job)
            size += self.size(job.ref) if job.full else 2 * PARTIAL_BLOCK
            if len(batch) >= BATCH_FILES or size >= BATCH_BYTES:
                batches.append(batch)
                batch, size = [], 0
        if batch:
            batches.append(batch)
        return batches

    def _read_in_processes(  # pylint: disable=too-many-locals
        self, pools: list[tuple[Device, list[_Job]]], progress: "_ProgressCounter"
    ) -> None:
        """Read in reader processes (threads would not do: the work per file under the GIL
        makes them slower than one thread with small files, PLAN.md 2.4.2), each device with
        at most its number of readers at a time, in the order of the jobs."""
        context = multiprocessing.get_context("forkserver")
        context.set_forkserver_preload([__name__])
        stop = context.Event()
        pending = [(device, self._batches(pool_jobs)) for device, pool_jobs in pools]
        workers = min(sum(min(device.readers, len(b)) for device, b in pending), MAX_PROCESSES)
        running: dict[Future[list[_Outcome]], tuple[int, list[_Job], int]] = {}
        in_flight = [0] * len(pending)
        executor = ProcessPoolExecutor(
            workers, mp_context=context, initializer=_start_reader, initargs=(stop,)
        )
        try:
            while True:
                for position, (device, batches) in enumerate(pending):
                    while batches and in_flight[position] < device.readers:
                        batch = batches.popleft()
                        started = self.hooks.clock()  # Before the files are opened.
                        tasks = [self._task(job) for job in batch]
                        future = executor.submit(_read_batch, tasks, PARTIAL_BLOCK)
                        running[future] = (position, batch, started)
                        in_flight[position] += 1
                if not running:
                    break
                done, _ = wait(running, timeout=0.25, return_when=FIRST_COMPLETED)
                for future in done:
                    position, batch, started = running.pop(future)
                    in_flight[position] -= 1
                    for job, outcome in zip(batch, future.result(), strict=True):
                        self.handle(job, outcome, started)
                        progress.done(job)
        finally:
            stop.set()
            executor.shutdown(wait=True, cancel_futures=True)

    def _path(self, ref: int) -> str:
        if ref >= 0:
            return self.tree.path(ref)
        return self.externals.path[-1 - ref] or ""  # Never read when unknown (readable()).

    def _task(self, job: _Job) -> _Task:
        """What a reader needs to read the file of ``job`` (it is opened next: the hook is
        called)."""
        tree, ref = self.tree, job.ref
        path = self._path(ref)
        if self.hooks.before_open is not None:
            self.hooks.before_open(path)
        if ref < 0:
            return path, self.externals.facts[-1 - ref], True, job.full
        facts = (tree.dev[ref], tree.ino[ref], tree.size[ref], tree.mtime_ns[ref])
        return path, (*facts, tree.ctime_ns[ref]), False, job.full

    def handle(self, job: _Job, outcome: _Outcome, started: int) -> None:
        """Record the outcome of ``job``, read from ``started`` on (in the calling process)."""
        ref, tree = job.ref, self.tree
        if outcome is None:
            return
        first, second = outcome
        if isinstance(first, int):
            if ref >= 0 and isinstance(second, str):
                self.failed[ref] = ContentError(Status(first), second)
            return
        digest, partial = first, second
        if not isinstance(partial, bytes):
            return
        if ref >= 0:
            tree.partial[ref] = partial
            if digest is not None:
                tree.digest[ref] = digest
        else:
            self.externals.partial[-1 - ref] = partial
            if digest is not None:
                self.externals.digest[-1 - ref] = digest
        size = self.size(ref)
        if job.full:
            tree.read_files += 1
            tree.read_bytes += size
        else:
            tree.partial_files += 1
            tree.partial_bytes += min(size, 2 * PARTIAL_BLOCK)
        if self.on_result is not None:
            self.on_result(ref, self.digest(ref), partial, started)

    def record_failures(self) -> None:
        """Set the status of the files that could not be read (hard links share it)."""
        if not self.failed:
            return
        tree = self.tree
        for index in range(len(tree)):
            if tree.kind[index] == Kind.FILE:
                failure = self.failed.get(tree.first_link[index])
                if failure is not None:
                    tree.set_status(index, failure.status, failure.detail)


class _ProgressCounter:  # pylint: disable=too-many-instance-attributes
    """The progress of a step of the reads."""

    def __init__(self, reads: _Reads, jobs: list[_Job], step: int) -> None:
        self.reads, self.hooks, self.step, self.jobs = reads, reads.hooks, step, jobs
        self.files_total = len(jobs)
        self.bytes_total = 0
        self.files_done = self.bytes_done = 0
        if self.hooks.progress is not None:
            self.bytes_total = sum(self._bytes(job) for job in jobs)
            self._report()

    def _bytes(self, job: _Job) -> int:
        size = self.reads.size(job.ref)
        return size if job.full else min(size, 2 * PARTIAL_BLOCK)

    def bytes_needed(self) -> int:
        """The bytes to read (computed if not yet)."""
        if self.hooks.progress is None:
            self.bytes_total = sum(self._bytes(job) for job in self.jobs)
        return self.bytes_total

    def done(self, job: _Job) -> None:
        """Count the file of ``job``."""
        if self.hooks.progress is not None:
            self.files_done += 1
            self.bytes_done += self._bytes(job)
            self._report()

    def finish(self) -> None:
        """Report the end of the step."""
        if self.hooks.progress is not None:
            self.files_done, self.bytes_done = self.files_total, self.bytes_total
            self._report()

    def _report(self) -> None:
        if self.hooks.progress is None:
            return
        self.hooks.progress(
            Progress(
                "read",
                len(self.reads.tree),
                self.files_done,
                self.files_total,
                self.bytes_done,
                self.bytes_total,
                self.step,
            )
        )


def _modes(tree: Tree, mode: str | Mapping[int, str]) -> bytearray:
    """The mode of every entry: that of its root."""
    if isinstance(mode, str):
        return bytearray([MODES.index(mode)]) * len(tree)
    modes = bytearray([_ANALYSIS]) * len(tree)
    for root in tree.roots:
        if root.node is not None:
            code = MODES.index(mode.get(root.node, "analysis"))
            modes[root.node : tree.end[root.node]] = bytes([code]) * (
                tree.end[root.node] - root.node
            )
    return modes


def tree_devices(
    tree: Tree, mounts: Sequence[Mount] | None, policy: ReadPolicy = DEFAULT_POLICY
) -> Callable[[int], Device]:
    """The device of every entry of ``tree`` (by the mount of the first directory entered on
    its ``st_dev``, or else of its parent), with the overrides of ``policy``."""
    by_dev = {
        dev: policy.apply(device_of(None if mounts is None else mount_of(mounts, tree.path(index))))
        for dev, index in tree.devices.items()
    }
    unknown = policy.apply(device_of(None))

    def device(index: int) -> Device:
        found = by_dev.get(tree.dev[index])
        if found is None and (parent := tree.parent[index]) >= 0:
            found = by_dev.get(tree.dev[parent])
        return found or unknown

    return device


def read_contents(  # pylint: disable=too-many-arguments
    tree: Tree,
    *,
    mode: str | Mapping[int, str] = "analysis",
    externals: Externals = NO_EXTERNALS,
    policy: ReadPolicy = DEFAULT_POLICY,
    hooks: Hooks = NO_HOOKS,
    on_result: OnResult | None = None,
    mounts: list[Mount] | None = None,
    files: Sequence[int] | None = None,
) -> None:
    """Read what the classes of the files of ``tree`` need (sets ``tree.digest`` and
    ``tree.partial``), comparing them with ``externals`` too.

    ``mode`` is that of every root, or a mode by root (its entry; ``analysis`` by default).
    ``files`` are the files to classify (first links, in preorder), by default every one
    (:func:`~pydfm.scan.files_to_hash`): the others are neither read nor compared (the files
    that the rules ignore, :func:`pydfm.core.files_to_read`). The digests already in ``tree``
    are not computed again. ``on_result`` is called after each successful read
    (:data:`OnResult`). A file that cannot be read gets its status (all its hard links), never
    fatal; an interruption stops the readers and is raised again. ``mounts`` (by default
    :func:`~pydfm.scan.read_mounts`) gives the devices.
    """
    if mounts is None:
        mounts = read_mounts()
    reads = _Reads(
        tree, externals, _modes(tree, mode), tree_devices(tree, mounts, policy), hooks, on_result
    )
    refs = files_to_hash(tree) if files is None else list(files)
    refs += [-1 - number for number in range(len(externals))]
    try:
        reads.run(refs)
    finally:
        reads.record_failures()
