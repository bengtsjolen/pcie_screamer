"""Synthesize a read-only ext4 volume from a list of source files.

This module builds only the filesystem *metadata* in memory; the file bytes
stay in their source files on disk and are read on demand (by later tasks).
Construction therefore only ``stat``\ s the sources and never reads their
contents, and the memory it uses is proportional to the metadata, not the
data.

The volume is deterministic for a given file list: the UUID is derived from
the (name, size, order) of the sources, inode timestamps come from the source
mtime, and the superblock time fields use the maximum source mtime. Two
builds of the same unchanged list are byte-identical.
"""

import hashlib
import os
import re
import stat
import struct

BLOCK_SIZE = 4096
BLOCKS_PER_GROUP = 32768
FREE_SLACK = 1 << 20

# A group 0 inode table holds inodes 1..ipg; inodes 1..10 are reserved and the
# root directory is inode 2, so group 0 contributes ipg - 10 usable inodes and
# every other group contributes ipg.
_RESERVED_INODES = 10
# Inodes are 256 bytes and blocks are 4096 bytes, so 16 inodes per block.
_INODES_PER_BLOCK = BLOCK_SIZE // 256
# Each 32-byte group descriptor; a 4 KiB GDT block holds 128 of them.
_DESC_SIZE = 32
# Extent leaf blocks hold a 12-byte header and then 12-byte extents, so 340
# extents fit in a 4 KiB block. An index node holds 340 such pointers.
_EXTENTS_PER_BLOCK = 340


def parse_size(text):
    """Parse a byte count with an optional binary suffix (K/M/G/T)."""
    if not isinstance(text, str):
        raise ValueError("size must be a string")
    match = re.fullmatch(r"\s*(\d+)\s*([KkMmGgTt]?)\s*", text)
    if match is None:
        raise ValueError(f"invalid size {text!r}")
    value = int(match.group(1))
    if value <= 0:
        raise ValueError(f"invalid size {text!r}")
    multiplier = {
        "K": 1 << 10,
        "M": 1 << 20,
        "G": 1 << 30,
        "T": 1 << 40,
    }.get(match.group(2).upper(), 1)
    return value * multiplier


def _ceil_div(a, b):
    return -(-a // b)


def _is_power_of(n, base):
    if n < base:
        return False
    while n % base == 0:
        n //= base
    return n == 1


def _sparse_super_count(groups):
    """Number of groups that carry a backup superblock (0, 1, powers of 3/5/7)."""
    count = 0
    for g in range(groups):
        if g in (0, 1):
            count += 1
        elif _is_power_of(g, 3) or _is_power_of(g, 5) or _is_power_of(g, 7):
            count += 1
    return count


def _groups_for(blocks):
    return _ceil_div(blocks, BLOCKS_PER_GROUP)


def _choose_ipg(groups, file_count):
    """Choose inodes-per-group so the volume can hold ``file_count`` files.

    Group 0 holds ``ipg - 10`` files (inodes 1..10 are reserved, root is 2)
    and every other group holds ``ipg``, so the capacity is
    ``(ipg - 10) + (groups - 1) * ipg``. Start at 16 inodes and double until
    the files fit; beyond 32768 the volume cannot hold them.
    """
    ipg = 16
    while True:
        capacity = (ipg - _RESERVED_INODES) + (groups - 1) * ipg
        if capacity >= file_count:
            return ipg
        if ipg >= BLOCKS_PER_GROUP:
            raise ValueError("too many files for the volume")
        ipg *= 2


def _metadata_blocks(blocks, file_sizes):
    """Count the metadata blocks a volume of ``blocks`` blocks needs."""
    groups = _groups_for(blocks)
    file_count = len(file_sizes)
    ipg = _choose_ipg(groups, file_count)
    itable_blocks = ipg // _INODES_PER_BLOCK
    gdt_blocks = _ceil_div(groups * _DESC_SIZE, BLOCK_SIZE)

    total = 1 + gdt_blocks + 2 + itable_blocks          # group 0
    total += (groups - 1) * (2 + itable_blocks)         # other groups
    total += (_sparse_super_count(groups) - 1) * (1 + gdt_blocks)  # backups
    total += 1                                          # root directory

    for size in file_sizes:
        file_blocks = _ceil_div(size, BLOCK_SIZE)
        if file_blocks == 0:
            extents = 0
        else:
            extents = _ceil_div(file_blocks, BLOCKS_PER_GROUP) + groups
        leaves = _ceil_div(extents, _EXTENTS_PER_BLOCK)
        index_blocks = _ceil_div(leaves, _EXTENTS_PER_BLOCK)
        total += leaves + index_blocks
    return total


def _estimate_blocks(data_blocks, file_sizes):
    """Iterate to a stable volume size in blocks, taking the max if it bounces."""
    blocks = data_blocks + FREE_SLACK // BLOCK_SIZE
    best = blocks
    for _ in range(16):
        metadata = _metadata_blocks(blocks, file_sizes)
        needed = data_blocks + metadata + FREE_SLACK // BLOCK_SIZE
        if needed > best:
            best = needed
        if needed == blocks:
            break
        blocks = needed
    return best


class _Source:
    """One collected source file: its path, name, and stat metadata."""

    __slots__ = ("path", "name", "size", "mode", "mtime", "fd")

    def __init__(self, path, name, size, mode, mtime, fd):
        self.path = path
        self.name = name
        self.size = size
        self.mode = mode
        self.mtime = mtime
        self.fd = fd


def _validate_name(name):
    if name in ("", ".", ".."):
        raise ValueError("empty file name")
    if name == "lost+found":
        raise ValueError("refusing reserved name lost+found")
    raw = name.encode("utf-8")
    if len(raw) > 255:
        raise ValueError(f"file name longer than 255 bytes: {name!r}")
    if b"/" in raw or b"\x00" in raw:
        raise ValueError(f"invalid character in file name {name!r}")
    return raw


def _validate_label(label):
    if not isinstance(label, str):
        raise ValueError("label must be a string")
    if len(label.encode("utf-8")) > 16:
        raise ValueError("label longer than 16 bytes")
    return label


def _close_all(sources):
    for source in sources:
        if source.fd is not None:
            try:
                os.close(source.fd)
            except OSError:
                pass
            source.fd = None


def _collect(files):
    """Open and validate every source file, returning a list of ``_Source``.

    Any descriptor opened before a failure is closed before the error is
    re-raised.
    """
    sources = []
    seen = {}
    try:
        for path in files:
            fspath = os.fspath(path)
            name = os.path.basename(fspath)
            _validate_name(name)
            if name in seen:
                raise ValueError(
                    f"duplicate basename {name!r} from {seen[name]!r} and {fspath!r}")
            seen[name] = fspath

            fd = os.open(fspath, os.O_RDONLY)
            try:
                st = os.fstat(fd)
            except BaseException:
                os.close(fd)
                raise
            if not stat.S_ISREG(st.st_mode):
                os.close(fd)
                raise ValueError(f"not a regular file: {fspath}")
            sources.append(_Source(
                fspath, name, st.st_size, stat.S_IMODE(st.st_mode),
                int(st.st_mtime), fd))
    except BaseException:
        _close_all(sources)
        raise
    return sources


def _root_dir_entries(files):
    """Total root directory bytes, or raises if it overflows one block."""
    total = 12 + 12  # "." and ".." entries
    for name in files:
        total += (8 + len(name.encode("utf-8")) + 3) & ~3
    if total > BLOCK_SIZE:
        raise ValueError("root directory does not fit one block")
    return total


class SyntheticExt4:
    """A synthetic, read-only ext4 volume over a list of source files."""

    kind = "synthetic"

    def __init__(self, files, size=None, label=""):
        self.file_count = 0
        self.data_bytes = 0
        self._blocks = 0
        self._groups = 1
        self._ipg = 16
        self._gdt_blocks = 1
        self._sources = []
        self._label = ""
        self._uuid = b""
        self._max_mtime = 0
        self._meta = {}
        self._runs = []

        _validate_label(label)
        self._label = label

        sources = _collect(files)
        try:
            _root_dir_entries([s.name for s in sources])
            file_sizes = [s.size for s in sources]
            data_blocks = sum(_ceil_div(sz, BLOCK_SIZE) for sz in file_sizes)

            if size is None:
                blocks = _estimate_blocks(data_blocks, file_sizes)
            else:
                blocks = size // BLOCK_SIZE
                if blocks * BLOCK_SIZE != size:
                    raise ValueError("size must be a multiple of 4096")
                if blocks > 0xFFFFFFFF:
                    raise ValueError("volume exceeds 2^32 blocks")
                metadata = _metadata_blocks(blocks, file_sizes)
                if blocks < data_blocks + metadata:
                    raise ValueError("size is too small for these files")

            groups = _groups_for(blocks)
            ipg = _choose_ipg(groups, len(file_sizes))
            gdt_blocks = _ceil_div(groups * _DESC_SIZE, BLOCK_SIZE)

            uuid = hashlib.md5(
                b"".join(
                    s.name.encode("utf-8") + b"\0" + struct.pack("<Q", s.size) + b"\0"
                    for s in sources
                )
            ).digest()

            self.file_count = len(sources)
            self.data_bytes = sum(file_sizes)
            self._blocks = blocks
            self._groups = groups
            self._ipg = ipg
            self._gdt_blocks = gdt_blocks
            self._sources = sources
            self._uuid = uuid
            self._max_mtime = max((s.mtime for s in sources), default=0)
        except BaseException:
            _close_all(sources)
            raise

    def __len__(self):
        return self._blocks * BLOCK_SIZE

    def close(self):
        """Close every source descriptor; safe to call more than once."""
        _close_all(self._sources)
