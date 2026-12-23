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
import mmap
import os
import re
import stat
import struct
import time
from bisect import bisect_right

BLOCK_SIZE = 4096
BLOCKS_PER_GROUP = 32768
FREE_SLACK = 1 << 20
# Small files stay on pread so a source truncated after construction still
# reads as zeros; large source files are mapped lazily and read with a copy.
MMAP_MIN_SIZE = 1 << 20
# Prefetch mapped source files in large, sparse windows so page faults happen
# during target idle time instead of on the critical read path.
PREFETCH_CHUNK = 8 << 20
PREFETCH_MARGIN = 2 << 20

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

# A zeroed 4 KiB block serves every free (unallocated) block of the volume.
_ZERO_BLOCK = bytes(BLOCK_SIZE)

# Extent tree magic, and the ext4 feature bit values this builder emits.
_EXT_MAGIC = 0xF30A
_EXTENTS_FL = 0x80000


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


def _extent_reserve_blocks(groups, file_sizes):
    """Upper bound on the leaf/index blocks every file's extent tree needs.

    File data is placed contiguously across group free ranges, one run per
    group, and a file touches at most ``groups`` runs regardless of its size;
    the ``+ groups`` term is that safe per-group run bound (a single run can
    start at the last block of one free range and span into the next, so
    ``ceil(file_blocks / BLOCKS_PER_GROUP) + 1`` would undercount). Each
    extent covers at most one run; leaves hold ``_EXTENTS_PER_BLOCK`` extents
    each and index nodes hold ``_EXTENTS_PER_BLOCK`` pointers each. The caller
    rejects a reserve that cannot fit group 0.
    """
    reserve = 0
    for size in file_sizes:
        file_blocks = _ceil_div(size, BLOCK_SIZE)
        if file_blocks == 0:
            continue
        extents = _ceil_div(file_blocks, BLOCKS_PER_GROUP) + groups
        leaves = _ceil_div(extents, _EXTENTS_PER_BLOCK)
        index_blocks = _ceil_div(leaves, _EXTENTS_PER_BLOCK)
        reserve += leaves + index_blocks
    return reserve


def _metadata_blocks(blocks, file_sizes):
    """Count the metadata blocks a volume of ``blocks`` blocks needs.

    Includes the extent-tree leaf/index reserve so the size estimate leaves
    room for every file's depth-1/2 tree blocks alongside its data.
    """
    groups = _groups_for(blocks)
    file_count = len(file_sizes)
    ipg = _choose_ipg(groups, file_count)
    itable_blocks = ipg // _INODES_PER_BLOCK
    gdt_blocks = _ceil_div(groups * _DESC_SIZE, BLOCK_SIZE)

    total = 1 + gdt_blocks + 2 + itable_blocks          # group 0
    total += (groups - 1) * (2 + itable_blocks)         # other groups
    total += (_sparse_super_count(groups) - 1) * (1 + gdt_blocks)  # backups
    total += 1                                          # root directory
    total += _extent_reserve_blocks(groups, file_sizes)  # extent trees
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

    __slots__ = (
        "path", "name", "size", "mode", "mtime", "fd", "mm", "mm_len", "mv",
        "prefetch_end", "prefetch_start", "prefetch_at", "prefetch_failed",
    )

    def __init__(self, path, name, size, mode, mtime, fd):
        self.path = path
        self.name = name
        self.size = size
        self.mode = mode
        self.mtime = mtime
        self.fd = fd
        self.mm = None
        self.mm_len = 0
        self.mv = None
        self.prefetch_end = 0
        self.prefetch_start = 0
        self.prefetch_at = 0
        self.prefetch_failed = False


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
        if source.mv is not None:
            try:
                source.mv.release()
            except Exception:
                pass
            source.mv = None
        if source.mm is not None:
            try:
                source.mm.close()
            except Exception:
                pass
            source.mm = None
            source.mm_len = 0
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


def _is_sparse_super_group(group):
    """Groups that carry a backup superblock: 0, 1, powers of 3, 5, or 7."""
    return group in (0, 1) or _is_power_of(group, 3) or _is_power_of(group, 5) \
        or _is_power_of(group, 7)


def _pack_extent_header(entries, max_entries, depth):
    """The 12-byte extent header stored in ``i_block`` or a leaf/index block."""
    return struct.pack("<HHHHI", _EXT_MAGIC, entries, max_entries, depth, 0)


def _pack_extent(logical, length, start_hi, start_lo):
    """One 12-byte depth-0 extent record."""
    return struct.pack("<IHHI", logical, length, start_hi, start_lo)


def _pack_index(logical, block_lo, block_hi=0):
    """One 12-byte extent index record (points at a leaf or index block)."""
    return struct.pack("<IIHH", logical, block_lo, block_hi, 0)


def _pack_desc(bb, ib, itable, free_blocks, free_inodes, used_dirs):
    """One 32-byte group descriptor (no 64-bit feature, so no hi fields)."""
    return struct.pack(
        "<IIIHHHHIHHHH",
        bb, ib, itable,               # bitmap/table block pointers
        free_blocks, free_inodes, used_dirs,
        0,                            # bg_flags
        0,                            # bg_exclude_bitmap_lo
        0,                            # bg_block_bitmap_csum_lo
        0,                            # bg_inode_bitmap_csum_lo
        0,                            # bg_itable_unused_lo
        0,                            # bg_checksum
    )


def _pack_inode(mode, size, links, blocks, times, extents):
    """One 256-byte inode; ``extents`` fills the leading bytes of ``i_block``."""
    raw = bytearray(256)
    struct.pack_into("<H", raw, 0x00, mode)              # i_mode
    # i_uid (0x02) and i_gid (0x18) stay 0.
    struct.pack_into("<I", raw, 0x04, size & 0xFFFFFFFF)  # i_size_lo
    struct.pack_into("<I", raw, 0x08, times)              # i_atime
    struct.pack_into("<I", raw, 0x0C, times)              # i_ctime
    struct.pack_into("<I", raw, 0x10, times)              # i_mtime
    struct.pack_into("<H", raw, 0x1A, links)              # i_links_count
    struct.pack_into("<I", raw, 0x1C, blocks & 0xFFFFFFFF)  # i_blocks_lo
    struct.pack_into("<I", raw, 0x20, _EXTENTS_FL)        # i_flags
    raw[0x28:0x28 + len(extents)] = extents               # i_block[15]
    struct.pack_into("<I", raw, 0x6C, (size >> 32) & 0xFFFFFFFF)  # i_size_high
    struct.pack_into("<H", raw, 0x80, 32)                 # i_extra_isize
    return bytes(raw)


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
        self._run_starts = ()
        self._run_hint = 0
        self._profile = None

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
            self._build_metadata()
        except BaseException:
            _close_all(sources)
            raise

    def __len__(self):
        return self._blocks * BLOCK_SIZE

    def _pack_superblock(self, free_blocks, free_inodes, block_group_nr):
        """The 1024-byte ext4 superblock body (placed at offset 1024 or 0)."""
        sb = bytearray(1024)

        def u16(off, value):
            struct.pack_into("<H", sb, off, value)

        def u32(off, value):
            struct.pack_into("<I", sb, off, value)

        u32(0x00, self._groups * self._ipg)       # s_inodes_count
        u32(0x04, self._blocks)                   # s_blocks_count_lo
        # s_r_blocks_count_lo (0x08) = 0.
        u32(0x0C, free_blocks)                    # s_free_blocks_count_lo
        u32(0x10, free_inodes)                    # s_free_inodes_count
        # s_first_data_block (0x14) = 0.
        u32(0x18, 2)                              # s_log_block_size
        u32(0x1C, 2)                              # s_log_cluster_size
        u32(0x20, BLOCKS_PER_GROUP)               # s_blocks_per_group
        u32(0x24, BLOCKS_PER_GROUP)               # s_clusters_per_group
        u32(0x28, self._ipg)                      # s_inodes_per_group
        u32(0x2C, self._max_mtime)                # s_mtime
        u32(0x30, self._max_mtime)                # s_wtime
        # s_mnt_count (0x34) = 0.
        u16(0x36, 0xFFFF)                         # s_max_mnt_count
        u16(0x38, 0xEF53)                         # s_magic
        u16(0x3A, 1)                              # s_state (clean)
        u16(0x3C, 1)                              # s_errors (continue)
        u32(0x40, self._max_mtime)                # s_lastcheck
        u32(0x4C, 1)                              # s_rev_level
        u32(0x54, 11)                             # s_first_ino
        u16(0x58, 256)                            # s_inode_size
        u16(0x5A, block_group_nr)                 # s_block_group_nr
        # s_feature_compat (0x5C) = 0.
        u32(0x60, 0x42)                           # FILETYPE | EXTENTS
        u32(0x64, 0x43)                           # SPARSE_SUPER|LARGE_FILE|EXTRA_ISIZE
        sb[0x68:0x68 + 16] = self._uuid           # s_uuid
        label = self._label.encode("utf-8")
        sb[0x78:0x78 + len(label)] = label        # s_volume_name
        u16(0x15C, 32)                            # s_min_extra_isize
        u16(0x15E, 32)                            # s_want_extra_isize
        return bytes(sb)

    def _build_root_dir(self, meta, root_block):
        """One 4096-byte root directory: ``.``, ``..``, then a file per source."""
        names = [s.name.encode("utf-8") for s in self._sources]
        buf = bytearray(BLOCK_SIZE)
        items = [(2, b".", 2), (2, b"..", 2)]
        items += [(11 + i, names[i], 1) for i in range(len(names))]
        last = len(items) - 1
        pos = 0
        for idx, (ino, name, file_type) in enumerate(items):
            name_len = len(name)
            if idx == last:
                rec_len = BLOCK_SIZE - pos   # stretch to the block end
            else:
                rec_len = (8 + name_len + 3) & ~3
            struct.pack_into("<IHBB", buf, pos, ino, rec_len, name_len, file_type)
            buf[pos + 8:pos + 8 + name_len] = name
            pos += rec_len
        meta[root_block] = bytes(buf)

    def _build_metadata(self):
        """Build every metadata block: superblocks, GDT, bitmaps, inode tables,
        the root directory, and each file's extent tree. File data is spread
        across all groups (one contiguous run per group) and described by depth
        0/1/2 extent trees; the file bytes are served from the source files on
        read, so no source contents are read here.
        """
        blocks = self._blocks
        groups = self._groups
        ipg = self._ipg
        gdt_blocks = self._gdt_blocks
        itable_blocks = ipg // _INODES_PER_BLOCK

        # Per-group metadata block locations.
        layouts = []
        for g in range(groups):
            base = g * BLOCKS_PER_GROUP
            if g == 0:
                sb_block, gdt_start = 0, 1
                bb = 1 + gdt_blocks
                ib = bb + 1
                itable = ib + 1
            elif _is_sparse_super_group(g):
                sb_block, gdt_start = base, base + 1
                bb = base + 1 + gdt_blocks
                ib = bb + 1
                itable = ib + 1
            else:
                sb_block = gdt_start = None
                bb = base
                ib = base + 1
                itable = ib + 1
            layouts.append({"sb_block": sb_block, "gdt_start": gdt_start,
                            "bb": bb, "ib": ib, "itable": itable})

        # The root directory occupies the first block after group 0's metadata.
        root_block = layouts[0]["itable"] + itable_blocks

        # Allocate every fixed metadata block as a zeroed bytearray.
        meta = {}
        for g in range(groups):
            L = layouts[g]
            if L["sb_block"] is not None:
                meta[L["sb_block"]] = bytearray(BLOCK_SIZE)
            if L["gdt_start"] is not None:
                for i in range(gdt_blocks):
                    meta[L["gdt_start"] + i] = bytearray(BLOCK_SIZE)
            meta[L["bb"]] = bytearray(BLOCK_SIZE)
            meta[L["ib"]] = bytearray(BLOCK_SIZE)
            for i in range(itable_blocks):
                meta[L["itable"] + i] = bytearray(BLOCK_SIZE)
        meta[root_block] = bytearray(BLOCK_SIZE)

        # Block and inode bitmaps. Metadata/root blocks and reserved/file
        # inodes are used; padding bits (inode bits past ipg, and the final
        # group's block bits past the volume end) are set so e2fsck never sees
        # a free bit pointing at a non-existent inode or block.
        block_bitmaps = [bytearray(BLOCK_SIZE) for _ in range(groups)]
        inode_bitmaps = [bytearray(BLOCK_SIZE) for _ in range(groups)]
        used_blocks = [0] * groups
        used_inodes = [_RESERVED_INODES] + [0] * (groups - 1)

        def mark_block(block):
            g = block // BLOCKS_PER_GROUP
            bit = block - g * BLOCKS_PER_GROUP
            block_bitmaps[g][bit // 8] |= 1 << (bit % 8)
            used_blocks[g] += 1

        def mark_range(start, count):
            """Mark ``count`` blocks from ``start`` used, in bulk (whole bytes)."""
            while count > 0:
                g = start // BLOCKS_PER_GROUP
                bit = start - g * BLOCKS_PER_GROUP
                seg = min(count, BLOCKS_PER_GROUP - bit)
                bm = block_bitmaps[g]
                first_byte = bit // 8
                last_bit = bit + seg - 1
                last_byte = last_bit // 8
                if first_byte == last_byte:
                    lo, hi = bit % 8, last_bit % 8
                    bm[first_byte] |= ((1 << (hi + 1)) - 1) ^ ((1 << lo) - 1)
                else:
                    bm[first_byte] |= ((1 << 8) - 1) ^ ((1 << (bit % 8)) - 1)
                    if last_byte - first_byte > 1:
                        bm[first_byte + 1:last_byte] = \
                            b"\xff" * (last_byte - first_byte - 1)
                    bm[last_byte] |= (1 << (last_bit % 8 + 1)) - 1
                used_blocks[g] += seg
                start += seg
                count -= seg

        def clear_range(start, count):
            """Mark ``count`` blocks from ``start`` free (unused reserve only)."""
            while count > 0:
                g = start // BLOCKS_PER_GROUP
                bit = start - g * BLOCKS_PER_GROUP
                seg = min(count, BLOCKS_PER_GROUP - bit)
                bm = block_bitmaps[g]
                first_byte = bit // 8
                last_bit = bit + seg - 1
                last_byte = last_bit // 8
                if first_byte == last_byte:
                    lo, hi = bit % 8, last_bit % 8
                    mask = ((1 << (hi + 1)) - 1) ^ ((1 << lo) - 1)
                    bm[first_byte] &= ~mask & 0xFF
                else:
                    bm[first_byte] &= ((1 << (bit % 8)) - 1)
                    if last_byte - first_byte > 1:
                        bm[first_byte + 1:last_byte] = \
                            b"\x00" * (last_byte - first_byte - 1)
                    bm[last_byte] &= ~((1 << (last_bit % 8 + 1)) - 1) & 0xFF
                used_blocks[g] -= seg
                start += seg
                count -= seg

        for block in meta:
            mark_block(block)
        final_g = groups - 1
        for bit in range(blocks - final_g * BLOCKS_PER_GROUP, BLOCKS_PER_GROUP):
            block_bitmaps[final_g][bit // 8] |= 1 << (bit % 8)

        # Reserve room for every file's leaf/index blocks at the head of group
        # 0's free area so a full-size file cannot consume them. Whatever is
        # not used is returned below once each tree is built.
        reserve = _extent_reserve_blocks(groups, [s.size for s in self._sources])
        reserve_start = root_block + 1
        if reserve_start + reserve > min(BLOCKS_PER_GROUP, blocks):
            raise ValueError("extent reserve exceeds group 0")
        mark_range(reserve_start, reserve)

        # Free data ranges per group: everything after that group's inode table
        # (and after the reserve in group 0).
        free_ranges = []
        for g in range(groups):
            start = layouts[g]["itable"] + itable_blocks
            if g == 0:
                start = reserve_start + reserve
            end = min((g + 1) * BLOCKS_PER_GROUP, blocks)
            if end > start:
                free_ranges.append((start, end))

        # Place each file's data contiguously across groups: one run (and one
        # extent) per group, in group order.
        runs = []
        file_runs = [None] * self.file_count
        gi = 0
        pos = free_ranges[0][0]
        for i, source in enumerate(self._sources):
            need = _ceil_div(source.size, BLOCK_SIZE)
            if need == 0:
                file_runs[i] = []
                continue
            fr = []
            logical = 0
            while need > 0:
                while gi < len(free_ranges) and pos >= free_ranges[gi][1]:
                    gi += 1
                    if gi < len(free_ranges):
                        pos = free_ranges[gi][0]
                if gi >= len(free_ranges):
                    raise ValueError("volume is too small for the source files")
                start, end = free_ranges[gi]
                take = min(need, end - pos)
                mark_range(pos, take)
                fr.append((pos, take))
                runs.append((pos, pos + take, i, logical))
                logical += take
                pos += take
                need -= take
            file_runs[i] = fr
        self._runs = runs
        self._run_starts = tuple(r[0] for r in runs)

        # Build each file's extent tree, allocating leaf/index blocks from the
        # reserve. Leaf and index blocks are written into ``meta`` so they are
        # part of the image and were already marked used by the reserve above.
        reserve_cursor = reserve_start

        def build_tree(extents):
            nonlocal reserve_cursor
            n = len(extents)
            if n <= 4:
                return (_pack_extent_header(n, 4, 0)
                        + b"".join(_pack_extent(*e) for e in extents), 0)

            leaves = _ceil_div(n, _EXTENTS_PER_BLOCK)
            leaf_first = []
            leaf_blocks = []
            for li in range(leaves):
                chunk = extents[li * _EXTENTS_PER_BLOCK:(li + 1) * _EXTENTS_PER_BLOCK]
                leaf_first.append(chunk[0][0])
                leaf_blocks.append(
                    _pack_extent_header(len(chunk), _EXTENTS_PER_BLOCK, 0)
                    + b"".join(_pack_extent(*e) for e in chunk))
            leaf_addrs = list(range(reserve_cursor, reserve_cursor + leaves))
            reserve_cursor += leaves
            allocated = leaves

            if leaves <= 4:
                i_block = _pack_extent_header(leaves, 4, 1) + b"".join(
                    _pack_index(leaf_first[li], leaf_addrs[li])
                    for li in range(leaves))
            else:
                nindex = _ceil_div(leaves, _EXTENTS_PER_BLOCK)
                if nindex > 4:
                    raise ValueError("extent tree too deep")
                index_blocks = []
                index_first = []
                for ii in range(nindex):
                    idx = list(range(ii * _EXTENTS_PER_BLOCK,
                                      min((ii + 1) * _EXTENTS_PER_BLOCK, leaves)))
                    index_first.append(leaf_first[idx[0]])
                    index_blocks.append(
                        _pack_extent_header(len(idx), _EXTENTS_PER_BLOCK, 1)
                        + b"".join(_pack_index(leaf_first[li], leaf_addrs[li])
                                   for li in idx))
                index_addrs = list(range(reserve_cursor, reserve_cursor + nindex))
                reserve_cursor += nindex
                allocated += nindex
                for ii in range(nindex):
                    meta[index_addrs[ii]] = bytearray(index_blocks[ii])
                i_block = _pack_extent_header(nindex, 4, 2) + b"".join(
                    _pack_index(index_first[ii], index_addrs[ii])
                    for ii in range(nindex))

            for li in range(leaves):
                meta[leaf_addrs[li]] = bytearray(leaf_blocks[li])
            return i_block, allocated

        # Reserved inodes 1..10 live in group 0; files start at inode 11.
        for ino in range(1, _RESERVED_INODES + 1):
            inode_bitmaps[0][(ino - 1) // 8] |= 1 << ((ino - 1) % 8)
        for i in range(self.file_count):
            ino = 11 + i
            g = (ino - 1) // ipg
            idx = (ino - 1) % ipg
            inode_bitmaps[g][idx // 8] |= 1 << (idx % 8)
            used_inodes[g] += 1

        # Inode bits past ipg are padding (no real inode behind them); set
        # them. ipg is a power of two, so the boundary is a whole byte.
        for g in range(groups):
            inode_bitmaps[g][ipg // 8:] = b"\xff" * (BLOCK_SIZE - ipg // 8)

        # Inode tables: root (inode 2) and the file inodes.
        def write_inode(ino, raw):
            g = (ino - 1) // ipg
            idx = (ino - 1) % ipg
            block = layouts[g]["itable"] + idx // _INODES_PER_BLOCK
            off = (idx % _INODES_PER_BLOCK) * 256
            meta[block][off:off + 256] = raw

        write_inode(2, _pack_inode(
            mode=0o40755, size=4096, links=2, blocks=8,
            times=self._max_mtime,
            extents=_pack_extent_header(1, 4, 0)
            + _pack_extent(0, 1, 0, root_block),
        ))
        for i, source in enumerate(self._sources):
            data_blocks = _ceil_div(source.size, BLOCK_SIZE)
            if data_blocks == 0:
                extents = _pack_extent_header(0, 4, 0)
                tree_blocks = 0
            else:
                extent_list = []
                logical = 0
                for phys, length in file_runs[i]:
                    extent_list.append((logical, length, 0, phys))
                    logical += length
                extents, tree_blocks = build_tree(extent_list)
            if (data_blocks + tree_blocks) * 8 > 0xFFFFFFFF:
                raise ValueError("file exceeds ext4 large_file block count limit")
            write_inode(11 + i, _pack_inode(
                mode=0o100000 | source.mode, size=source.size, links=1,
                blocks=(data_blocks + tree_blocks) * 8, times=source.mtime,
                extents=extents,
            ))

        # Return any reserve the extent trees did not need.
        if reserve_cursor < reserve_start + reserve:
            clear_range(reserve_cursor, reserve_start + reserve - reserve_cursor)

        self._build_root_dir(meta, root_block)

        # Free counts come from the used counts so they always agree with the
        # bitmaps (padding bits are not real blocks or inodes).
        free_b_per_group = [
            min(BLOCKS_PER_GROUP, blocks - g * BLOCKS_PER_GROUP) - used_blocks[g]
            for g in range(groups)]
        free_i_per_group = [ipg - used_inodes[g] for g in range(groups)]
        free_blocks = sum(free_b_per_group)
        free_inodes = sum(free_i_per_group)

        # Write the bitmaps into their metadata blocks.
        for g in range(groups):
            meta[layouts[g]["bb"]][:] = block_bitmaps[g]
            meta[layouts[g]["ib"]][:] = inode_bitmaps[g]

        # Group descriptor table (one 32-byte descriptor per group).
        gdt = bytearray(gdt_blocks * BLOCK_SIZE)
        for g in range(groups):
            L = layouts[g]
            gdt[g * _DESC_SIZE:(g + 1) * _DESC_SIZE] = _pack_desc(
                L["bb"], L["ib"], L["itable"],
                free_b_per_group[g], free_i_per_group[g], 1 if g == 0 else 0)
        for i in range(gdt_blocks):
            meta[layouts[0]["gdt_start"] + i][:] = \
                gdt[i * BLOCK_SIZE:(i + 1) * BLOCK_SIZE]

        # Primary superblock at offset 1024 of block 0.
        meta[0][1024:1024 + 1024] = \
            self._pack_superblock(free_blocks, free_inodes, 0)

        # Backup superblock (at offset 0) and GDT copy in each sparse group.
        for g in range(1, groups):
            if _is_sparse_super_group(g):
                L = layouts[g]
                meta[L["sb_block"]][0:1024] = \
                    self._pack_superblock(free_blocks, free_inodes, g)
                for i in range(gdt_blocks):
                    meta[L["gdt_start"] + i][:] = \
                        gdt[i * BLOCK_SIZE:(i + 1) * BLOCK_SIZE]

        self._meta = {
            block: (bytes(data) + bytes(BLOCK_SIZE))[:BLOCK_SIZE]
            for block, data in meta.items()
        }

    def set_profiler(self, profiler):
        """Attach an opt-in read profiler, or None to disable it."""
        self._profile = profiler

    def _lookup_run(self, block):
        runs = self._runs
        if not runs:
            return None
        hint = self._run_hint
        if 0 <= hint < len(runs):
            run = runs[hint]
            if run[0] <= block < run[1]:
                return run
        i = bisect_right(self._run_starts, block) - 1
        if i < 0:
            return None
        run = runs[i]
        if block >= run[1]:
            return None
        self._run_hint = i
        return run

    def _source_mmap(self, source):
        if source.mm is not None:
            if source.mv is None:
                source.mv = memoryview(source.mm)
            return source.mm
        if source.size < MMAP_MIN_SIZE:
            return None
        try:
            st = os.fstat(source.fd)
            length = min(source.size, st.st_size)
            if length <= 0:
                source.mm_len = 0
                return None
            mm = mmap.mmap(source.fd, length, access=mmap.ACCESS_READ)
        except (OSError, ValueError):
            return None
        try:
            mm.madvise(mmap.MADV_SEQUENTIAL)
        except Exception:
            pass
        source.mm = mm
        source.mm_len = length
        source.mv = memoryview(mm)
        return mm

    def _prefetch_source(self, source, byte_off):
        mm_len = source.mm_len
        if source.prefetch_failed or byte_off >= mm_len:
            source.prefetch_at = 1 << 62
            return
        start = source.prefetch_end
        new_run = byte_off < source.prefetch_start or start < byte_off
        if new_run:
            start = byte_off & ~(BLOCK_SIZE - 1)
        length = mm_len - start
        if length > PREFETCH_CHUNK:
            length = PREFETCH_CHUNK
        if length <= 0:
            source.prefetch_at = 1 << 62
            return
        profile = self._profile
        t0 = time.perf_counter() if profile is not None else 0.0
        try:
            os.posix_fadvise(source.fd, start, length, os.POSIX_FADV_WILLNEED)
        except (AttributeError, OSError, ValueError) as exc:
            source.prefetch_failed = True
            source.prefetch_at = 1 << 62
            if profile is not None:
                profile.note_prefetch_failed(time.perf_counter() - t0, exc)
            return
        if profile is not None:
            profile.note_prefetch(time.perf_counter() - t0, length)
        if new_run:
            source.prefetch_start = start
        source.prefetch_end = start + length
        if source.prefetch_end >= mm_len:
            source.prefetch_at = 1 << 62
        else:
            source.prefetch_at = source.prefetch_end - PREFETCH_MARGIN

    def read_into(self, out, n, start, nbytes):
        """Copy ``[start, start + nbytes)`` of the volume into ``out[n:n + nbytes]``.

        Raises ``IndexError`` if the image range is out of bounds and
        ``ValueError`` if ``out`` is too short to hold ``nbytes`` bytes at
        ``n``.
        """
        if start < 0 or nbytes < 0 or start + nbytes > len(self):
            raise IndexError("image range out of bounds")
        if n < 0 or n + nbytes > len(out):
            raise ValueError("output buffer too short")
        profile = self._profile
        if profile is None:
            if nbytes == BLOCK_SIZE and (start & (BLOCK_SIZE - 1)) == 0:
                block = start >> 12
                data = self._meta.get(block)
                if data is not None:
                    out[n:n + BLOCK_SIZE] = data
                else:
                    self._copy_data_block(out, n, block)
                return
            pos = start
            end = start + nbytes
            out_pos = n
            meta = self._meta
            while pos < end:
                block = pos // BLOCK_SIZE
                block_off = pos % BLOCK_SIZE
                take = min(BLOCK_SIZE - block_off, end - pos)
                data = meta.get(block)
                if data is not None:
                    out[out_pos:out_pos + take] = data[block_off:block_off + take]
                else:
                    self._copy_data_slice(out, out_pos, block, block_off, take)
                pos += take
                out_pos += take
            return
        if nbytes == BLOCK_SIZE and (start & (BLOCK_SIZE - 1)) == 0:
            block = start >> 12
            data = self._meta.get(block)
            if data is not None:
                profile.note_meta_block()
                out[n:n + BLOCK_SIZE] = data
            else:
                self._copy_data_block_profiled(out, n, block, profile)
            return
        self._read_into_profiled(out, n, start, nbytes, profile)

    def _read_into_profiled(self, out, n, start, nbytes, profile):
        pos = start
        end = start + nbytes
        out_pos = n
        meta = self._meta
        while pos < end:
            block = pos // BLOCK_SIZE
            block_off = pos % BLOCK_SIZE
            take = min(BLOCK_SIZE - block_off, end - pos)
            data = meta.get(block)
            if data is not None:
                profile.note_meta_block()
                out[out_pos:out_pos + take] = data[block_off:block_off + take]
            else:
                self._copy_data_slice_profiled(
                    out, out_pos, block, block_off, take, profile)
            pos += take
            out_pos += take

    def _copy_data_block(self, out, out_pos, block):
        runs = self._runs
        run = None
        hint = self._run_hint
        if hint < len(runs):
            r = runs[hint]
            if r[0] <= block < r[1]:
                run = r
        if run is None:
            run = self._lookup_run(block)
            if run is None:
                out[out_pos:out_pos + BLOCK_SIZE] = _ZERO_BLOCK
                return
        first, _end, src_index, src_block_off = run
        source = self._sources[src_index]
        byte_off = (src_block_off + (block - first)) * BLOCK_SIZE
        remaining = source.size - byte_off
        if remaining <= 0:
            out[out_pos:out_pos + BLOCK_SIZE] = _ZERO_BLOCK
            return
        take = BLOCK_SIZE if remaining >= BLOCK_SIZE else remaining
        mm = source.mm
        if mm is None:
            mm = self._source_mmap(source)
        if mm is not None:
            if byte_off >= source.prefetch_at or byte_off < source.prefetch_start:
                self._prefetch_source(source, byte_off)
            if byte_off >= source.mm_len:
                take = 0
            elif byte_off + take > source.mm_len:
                take = source.mm_len - byte_off
            if take > 0:
                out[out_pos:out_pos + take] = source.mv[byte_off:byte_off + take]
            if take < BLOCK_SIZE:
                out[out_pos + take:out_pos + BLOCK_SIZE] = bytes(BLOCK_SIZE - take)
            return
        data = os.pread(source.fd, take, byte_off)
        if len(data) < BLOCK_SIZE:
            data = data + bytes(BLOCK_SIZE - len(data))
        out[out_pos:out_pos + BLOCK_SIZE] = data

    def _copy_data_block_profiled(self, out, out_pos, block, profile):
        runs = self._runs
        run = None
        hint = self._run_hint
        if hint < len(runs):
            r = runs[hint]
            if r[0] <= block < r[1]:
                run = r
        if run is None:
            run = self._lookup_run(block)
            if run is None:
                profile.note_zero_block()
                out[out_pos:out_pos + BLOCK_SIZE] = _ZERO_BLOCK
                return
        first, _end, src_index, src_block_off = run
        source = self._sources[src_index]
        byte_off = (src_block_off + (block - first)) * BLOCK_SIZE
        remaining = source.size - byte_off
        if remaining <= 0:
            profile.note_zero_block()
            out[out_pos:out_pos + BLOCK_SIZE] = _ZERO_BLOCK
            return
        take = BLOCK_SIZE if remaining >= BLOCK_SIZE else remaining
        mm = source.mm
        if mm is None:
            mm = self._source_mmap(source)
        if mm is not None:
            if byte_off >= source.prefetch_at or byte_off < source.prefetch_start:
                self._prefetch_source(source, byte_off)
            avail = max(0, min(take, source.mm_len - byte_off))
            t0 = time.perf_counter()
            if avail > 0:
                out[out_pos:out_pos + avail] = source.mv[byte_off:byte_off + avail]
            profile.note_pread(time.perf_counter() - t0, avail)
            if avail < BLOCK_SIZE:
                out[out_pos + avail:out_pos + BLOCK_SIZE] = bytes(BLOCK_SIZE - avail)
            return
        t0 = time.perf_counter()
        data = os.pread(source.fd, take, byte_off)
        profile.note_pread(time.perf_counter() - t0, len(data))
        if len(data) < BLOCK_SIZE:
            data = data + bytes(BLOCK_SIZE - len(data))
        out[out_pos:out_pos + BLOCK_SIZE] = data

    def _copy_data_slice(self, out, out_pos, block, block_off, take):
        run = self._lookup_run(block)
        if run is None:
            out[out_pos:out_pos + take] = bytes(take)
            return
        first, _end, src_index, src_block_off = run
        source = self._sources[src_index]
        byte_off = (src_block_off + (block - first)) * BLOCK_SIZE + block_off
        remaining = source.size - byte_off
        if remaining <= 0:
            out[out_pos:out_pos + take] = bytes(take)
            return
        n = take if take <= remaining else remaining
        mm = self._source_mmap(source)
        if mm is not None:
            if byte_off >= source.prefetch_at or byte_off < source.prefetch_start:
                self._prefetch_source(source, byte_off)
            if byte_off >= source.mm_len:
                n = 0
            elif byte_off + n > source.mm_len:
                n = source.mm_len - byte_off
            if n > 0:
                out[out_pos:out_pos + n] = source.mv[byte_off:byte_off + n]
            if n < take:
                out[out_pos + n:out_pos + take] = bytes(take - n)
            return
        data = os.pread(source.fd, n, byte_off)
        out[out_pos:out_pos + len(data)] = data
        if len(data) < take:
            out[out_pos + len(data):out_pos + take] = bytes(take - len(data))

    def _copy_data_slice_profiled(self, out, out_pos, block, block_off, take, profile):
        run = self._lookup_run(block)
        if run is None:
            profile.note_zero_block()
            out[out_pos:out_pos + take] = bytes(take)
            return
        first, _end, src_index, src_block_off = run
        source = self._sources[src_index]
        block_byte_off = (src_block_off + (block - first)) * BLOCK_SIZE
        remaining = source.size - block_byte_off
        if remaining <= 0:
            profile.note_zero_block()
            out[out_pos:out_pos + take] = bytes(take)
            return
        block_len = BLOCK_SIZE if remaining >= BLOCK_SIZE else remaining
        mm = self._source_mmap(source)
        if mm is not None:
            if (block_byte_off + block_off >= source.prefetch_at or
                    block_byte_off + block_off < source.prefetch_start):
                self._prefetch_source(source, block_byte_off + block_off)
            avail = max(0, min(block_len, source.mm_len - block_byte_off))
            n = max(0, min(take, avail - block_off))
            t0 = time.perf_counter()
            if n > 0:
                out[out_pos:out_pos + n] = \
                    source.mv[block_byte_off + block_off:block_byte_off + block_off + n]
            profile.note_pread(time.perf_counter() - t0, avail)
            if n < take:
                out[out_pos + n:out_pos + take] = bytes(take - n)
            return
        t0 = time.perf_counter()
        data = os.pread(source.fd, block_len, block_byte_off)
        profile.note_pread(time.perf_counter() - t0, len(data))
        n = max(0, min(take, len(data) - block_off))
        if n > 0:
            out[out_pos:out_pos + n] = data[block_off:block_off + n]
        if n < take:
            out[out_pos + n:out_pos + take] = bytes(take - n)

    def pack_replies(self, out, n, reads, wire_header, header_size,
                     sector_size, magic, op_data, op_error, max_blocks):
        """Write wire-order DATA/ERROR replies directly into ``out``."""
        size = len(self)
        meta = self._meta
        runs = self._runs
        sources = self._sources
        profile = self._profile
        zero = _ZERO_BLOCK
        run_hint = self._run_hint
        blk = BLOCK_SIZE
        mask = blk - 1
        out_view = memoryview(out)
        pack_into = wire_header.pack_into
        meta_get = meta.get
        run_count = len(runs)
        pread = os.pread
        perf_counter = time.perf_counter
        if profile is not None:
            note_pread = profile.note_pread
            note_meta_block = profile.note_meta_block
            note_zero_block = profile.note_zero_block
        for lba, count in reads:
            start = lba * sector_size
            nbytes = count * sector_size
            if count < 1 or count > max_blocks or start + nbytes > size:
                print(f"read rejected lba={lba} n={count}", flush=True)
                pack_into(out, n, magic, op_error, lba, 1)
                n += header_size
                continue
            pack_into(out, n, magic, op_data, lba, count)
            n += header_size
            if nbytes == blk and (start & mask) == 0:
                block = start >> 12
                run = None
                if run_hint < run_count:
                    r = runs[run_hint]
                    if r[0] <= block < r[1]:
                        run = r
                if run is None:
                    data = meta_get(block)
                    if data is not None:
                        if profile is not None:
                            note_meta_block()
                        out_view[n:n + blk] = data
                        n += nbytes
                        continue
                    run = self._lookup_run(block)
                    run_hint = self._run_hint
                if run is None:
                    if profile is not None:
                        note_zero_block()
                    out_view[n:n + blk] = zero
                    n += nbytes
                    continue
                first, _end_block, src_index, src_block_off = run
                source = sources[src_index]
                byte_off = (src_block_off + (block - first)) * blk
                remaining = source.size - byte_off
                if remaining <= 0:
                    if profile is not None:
                        note_zero_block()
                    out_view[n:n + blk] = zero
                    n += nbytes
                    continue
                data_take = blk if remaining >= blk else remaining
                mm = source.mm
                if mm is None:
                    mm = self._source_mmap(source)
                if mm is not None:
                    if byte_off >= source.prefetch_at or byte_off < source.prefetch_start:
                        self._prefetch_source(source, byte_off)
                    if byte_off >= source.mm_len:
                        data_take = 0
                    elif byte_off + data_take > source.mm_len:
                        data_take = source.mm_len - byte_off
                    if profile is not None:
                        t0 = perf_counter()
                        if data_take > 0:
                            out_view[n:n + data_take] = \
                                source.mv[byte_off:byte_off + data_take]
                        note_pread(perf_counter() - t0, data_take)
                    elif data_take > 0:
                        out_view[n:n + data_take] = \
                            source.mv[byte_off:byte_off + data_take]
                    if data_take < blk:
                        out_view[n + data_take:n + blk] = bytes(blk - data_take)
                else:
                    if profile is not None:
                        t0 = perf_counter()
                        data = pread(source.fd, data_take, byte_off)
                        note_pread(perf_counter() - t0, len(data))
                    else:
                        data = pread(source.fd, data_take, byte_off)
                    if len(data) < blk:
                        data = data + bytes(blk - len(data))
                    out_view[n:n + blk] = data
                n += nbytes
                continue
            pos = start
            end = start + nbytes
            out_pos = n
            while pos < end:
                block = pos // blk
                block_off = pos & mask
                take = blk - block_off
                remain = end - pos
                if take > remain:
                    take = remain
                data = meta_get(block)
                if data is not None:
                    if profile is not None:
                        note_meta_block()
                    out_view[out_pos:out_pos + take] = data[block_off:block_off + take]
                    pos += take
                    out_pos += take
                    continue
                if block_off == 0 and take == blk:
                    run = None
                    if run_hint < run_count:
                        r = runs[run_hint]
                        if r[0] <= block < r[1]:
                            run = r
                    if run is None:
                        run = self._lookup_run(block)
                        run_hint = self._run_hint
                    if run is None:
                        if profile is not None:
                            note_zero_block()
                        out_view[out_pos:out_pos + blk] = zero
                        pos += blk
                        out_pos += blk
                        continue
                    first, _end_block, src_index, src_block_off = run
                    source = sources[src_index]
                    byte_off = (src_block_off + (block - first)) * blk
                    remaining = source.size - byte_off
                    if remaining <= 0:
                        if profile is not None:
                            note_zero_block()
                        out_view[out_pos:out_pos + blk] = zero
                        pos += blk
                        out_pos += blk
                        continue
                    data_take = blk if remaining >= blk else remaining
                    mm = source.mm
                    if mm is None:
                        mm = self._source_mmap(source)
                    if mm is not None:
                        if byte_off >= source.prefetch_at or byte_off < source.prefetch_start:
                            self._prefetch_source(source, byte_off)
                        if byte_off >= source.mm_len:
                            data_take = 0
                        elif byte_off + data_take > source.mm_len:
                            data_take = source.mm_len - byte_off
                        if profile is not None:
                            t0 = perf_counter()
                            if data_take > 0:
                                out_view[out_pos:out_pos + data_take] = \
                                    source.mv[byte_off:byte_off + data_take]
                            note_pread(perf_counter() - t0, data_take)
                        elif data_take > 0:
                            out_view[out_pos:out_pos + data_take] = \
                                source.mv[byte_off:byte_off + data_take]
                        if data_take < blk:
                            out_view[out_pos + data_take:out_pos + blk] = \
                                bytes(blk - data_take)
                    else:
                        if profile is not None:
                            t0 = perf_counter()
                            data = pread(source.fd, data_take, byte_off)
                            note_pread(perf_counter() - t0, len(data))
                        else:
                            data = pread(source.fd, data_take, byte_off)
                        if len(data) < blk:
                            data = data + bytes(blk - len(data))
                        out_view[out_pos:out_pos + blk] = data
                    pos += blk
                    out_pos += blk
                    continue
                if profile is not None:
                    self._copy_data_slice_profiled(
                        out_view, out_pos, block, block_off, take, profile)
                else:
                    self._copy_data_slice(out_view, out_pos, block, block_off, take)
                pos += take
                out_pos += take
            n += nbytes
        self._run_hint = run_hint
        out_view.release()
        return n

    def _data_block_profiled(self, block, profile):
        out = bytearray(BLOCK_SIZE)
        self._copy_data_block_profiled(out, 0, block, profile)
        return bytes(out)

    def _data_block(self, block):
        """The 4096 bytes of a non-metadata block: from a data run, else zeros."""
        out = bytearray(BLOCK_SIZE)
        self._copy_data_block(out, 0, block)
        return bytes(out)

    def __getitem__(self, s):
        """Read bytes by integer index or ``step == 1`` slice, like ``bytes``."""
        if isinstance(s, slice):
            if s.step not in (None, 1):
                raise ValueError("only step == 1 slices are supported")
            start, stop, _ = s.indices(len(self))
            out = bytearray(stop - start)
            self.read_into(out, 0, start, stop - start)
            return bytes(out)
        if isinstance(s, int):
            idx = s
            if idx < 0:
                idx += len(self)
            if idx < 0 or idx >= len(self):
                raise IndexError("index out of range")
            out = bytearray(1)
            self.read_into(out, 0, idx, 1)
            return out[0]
        raise TypeError("indices must be integers or slices")

    def close(self):
        """Close every source descriptor; safe to call more than once."""
        _close_all(self._sources)
