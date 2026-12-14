# Synthesized ext4 image mode for the FT601 NVMe server

Status: **approved** (2026-12-14).
Date: 2026-12-14

## Intent and why

Today `software/nvme_ft601_server.py` serves one of two things:

- a disk image file, mapped with `mmap` (`DiskImage`), or
- a disk image file read into memory with `--load` (plain `bytes`).

The installer that is being distributed comes as a zip of ordinary files:
one ~35 GB installer zip and four ~10 MB image variants. To install from the
FPGA NVMe device we currently have to turn those files into a second ~35 GB
ext4 image with `software/make_ext4_image.py`, then distribute/serve both the
zip contents and the derived image. That duplicated artifact is what we want
to stop producing.

New mode: point the server at the ordinary files (the extracted zip plus the
four variants) and have it **synthesize the ext4 filesystem structures on the
fly**. The volume is built in memory (metadata only), while each file's data
stays in its own file on disk and is read on demand. No `.img` is ever
written. The existing image and `--load` modes, and
`software/make_ext4_image.py`, stay exactly as they are.

The other side is an Android Linux system. It already mounts the current ext4
image read-only, so an ext4-compatible synthesized volume needs no change on
the installer side. The volume is strictly read-only: there is no write path
in the FPGA protocol or the server.

## Goals

- Add a **synthetic mode** to `software/nvme_ft601_server.py`: given a list of
  regular files, serve a valid, read-only ext4 volume whose root directory
  contains those files at their basenames.
- Build only filesystem metadata in memory (a few MB for a 36 GB volume).
  File bytes are never copied, prefetched, or cached; they are `pread` from
  the source files when a block is requested.
- Support the real workload: a single file larger than 4 GiB (the 35 GB zip),
  several 10 MB files, and a total volume of roughly 36 GB.
- Keep the existing modes byte-for-byte compatible: a positional image path
  still maps (or `--load`s) a real image exactly as today.
- Stay dependency-free at runtime: Python 3 stdlib only. `e2fsprogs` is used
  by tests and by `make_ext4_image.py`, not by the new mode.
- Be deterministic for a given file list: repeated starts of the same inputs
  produce the same metadata, UUID, and block layout.
- Start quickly and use O(1) memory in the size of the file data. Startup
  must not read file contents.

## Non-goals

- No partition table. As today, the filesystem starts at byte 0 (`/dev/nvme0n1`
  is the filesystem, not `...n1p1`).
- No FAT/exFAT. FAT32 cannot represent the 35 GB file (4 GiB − 1 byte
  per-file limit); exFAT support on the Android kernel is not guaranteed and
  does not preserve Unix modes.
- No writes, journal, or crash recovery. The volume is created from scratch
  on every server start.
- No subdirectories, symlinks, hard links, device nodes, or special files.
  Flat root, regular files only, matching `make_ext4_image.py`.
- No `metadata_csum`, `64bit`, `bigalloc`, `flex_bg`, `resize_inode`,
  `dir_index`, `inline_data`, or journal features.
- No support for volumes above 2^32 blocks (≈ 16 TiB at 4 KiB), or files above
  the ext4 `large_file` limits.
- No change to `make_ext4_image.py`; it remains the tool for producing a
  real image when one is wanted.
- Synthetic mode is available from the CLI and from `DiskServer`
  (`DiskServer(files=[...], files_from=..., size=..., label=...)`); the image
  path stays optional and existing image/`--load` behavior is unchanged.

## Anti-goals (must not happen)

- Reading the 35 GB zip into RAM or writing a temporary image onto disk.
- Making startup time or memory proportional to file data size.
- Breaking, changing the output of, or adding required arguments to the
  existing image/`--load` modes.
- Producing a filesystem that `e2fsck -fn` reports as corrupt, or that the
  ext4 driver refuses/mounts read-write.
- Depending on `mkfs.ext4`, `debugfs`, or `dumpe2fs` being installed on the
  serving machine at runtime.
- Reading a source file's contents at startup (only `stat` is allowed).

## Constraints

- **Android host filesystem support.** The volume must use only features the
  mainline ext4 driver understands: extents, `filetype`, `sparse_super`,
  `large_file`, `extra_isize`. No journal and no checksums means a read-only
  mount needs no recovery.
- **Protocol.** HELLO reports `nblocks = len(image) // 512`; for ~36 GB this
  is ~75 million, well inside the 32-bit header field. Replies are at most
  `MAX_BLOCKS * 512` bytes (4 KiB chunks in practice).
- **Reply deadline.** The firmware times out a round after 100 ms with no
  data. Per-request work is a binary search of ~hundreds of runs plus one
  `pread` per 4 KiB, so it is well inside the existing mapped-image budget.
- **Source files are assumed stable** for the lifetime of a server process.
  The server `stat`s them once at startup; replacing/truncating one while
  serving is undefined. A short read is zero-filled (same as a short image
  tail today).
- **File names** are the source basenames: non-empty, ≤ 255 bytes, no `/` or
  NUL byte. Duplicates and `lost+found` are rejected, like the current
  helper.
- **Ownership/modes** follow `make_ext4_image.py`: uid 0, gid 0, permission
  bits copied from the source, regular-file bit set. Executable installer
  scripts keep their exec bits.
- **Volume size** is data + metadata + a small free slack, rounded to 4 KiB,
  unless `--size` is given. `--size` must be large enough and 4 KiB aligned.
- **Block size** is fixed at 4096 bytes, so `len(image)` is a multiple of 4096
  and therefore of the 512-byte NVMe block.

## Approaches considered

1. **Synthesize an ext4-compatible volume in memory; serve data from files
   (chosen).** Build superblock, group descriptors, bitmaps, inode tables,
   root directory, and inodes in memory. Place each file's data blocks
   contiguously within the free runs of the block groups and describe them
   with extents. Reads resolve a logical block through an in-memory map and
   `pread` the source. Metadata for 36 GB is a few MB and the build is
   independent of file size. The Android side already mounts ext4.
2. **exFAT synthesis.** Holds the 35 GB file in one file and has simpler
   metadata, but mainline/Android kernel support is not guaranteed across the
   target images and Unix modes are lost. Rejected by the user's
   "Android + install scripts" constraints.
3. **Produce an ext4 in a memfd with `mkfs`/`debugfs` at startup.** Still an
   image, just not on disk; `debugfs` would copy 35 GB into RAM, and it would
   add a runtime e2fsprogs dependency. Rejected.

## Design

### New module: `software/synthetic_ext4.py`

A dependency-free module exposing:

```python
class SyntheticExt4:
    kind = "synthetic"
    file_count = 0    # number of source files
    data_bytes = 0    # sum of source file sizes

    def __init__(self, files, size=None, label=""):
        """files: iterable of source paths, placed at their basenames."""

    def __len__(self):            # volume size in bytes, multiple of 4096
    def __getitem__(self, s):     # slice -> bytes, for pack_data()
    def read_into(self, out, n, start, nbytes):  # zero-copy-ish path
    def close(self):              # close source fds
```

`files` entries are validated and opened read-only with `os.open`; sizes come
from `os.fstat`. No content is read during construction or at
`__len__`/startup.

The class holds:

- `_meta`: a `dict` of logical 4 KiB block number → `bytes`, holding every
  filesystem metadata block (superblock/boot block, GDT blocks, bitmaps,
  inode tables, root directory block, extent leaf blocks, backup
  superblocks/GDTs). For a 36 GB volume this is roughly 1,000 blocks
  (≈ 4 MB), dominated by per-group bitmaps/inode tables.
- `_runs`: a sorted list of `(first_block, end_block, source_index,
  source_block_offset)`, one per contiguous run of file data. ~300 entries
  for one 35 GB file across ~275 groups.
- `_size`: total volume bytes.
- source file descriptors and sizes.

`read_into` walks the requested byte range at block granularity. Metadata and
file runs are looked up by binary search; any logical block not covered by
either (free space) reads as zeros. A partial final block of a source file is
zero-padded. `__getitem__` implements only `step == 1` and assembles via the
same path; out-of-range reads raise `IndexError` like `bytes`.

### On-disk format

Emit a minimal ext4-compatible layout (an ext2-style volume with extents):

- **Block size** 4096, `s_first_data_block = 0`,
  `s_blocks_per_group = 32768` (one 4 KiB bitmap), group count =
  `ceil(blocks / 32768)`.
- **Feature flags**
  - `compat = 0`
  - `incompat = FILETYPE (0x2) | EXTENTS (0x40)`
  - `ro_compat = SPARSE_SUPER (0x1) | LARGE_FILE (0x2) | EXTRA_ISIZE (0x40)`
  - `s_rev_level = 1`, `s_first_ino = 11`, `s_inode_size = 256`,
    `s_desc_size` unused (64-bit off), `s_min_extra_isize =
    s_want_extra_isize = 32`.
- **Group layout.** Group 0: block 0 holds the boot area and primary
  superblock at offset 1024; primary GDT follows at block 1 (3 blocks for a
  36 GB volume); then block bitmap, inode bitmap, inode table. Every other
  group: block bitmap, inode bitmap, inode table at the start of the group.
  Groups in the `sparse_super` set (0, 1, powers of 3, 5, 7) additionally get
  a backup superblock at the group's first block and a backup GDT after it,
  with `s_block_group_nr` set to the group index.
- **Inodes.** `inodes_per_group` starts at 16 (one 4 KiB inode-table block)
  and doubles until the volume's groups can hold the file count (accounting
  for reserved inodes 1–10 and root inode 2). All inode-table blocks are
  written out zeroed, then the used entries are filled. Files are allocated
  inode numbers sequentially from 11, crossing into later groups when group 0
  is full. Root is inode 2.
- **Root directory.** One 4 KiB block, `.` and `..` pointing at inode 2, then
  one `file_type = 1` entry per file in the given order. `rec_len` is
  4-byte aligned and the last entry stretches to the block end.
- **Data placement.** Files are placed in list order, block-aligned, consuming
  free runs in group order; a run never spans a group's metadata. A file
  therefore becomes one or more extents, each at most 32768 blocks. Extent
  leaf blocks are allocated from group 0's free area and counted in the
  inode's `i_blocks`. Exact 60-byte extent trees are written: depth 0 when a
  file has ≤ 4 extents; otherwise a depth-1 tree (one 4 KiB leaf holds ~340
  extents, enough for the 35 GB file across ~275 groups); depth 2 is built if
  ever needed and rejected with a clear error beyond that.
- **Sizes and counts.** `i_size_lo/hi`, `i_blocks` in 512-byte units including
  extent leaves, `s_free_blocks_count`, `s_free_inodes_count`,
  `s_used_dirs_count`, and per-group free counts are filled exactly. Bits for
  blocks/inodes past the end of the volume/group are marked used.
- **Identity.** `s_uuid` is derived deterministically from the file list
  (names, sizes, order) so repeated runs match; `s_volume_name` comes from
  `--label` (default empty). All time fields are derived from the inputs, not
  the wall clock: each inode's atime/ctime/mtime is its source file's mtime in
  seconds (0 if unavailable), and `s_mtime`, `s_wtime`, and `s_lastcheck` use
  the maximum source mtime (0 if none). Two builds of the same unchanged
  file list are therefore byte-identical, including the superblock. Modes,
  uid, and gid as in Constraints.

### Volume sizing

Compute metadata size from the chosen geometry, add data bytes plus 1 MiB
slack, round up to 4 KiB. Because `inodes_per_group` and block-group count
depend on each other, iterate (bounded, like `make_ext4_image.py`) until
stable. A user `--size` skips estimation, but is validated against the
minimum.

### Server integration

- `serve(dev, image, ...)`: replace the `isinstance(image, DiskImage)` checks
  for status/cleanup with duck-typed attributes:
  - `DiskImage` gains `kind = "mapped"`; synthetic images are
    `kind = "synthetic"`; plain `bytes` (`--load`) remain the default
    `"resident"`. The existing mapped-mode log line is unchanged.
  - The existing `file_size` note stays only for `DiskImage`.
  - cleanup: call `image.close()` when present.
  - For synthetic, print the file count and source byte total, e.g.
    `serving 75497472 blocks (38654705664 bytes, synthetic: 5 files,
    37580963840 bytes)`.
- `_put_payload`: keep the fast `memoryview` path for `DiskImage`, keep the
  plain `bytes` path, and add a `read_into` path for synthetic images.
- `pack_data`/`pack_replies` are unchanged: synthetic implements slicing, so
  `image[start:end]` just works.
- Size checks: `serve`/`pack_replies` already validate `lba` and `count`
  against `len(image)`.

### CLI

Positional `image` stays optional as today (`--probe`/`--reload` take none).
New options:

- `--files PATH [PATH ...]` — source files.
- `--files-from LIST` — text file, one path per line, `#` comments; combined
  with `--files` (same rules as `make_ext4_image.py`).
- `--size BYTES` — optional volume size (integer bytes; accept `K/M/G/T`
  suffixes).
- `--label NAME` — volume label.

If neither `--files` nor `--files-from` is given, the positional image is
required, as now. `--load` is rejected together with synthetic options. The
positional image and `--files`/`--files-from` are mutually exclusive.
File-list validation errors exit with a clear message before the FT601 is
opened.

## Validation

- **`test/test_synthetic_ext4.py`** (new):
  - Build small volumes and validate the bytes with the real tools: write the
    volume to a temp file, run `e2fsck -fn` (must exit 0), `dumpe2fs -h`
    (block/inode counts, features), and `debugfs -R 'ls -l'` / `cat` to prove
    names, sizes, modes, and content.
  - Read every byte back through `__getitem__` / `read_into` (including
    unaligned and cross-group ranges, short final blocks, free space) and
    compare with the sources.
  - A > 4 GiB sparse source file (e.g. `truncate` + marker writes at start,
    middle, and end) proves `large_file`, `i_size_hi`, and multi-extent
    placement without allocating 4 GiB on the test machine. Assert startup
    performs no `pread` of source data.
  - Build the same small file list twice and assert the two volumes are
    byte-identical (deterministic identity and timestamps).
  - Duplicate basenames, missing files, too-small `--size`, invalid names,
    and too many files produce clear errors.
  - Optional read-only loop mount when the test has the privilege; skip
    cleanly otherwise.
- **`test/test_nvme_ft601_proto.py`**: add cases that `pack_replies` and the
  HELLO block count work with a synthetic image, and that existing
  image/`--load` behavior and `DiskServer` tests are unchanged.
  Follow-up (2026-12-14): `DiskServer` also accepts the synthetic `files`,
  `files_from`, `size`, and `label` options; image/`--load` behavior remains
  unchanged.
- **Hardware acceptance (operator step, not an implementer task)**: start the
  server in synthetic mode for the real installer set, confirm the Android
  host mounts it read-only as ext4 and can read the 35 GB zip (checksum), and
  confirm current image mode still works. The implementer's branch is done
  when the automated tests pass; this checklist is handed to the author,
  who has the FT601 and Android host.

## What is left to the builder

- Exact superblock/group/inode/extent field offsets and packing, following
  the ext4 on-disk layout; validate every field with `e2fsck`/`debugfs`.
- The internal shape of the allocator (free-run representation, sizing loop)
  as long as it is range-based and does not iterate per data block.
- The `--size` suffix parser and error wording.
- Test temp-file strategy for volumes too large to materialize densely.
- Whether to share the file-list parser with `make_ext4_image.py` (small
  duplication is acceptable; the two tools stay independent).
