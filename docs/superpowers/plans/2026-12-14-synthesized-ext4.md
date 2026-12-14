# Synthesized ext4 Image Mode — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a server mode that serves a read-only ext4 volume synthesized in memory from a list of ordinary files, with file data read from the source files on demand, while leaving the existing mapped-image and `--load` modes unchanged.

**Architecture:** A new `software/synthetic_ext4.py` builds only the ext4 metadata (superblock, group descriptors, bitmaps, inode tables, root directory, extent trees) in memory. Each source file's blocks are placed in the volume's free runs and described by extents; `SyntheticExt4.read_into()` resolves a logical byte range through an in-memory run map and `pread`s the source file. The server gains a `read_into` payload path, a synthetic status line, and CLI options; no image file is written.

**Tech Stack:** Python 3 stdlib only at runtime; ext4 on-disk format; `unittest`; `e2fsprogs` (`e2fsck`, `debugfs`, `dumpe2fs`) for test validation only.

**Spec:** `docs/superpowers/specs/2026-12-14-synthesized-ext4-design.md` (approved 2026-12-14). Read it before each task.

## Global Constraints

- Block size is **4096 bytes**; volume length is a multiple of 4096 (and therefore 512). `BLOCKS_PER_GROUP = 32768`, one 4 KiB bitmap per group.
- Feature flags exactly: `compat = 0`, `incompat = 0x2 | 0x40` (`FILETYPE | EXTENTS`), `ro_compat = 0x1 | 0x2 | 0x40` (`SPARSE_SUPER | LARGE_FILE | EXTRA_ISIZE`). No journal, checksums, 64-bit, flex_bg, resize_inode, dir_index, bigalloc, or inline_data.
- The runtime is **Python 3 stdlib only**. `e2fsprogs` is test-only; the server must never invoke it.
- Construction, `__len__`, and startup must **not read source file contents** (`stat`/`open` only) and must use O(metadata), not O(file data), memory. File bytes are `pread` only when a block is requested.
- Flat root only: regular files, basenames, no subdirs/symlinks/special files. Names 1–255 UTF-8 bytes, no `/` or NUL; duplicates and `lost+found` rejected. The root directory is exactly one 4096-byte block; reject a list whose entries do not fit. uid/gid 0, mode from source (`S_IMODE`), regular-file bit set.
- Deterministic: UUID from (name, size, order); inode times from source mtime; `s_mtime`/`s_wtime`/`s_lastcheck` = max source mtime. Two builds of the same unchanged list are byte-identical.
- Existing modes stay compatible: a positional image still maps (or `--load`s); the mapped `serving` line stays `..., mapped`; `DiskImage` gains `kind = "mapped"`. Do not change `software/make_ext4_image.py` or the gateware.
- Synthetic mode is available from the CLI and from `DiskServer`
  (`DiskServer(files=[...], files_from=..., size=..., label=...)`); the image
  path stays optional and existing image/`--load` behavior is unchanged.
- Source files are assumed stable while serving. A short `pread` or truncated source is zero-filled; do not raise.
- The working tree has unrelated untracked files. **Commit steps are file-scoped** (`git add <task files>` only).
- Test commands: `venv/bin/python test/test_synthetic_ext4.py`, `venv/bin/python test/test_nvme_ft601_proto.py`, `venv/bin/python test/test_disk_image.py`.
- Test tools: resolve `e2fsck`/`debugfs`/`dumpe2fs` with `shutil.which`, falling back to `/usr/sbin/<name>`. Skip the loop-mount test unless root and the mount succeeds.

## Review Focus

Failure modes the spec implies but no single task's happy path covers; each is pinned to the task that owns it:

1. **A single file larger than 4 GiB** — must use `large_file`, `i_size_high`, and a depth-1 extent tree, not wrap or truncate. Pinned by Task 4 `test_4gib_file_has_large_file_and_depth_one_extents`.
2. **Reads crossing a group boundary or a metadata gap** — must stitch extents, not return zeros across the split. Pinned by Task 4 `test_multi_group_file_spans_metadata_gap`.
3. **Reading unallocated free space** — must return zeros, not raise or leak adjacent data. Pinned by Task 2 `test_free_block_reads_zero`.
4. **A source file shrinks/truncates after startup** — reads past its new EOF must zero-fill, not raise. Pinned by Task 3 `test_source_truncated_after_build_reads_zero`.
5. **A 255-byte filename and a duplicate basename** — the long name must fit one directory entry; the duplicate must be rejected before any device is opened. Pinned by Task 3 `test_255_byte_name_round_trips` and Task 1 `test_duplicate_basenames_are_rejected`.

## Ext4 on-disk reference

Little-endian throughout. This is the subset the builder writes; zero every other byte.

**Superblock** at byte 1024, 1024 bytes:

| Offset | Field | Value |
|---:|---|---|
| 0x00 | `s_inodes_count` u32 | `groups * inodes_per_group` |
| 0x04 | `s_blocks_count_lo` u32 | total blocks |
| 0x08 | `s_r_blocks_count_lo` u32 | 0 |
| 0x0C | `s_free_blocks_count_lo` u32 | free blocks |
| 0x10 | `s_free_inodes_count` u32 | `inodes_count - 10 - file_count` |
| 0x14 | `s_first_data_block` u32 | 0 |
| 0x18 | `s_log_block_size` u32 | 2 |
| 0x1C | `s_log_cluster_size` u32 | 2 |
| 0x20 | `s_blocks_per_group` u32 | 32768 |
| 0x24 | `s_clusters_per_group` u32 | 32768 |
| 0x28 | `s_inodes_per_group` u32 | adaptive, multiple of 16 |
| 0x2C/0x30 | `s_mtime`/`s_wtime` u32 | max source mtime |
| 0x34/0x36 | `s_mnt_count`/`s_max_mnt_count` u16 | 0 / 0xFFFF |
| 0x38 | `s_magic` u16 | 0xEF53 |
| 0x3A | `s_state` u16 | 1 (clean) |
| 0x3C | `s_errors` u16 | 1 |
| 0x3E | `s_minor_rev_level` u16 | 0 |
| 0x40 | `s_lastcheck` u32 | max source mtime |
| 0x44 | `s_checkinterval` u32 | 0 |
| 0x48 | `s_creator_os` u32 | 0 (Linux) |
| 0x4C | `s_rev_level` u32 | 1 |
| 0x50/0x52 | `s_def_resuid`/`s_def_resgid` u16 | 0 |
| 0x54 | `s_first_ino` u32 | 11 |
| 0x58 | `s_inode_size` u16 | 256 |
| 0x5A | `s_block_group_nr` u16 | group number (backups) |
| 0x5C | `s_feature_compat` u32 | 0 |
| 0x60 | `s_feature_incompat` u32 | 0x42 |
| 0x64 | `s_feature_ro_compat` u32 | 0x43 |
| 0x68 | `s_uuid[16]` | deterministic |
| 0x78 | `s_volume_name[16]` | `--label`, UTF-8, ≤16 bytes |
| 0xFE | `s_desc_size` u16 | 0 (64-bit off) |
| 0x150 | `s_blocks_count_hi` u32 | 0 |
| 0x158 | `s_free_blocks_count_hi` u32 | 0 |
| 0x15C | `s_min_extra_isize` u16 | 32 |
| 0x15E | `s_want_extra_isize` u16 | 32 |

**Group descriptor** (32 bytes, primary at block 1, one per group):

| Offset | Field |
|---:|---|
| 0x00 | `bg_block_bitmap_lo` u32 |
| 0x04 | `bg_inode_bitmap_lo` u32 |
| 0x08 | `bg_inode_table_lo` u32 |
| 0x0C | `bg_free_blocks_count_lo` u16 |
| 0x0E | `bg_free_inodes_count_lo` u16 |
| 0x10 | `bg_used_dirs_count_lo` u16 |
| 0x12 | `bg_flags` u16 = 0 |
| 0x1C | `bg_itable_unused_lo` u16 = 0 |

**Inode** (256 bytes):

| Offset | Field |
|---:|---|
| 0x00 | `i_mode` u16 (`0o100000|perm` file, `0o040755` dir) |
| 0x02/0x18 | `i_uid`/`i_gid` u16 = 0 |
| 0x04 | `i_size_lo` u32 |
| 0x08/0x0C/0x10 | `i_atime`/`i_ctime`/`i_mtime` u32 (source mtime) |
| 0x14 | `i_dtime` u32 = 0 |
| 0x1A | `i_links_count` u16 (1 file, 2+subdirs dir) |
| 0x1C | `i_blocks_lo` u32 (512-byte units, includes extent leaves) |
| 0x20 | `i_flags` u32 = `0x80000` (`EXTENTS_FL`) |
| 0x28 | `i_block[60]` extent tree |
| 0x6C | `i_size_high` u32 |
| 0x74 | `i_blocks_high` u16 = 0 |
| 0x80 | `i_extra_isize` u16 = 32 |

**Extent header** (12 bytes): `eh_magic` u16 = 0xF30A, `eh_entries` u16, `eh_max` u16, `eh_depth` u16, `eh_generation` u32 = 0. In-inode `eh_max` = 4; a 4 KiB leaf/index block `eh_max` = 340.

**Extent** (12 bytes): `ee_block` u32 (logical), `ee_len` u16 (1–32768 initialized; 32768 sets the high bit but is still initialized; values above 32768 mean unwritten), `ee_start_hi` u16, `ee_start_lo` u32. **Index** (12 bytes): `ei_block` u32, `ei_leaf_lo` u32, `ei_leaf_hi` u16, `ei_unused` u16.

**Directory entry:** `inode` u32, `rec_len` u16, `name_len` u8, `file_type` u8 (1 regular, 2 dir), name bytes, pad to 4. `rec_len = (8 + name_len + 3) & ~3` except the last entry, which stretches to the block end.

**Bitmaps:** 4096 bytes per group; bit `n` = byte `n//8`, bit `n%8` (LSB first). Block bit `n` is block `group*32768 + n`; inode bit `n` is inode `group*ipg + n + 1`.

**Sparse super groups:** 0, 1, and group numbers that are powers of 3, 5, or 7. A backup group stores a copy of the superblock at its first block (offset 0, `s_block_group_nr` set) and copies of the GDT blocks immediately after. Mark those blocks used.

## Task 1: Input collection, geometry, and deterministic sizing

**Files:**
- Create: `software/synthetic_ext4.py`
- Create: `test/test_synthetic_ext4.py`

**Interfaces:**
- Produces: `BLOCK_SIZE = 4096`, `FREE_SLACK = 1 << 20`, `parse_size(text: str) -> int`, `_choose_ipg(groups: int, file_count: int) -> int`; `class SyntheticExt4` with `kind = "synthetic"`, `file_count: int`, `data_bytes: int`, `__init__(files, size=None, label="")`, `__len__()`, `close()`. Task 2 adds `__getitem__`/`read_into`; Task 5/6 import this class and `parse_size`.
- `__init__` raises `ValueError` for invalid input and `OSError` for I/O failures. All opened descriptors are closed if construction fails.

- [ ] **Step 1: Write the failing tests**

```python
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "software"))

from synthetic_ext4 import (SyntheticExt4, parse_size, BLOCK_SIZE, FREE_SLACK,
                            _choose_ipg)


class TestSyntheticInputs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _file(self, name, data):
        p = self.root / name
        p.write_bytes(data)
        return str(p)

    def test_counts_and_volume_are_4k_aligned(self):
        a = self._file("a.bin", b"a" * 5000)
        b = self._file("b.bin", b"b" * 7000)
        img = SyntheticExt4([a, b])
        self.addCleanup(img.close)
        self.assertEqual(img.kind, "synthetic")
        self.assertEqual(img.file_count, 2)
        self.assertEqual(img.data_bytes, 12000)
        self.assertEqual(len(img) % BLOCK_SIZE, 0)
        self.assertGreaterEqual(len(img), img.data_bytes + FREE_SLACK)

    def test_duplicate_basenames_are_rejected(self):
        (self.root / "one").mkdir()
        (self.root / "two").mkdir()
        a = self._file("one/same.bin", b"a")
        b = self._file("two/same.bin", b"b")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            SyntheticExt4([a, b])

    def test_missing_or_non_regular_file_is_rejected(self):
        with self.assertRaises(OSError):
            SyntheticExt4([str(self.root / "missing.bin")])
        with self.assertRaises(ValueError):
            SyntheticExt4([str(self.root)])

    def test_lost_and_found_is_rejected(self):
        p = self._file("lost+found", b"x")
        with self.assertRaisesRegex(ValueError, "lost\\+found"):
            SyntheticExt4([p])

    def test_root_directory_overflow_is_rejected(self):
        paths = [self._file(f"{i:02d}" + "x" * 253, b"") for i in range(20)]
        with self.assertRaisesRegex(ValueError, "directory"):
            SyntheticExt4(paths)

    def test_label_and_empty_name_are_rejected(self):
        p = self._file("a.bin", b"a")
        with self.assertRaisesRegex(ValueError, "label"):
            SyntheticExt4([p], label="x" * 17)
        with self.assertRaises(ValueError):
            SyntheticExt4([str(self.root) + "/"])

    def test_too_many_files_for_the_volume_raises(self):
        with self.assertRaisesRegex(ValueError, "too many"):
            _choose_ipg(1, 1 << 30)

    def test_size_override_is_aligned_and_large_enough(self):
        p = self._file("a.bin", b"a" * 5000)
        img = SyntheticExt4([p], size=4 << 20)
        self.addCleanup(img.close)
        self.assertEqual(len(img), 4 << 20)
        with self.assertRaisesRegex(ValueError, "4096"):
            SyntheticExt4([p], size=(4 << 20) + 1)
        with self.assertRaisesRegex(ValueError, "small"):
            SyntheticExt4([p], size=4096)

    def test_construction_does_not_read_contents(self):
        p = self._file("a.bin", b"a" * 5000)
        with mock.patch("os.pread",
                        side_effect=AssertionError("pread at startup")):
            img = SyntheticExt4([p])
            self.assertEqual(len(img) % BLOCK_SIZE, 0)
            img.close()

    def test_parse_size_units(self):
        self.assertEqual(parse_size("4096"), 4096)
        self.assertEqual(parse_size("1K"), 1024)
        self.assertEqual(parse_size("2M"), 2 << 20)
        self.assertEqual(parse_size("1G"), 1 << 30)
        self.assertEqual(parse_size("1T"), 1 << 40)
        with self.assertRaises(ValueError):
            parse_size("12Z")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv/bin/python test/test_synthetic_ext4.py -v`
Expected: FAIL/ERROR — `ModuleNotFoundError: No module named 'synthetic_ext4'`.

- [ ] **Step 3: Implement collection, geometry, and sizing in `software/synthetic_ext4.py`**

Use `os.fspath`, `os.stat`/`os.open` + `os.fstat`, `os.path.basename`, `stat.S_ISREG`, `stat.S_IMODE`, `hashlib.md5`, `struct`, `math.ceil`. Keep a `_Source` record (`path`, `name`, `size`, `mode`, `mtime`, `fd`).

Geometry:

1. `data_blocks = sum(ceil(size / 4096))`.
2. `sparse_super_count(groups)` = number of `g in range(groups)` with `g in (0, 1)` or `g` a power of 3, 5, or 7.
3. For a candidate `blocks`:
   - `groups = ceil(blocks / 32768)`.
   - `ipg = _choose_ipg(groups, file_count)`: start at 16 and double while `(ipg - 10) + (groups - 1) * ipg < file_count`; cap at 32768 and raise `ValueError("too many files for the volume")` when even that cannot hold the files.
   - `itable_blocks = ipg // 16` (ipg is a multiple of 16).
   - `gdt_blocks = ceil(groups * 32 / 4096)`.
   - Metadata blocks = `1 + gdt_blocks + 2 + itable_blocks` for group 0, `(groups - 1) * (2 + itable_blocks)` for the rest, `(sparse_super_count(groups) - 1) * (1 + gdt_blocks)` for backups (group 0's primary superblock/GDT are already counted), and `1` root directory block.
   - For each file, `file_blocks = ceil(size / 4096)`; `extents = 0 if file_blocks == 0 else ceil(file_blocks / 32768) + groups`; `leaves = ceil(extents / 340)`; `index_blocks = ceil(leaves / 340)`; add `leaves + index_blocks` to the metadata total.
4. With `size is None`, start `blocks = data_blocks + FREE_SLACK // 4096`, then repeat `layout_for(blocks)` and `needed = data_blocks + metadata + FREE_SLACK // 4096` until `blocks == needed` (bounded 16 iterations; take the max if it oscillates).
5. With `size`, `blocks = size // 4096`; require `blocks * 4096 == size`, `blocks <= 0xFFFFFFFF`, and `blocks >= data_blocks + metadata`; otherwise `ValueError` ("size must be a multiple of 4096", "volume exceeds 2^32 blocks", "size is too small for these files").
6. Store `_blocks`, `_groups`, `_ipg`, `_gdt_blocks`, `_sources`, `_label`, `_uuid`, `_max_mtime`, `_meta = {}`, `_runs = []`.
7. UUID: `hashlib.md5(b"".join(name.encode() + b"\0" + struct.pack("<Q", size) + b"\0" for each file)).digest()`.
8. Label: keep `_label` as the given `str`; encode a temporary UTF-8 copy and reject it if longer than 16 bytes. When writing the superblock, place that encoded label in `s_volume_name` and zero-pad to 16 bytes.
9. Validate the root directory before sizing: `12 + 12 + sum((8 + len(name.encode()) + 3) & ~3)` must be ≤ 4096; otherwise raise `ValueError("root directory does not fit one block")`.
10. `__len__ = self._blocks * 4096`; `close()` closes every source fd and is idempotent.
11. `parse_size`: optional single suffix `K/M/G/T` (binary), integer part; reject non-positive/invalid.

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python test/test_synthetic_ext4.py -v`
Expected: PASS (10 tests).

- [ ] **Step 5: Commit**

```bash
git add software/synthetic_ext4.py test/test_synthetic_ext4.py
git commit -m "synthetic-ext4: collect sources and size the volume"
```

## Task 2: Valid ext4 metadata skeleton and read path

This task makes a mountable volume whose files are **temporarily zero-length placeholders** (data placement is Task 3). Do not read source contents.

**Files:**
- Modify: `software/synthetic_ext4.py`
- Modify: `test/test_synthetic_ext4.py`

**Interfaces:**
- Produces: `SyntheticExt4.__getitem__(s)` (slices with `step == 1`, ints; `IndexError` for out-of-range ints; slices clamp like `bytes`) and `read_into(out, n, start, nbytes) -> None` (writes at `out[n:n+nbytes]`; `IndexError` if the image range is out of bounds; `ValueError` if `out` is too short). `_meta: dict[int, bytes]`, `_runs: list[tuple[int, int, int, int]]` (`first_block`, `end_block`, `source_index`, `source_block_offset`) are used by later tasks and tests.
- Task 3 replaces the zero-size placeholder with real sizes and extents.

- [ ] **Step 1: Write the failing tests**

```python
import shutil
import struct
import subprocess

E2FSCK = shutil.which("e2fsck") or "/usr/sbin/e2fsck"
DEBUGFS = shutil.which("debugfs") or "/usr/sbin/debugfs"
DUMPE2FS = shutil.which("dumpe2fs") or "/usr/sbin/dumpe2fs"


def _write_full(img, path):
    with open(path, "wb") as f:
        chunk = bytearray(1 << 20)
        for off in range(0, len(img), len(chunk)):
            n = min(len(chunk), len(img) - off)
            out = memoryview(chunk)[:n]
            img.read_into(out, 0, off, n)
            f.write(out)


def _debugfs(path, command):
    proc = subprocess.run([DEBUGFS, "-R", command, path],
                          capture_output=True, check=True)
    banner, _, rest = proc.stdout.partition(b"\n")
    return rest if banner.startswith(b"debugfs ") else proc.stdout


class _SyntheticTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.img_path = str(self.root / "fs.img")

    def _file(self, name, data):
        p = self.root / name
        p.write_bytes(data)
        return str(p)


class TestSyntheticMetadata(_SyntheticTest):
    def _empty_files(self):
        a = self.root / "hello.txt"; a.write_bytes(b"")
        b = self.root / "run.sh"; b.write_bytes(b"")
        os.chmod(b, 0o755)
        return [str(a), str(b)]

    def test_superblock_geometry_and_features(self):
        img = SyntheticExt4(self._empty_files())
        self.addCleanup(img.close)
        _write_full(img, self.img_path)
        sb = open(self.img_path, "rb").read(2048)[1024:]
        u16 = lambda o: struct.unpack_from("<H", sb, o)[0]
        u32 = lambda o: struct.unpack_from("<I", sb, o)[0]
        self.assertEqual(u16(0x38), 0xEF53)
        self.assertEqual(u32(0x18), 2)
        self.assertEqual(u32(0x20), 32768)
        self.assertEqual(u32(0x28), 16)
        self.assertEqual(u16(0x58), 256)
        self.assertEqual(u32(0x54), 11)
        self.assertEqual(u32(0x60), 0x42)
        self.assertEqual(u32(0x64), 0x43)
        self.assertEqual(u32(0x04), len(img) // 4096)
        self.assertEqual(u16(0x3A), 1)

    def test_e2fsck_accepts_the_volume(self):
        if not os.path.exists(E2FSCK):
            self.skipTest("e2fsck not installed")
        img = SyntheticExt4(self._empty_files())
        self.addCleanup(img.close)
        _write_full(img, self.img_path)
        subprocess.run([E2FSCK, "-fn", self.img_path], check=True)

    def test_debugfs_lists_names_modes_and_sizes(self):
        if not os.path.exists(DEBUGFS):
            self.skipTest("debugfs not installed")
        img = SyntheticExt4(self._empty_files())
        self.addCleanup(img.close)
        _write_full(img, self.img_path)
        out = _debugfs(self.img_path, "ls -l /").decode()
        self.assertIn("hello.txt", out)
        self.assertIn("run.sh", out)
        self.assertIn("100644", out)
        self.assertIn("100755", out)

    def test_dumpe2fs_reports_the_same_geometry(self):
        if not os.path.exists(DUMPE2FS):
            self.skipTest("dumpe2fs not installed")
        img = SyntheticExt4(self._empty_files())
        self.addCleanup(img.close)
        _write_full(img, self.img_path)
        out = subprocess.run([DUMPE2FS, "-h", self.img_path],
                             capture_output=True, check=True).stdout.decode()
        self.assertRegex(out, rf"Block count:\s+{len(img) // 4096}\b")
        self.assertIn("Filesystem features:", out)
        self.assertRegex(out, r"\bextent\b")
        self.assertIn("large_file", out)

    def test_boot_area_is_zero_and_superblock_is_in_block_zero(self):
        img = SyntheticExt4(self._empty_files())
        self.addCleanup(img.close)
        self.assertEqual(img[0:1024], bytes(1024))
        root = img._meta[0]  # block 0 also holds the superblock
        self.assertEqual(struct.unpack_from("<H", root, 1024 + 0x38)[0], 0xEF53)

    def test_free_block_reads_zero(self):
        img = SyntheticExt4(self._empty_files())
        self.addCleanup(img.close)
        gdt = img._meta[1]
        bb = struct.unpack_from("<I", gdt, 0x00)[0]
        bitmap = img._meta[bb]
        free = next(i for i in range(32768)
                    if not (bitmap[i // 8] & (1 << (i % 8))))
        self.assertEqual(img[free * 4096:(free + 1) * 4096], bytes(4096))

    def test_slice_and_read_into_agree(self):
        img = SyntheticExt4(self._empty_files())
        self.addCleanup(img.close)
        self.assertEqual(img[1024:1030], img._meta[0][1024:1030])
        buf = bytearray(6)
        img.read_into(buf, 0, 1024, 6)
        self.assertEqual(bytes(buf), img[1024:1030])
        self.assertEqual(img[len(img):], b"")
        with self.assertRaises(ValueError):
            img[::2]
        with self.assertRaises(IndexError):
            img[len(img)]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv/bin/python test/test_synthetic_ext4.py TestSyntheticMetadata -v`
Expected: FAIL/ERROR — `__getitem__`/`read_into` absent, `_meta` empty.

- [ ] **Step 3: Implement `_build_metadata`, `read_into`, and `__getitem__`**

1. Allocate per-group metadata blocks:
   - Group 0: block 0 = 4096 zero bytes with the superblock copied at offset 1024; GDT at blocks `1 .. 1+gdt_blocks-1`; block bitmap at `1+gdt_blocks`; inode bitmap next; inode table next (`ipg//16` blocks).
   - Other groups: if sparse-super, super at group start, GDT after; then block bitmap, inode bitmap, inode table. Otherwise bitmaps/table start at the group start.
   - Create zeroed 4096-byte blocks in `_meta`; mark the corresponding bits in each group's block bitmap.
2. Inodes: fill all inode-table blocks as zeros, then write inode 2 (root) and inodes `11..10+file_count`, crossing groups by `group = (ino - 1) // ipg`, `index = (ino - 1) % ipg`. **For this task set every file's `i_size_lo/high = 0`, `i_blocks = 0`, and an empty extent header** (`entries=0, max=4, depth=0`); Task 3 changes this.
3. Root inode: mode `0o40755`, size 4096, links 2, `i_blocks = 8`, `i_flags = 0x80000`, depth-0 extent `(logical 0, physical root_block, length 1)`; times = `_max_mtime`; extra_isize 32.
4. Root directory block: `.` (inode 2) and `..` (inode 2), then one `file_type=1` entry per source name; compute `rec_len`; stretch the last entry to 4096. Mark the root block used.
5. Build the block bitmap and inode bitmap (bits for inodes 1–10 used; inode bits at or beyond `ipg` in a group stay zero because they are not inodes). For the final group, mark block bits from `blocks - group * 32768` through 32767 used so no free bit points past the volume. Then fill every group descriptor's pointers, free block count, free inode count, used-dirs count (group 0 = 1), and `itable_unused=0`.
6. Fill the superblock fields from the table, copy it (with `s_block_group_nr`) into every sparse-super group, and copy the primary GDT bytes after each backup superblock. `s_free_blocks_count`/`s_free_inodes_count` must match the bitmaps.
7. `_meta[0]` includes the 1024-byte zero boot area + superblock; all metadata blocks are exactly 4096 bytes.
8. `read_into`: validate range; for each 4 KiB block use `_meta.get(block, _ZERO_BLOCK)`; copy the requested slice into `out[n:n+nbytes]`. `_runs` is empty in this task.
9. `__getitem__`: support int and slice (`step != 1` raises `ValueError`); slices use `slice.indices(len(self))` and clamp; use `read_into` for byte assembly.

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python test/test_synthetic_ext4.py TestSyntheticMetadata -v`
Expected: PASS (7 tests), including `e2fsck -fn` exit 0.

- [ ] **Step 5: Commit**

```bash
git add software/synthetic_ext4.py test/test_synthetic_ext4.py
git commit -m "synthetic-ext4: write valid ext4 metadata and read path"
```

## Task 3: File data placement, depth-0 extents, and serving

This task handles files that fit in group 0 and need at most one extent. Multi-group placement and depth-1 trees are Task 4.

**Files:**
- Modify: `software/synthetic_ext4.py`
- Modify: `test/test_synthetic_ext4.py`

**Interfaces:**
- Produces: non-zero `_runs`, real `i_size_lo`/`i_size_high`, `i_blocks`, and depth-0 extents for ordinary files. `read_into` resolves runs with `bisect` over run start blocks and zero-fills a short final block.

- [ ] **Step 1: Write the failing tests**

```python
class TestSyntheticData(_SyntheticTest):
    def test_e2fsck_and_debugfs_read_content(self):
        a = self._file("hello.txt", b"hello synthesized ext4\n")
        b = self._file("run.sh", b"#!/bin/sh\necho hi\n")
        os.chmod(b, 0o755)
        img = SyntheticExt4([a, b])
        self.addCleanup(img.close)
        _write_full(img, self.img_path)
        subprocess.run([E2FSCK, "-fn", self.img_path], check=True)
        self.assertEqual(_debugfs(self.img_path, "cat hello.txt"),
                         b"hello synthesized ext4\n")
        out = _debugfs(self.img_path, "ls -l /").decode()
        self.assertIn("100755", out)

    def test_short_final_block_is_zero_padded(self):
        data = bytes(range(256)) * 19 + b"tail"   # 4868 bytes, not a block
        p = self._file("short.bin", data)
        img = SyntheticExt4([p])
        self.addCleanup(img.close)
        _write_full(img, self.img_path)
        blocks = [int(x) for x in _debugfs(self.img_path, "blocks short.bin").split()]
        block = img[blocks[-1] * 4096:(blocks[-1] + 1) * 4096]
        self.assertEqual(block[:len(data) % 4096], data[-(len(data) % 4096):])
        self.assertEqual(block[len(data) % 4096:], bytes(4096 - len(data) % 4096))

    def test_unaligned_reads_across_blocks(self):
        data = bytes((i * 7) & 0xFF for i in range(9000))
        p = self._file("x.bin", data)
        img = SyntheticExt4([p])
        self.addCleanup(img.close)
        _write_full(img, self.img_path)
        first = int(_debugfs(self.img_path, "blocks x.bin").split()[0])
        base = first * 4096
        self.assertEqual(img[base + 1:base + 5001], data[1:5001])
        self.assertEqual(img[base + 4090:base + 4106], data[4090:4106])
        buf = bytearray(100)
        img.read_into(buf, 0, base + 10, 100)
        self.assertEqual(bytes(buf), data[10:110])

    def test_source_truncated_after_build_reads_zero(self):
        p = self._file("gone.bin", b"x" * 8192)
        img = SyntheticExt4([p])
        self.addCleanup(img.close)
        _write_full(img, self.img_path)
        block = int(_debugfs(self.img_path, "blocks gone.bin").split()[0])
        os.truncate(p, 0)
        self.assertEqual(img[block * 4096:(block + 1) * 4096], bytes(4096))

    def test_zero_length_file(self):
        p = self._file("empty", b"")
        img = SyntheticExt4([p])
        self.addCleanup(img.close)
        _write_full(img, self.img_path)
        subprocess.run([E2FSCK, "-fn", self.img_path], check=True)

    def test_read_only_loop_mount(self):
        if os.geteuid() != 0:
            self.skipTest("loop mount requires root")
        p = self._file("hello.txt", b"hello from a loop mount\n")
        img = SyntheticExt4([p])
        self.addCleanup(img.close)
        _write_full(img, self.img_path)
        mnt = self.root / "mnt"
        mnt.mkdir()
        try:
            subprocess.run(["mount", "-o", "loop,ro", self.img_path, str(mnt)],
                           check=True)
        except (FileNotFoundError, subprocess.CalledProcessError):
            self.skipTest("loop mount unavailable")
        self.addCleanup(lambda: subprocess.run(["umount", str(mnt)], check=False))
        self.assertEqual((mnt / "hello.txt").read_bytes(),
                         b"hello from a loop mount\n")

    def test_255_byte_name_round_trips(self):
        name = "n" * 255
        p = self._file(name, b"long name")
        img = SyntheticExt4([p])
        self.addCleanup(img.close)
        _write_full(img, self.img_path)
        subprocess.run([E2FSCK, "-fn", self.img_path], check=True)
        self.assertIn(name, _debugfs(self.img_path, "ls /").decode())

    def test_two_builds_are_byte_identical(self):
        p = self._file("same.bin", b"same" * 1000)
        a = SyntheticExt4([p]); b = SyntheticExt4([p])
        self.addCleanup(a.close); self.addCleanup(b.close)
        self.assertEqual(bytes(a[:]), bytes(b[:]))
        self.assertEqual(len(a), len(b))
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv/bin/python test/test_synthetic_ext4.py TestSyntheticData -v`
Expected: FAIL — files are zero-length or content reads return zeros.

- [ ] **Step 3: Implement data placement and depth-0 extents**

1. Compute group 0's free ranges after metadata and the root block. Sort/merge them. If the data blocks do not all fit, raise `ValueError("data does not fit group 0; multi-group placement lands in Task 4")` (Task 4 removes this).
2. For each source in list order, allocate its `ceil(size/4096)` blocks from the current free range (contiguous); append each run to `_runs` as `(first_block, end_block, source_index, source_block_offset)`; mark the block bitmap used. A file with size 0 gets no run. Keep `_runs` sorted by `first_block` for the lookup.
3. Write each file inode: mode, uid/gid 0, size low/high, links 1, mtime, `i_flags=0x80000`, `i_blocks = data_blocks * 8` (no leaves yet), `i_extra_isize=32`. Extent header depth 0, one entry if data exists: logical 0, length = data_blocks (≤32768 in this task), physical first block. Zero data blocks are not stored in `_meta`; `_runs` serves them.
4. Update block/inode bitmaps, per-group free counts, `s_free_blocks_count`, and `s_free_inodes_count` after placement.
5. `read_into`: binary search `_runs` by first block (use `bisect_right` over a cached tuple of starts); when a block falls in a run, `os.pread(fd, min(4096, size - source_off), source_off)`, zero-pad a short read, and copy the needed slice; otherwise use `_meta` or zeros.
6. Remove the Task 2 "placeholder" behavior; inodes now use real source sizes.

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python test/test_synthetic_ext4.py TestSyntheticData -v`
Expected: PASS (8 tests), including content round-trips and `e2fsck`.

- [ ] **Step 5: Commit**

```bash
git add software/synthetic_ext4.py test/test_synthetic_ext4.py
git commit -m "synthetic-ext4: place file data and serve it from source files"
```

## Task 4: Multi-group placement, large files, and backups

**Files:**
- Modify: `software/synthetic_ext4.py`
- Modify: `test/test_synthetic_ext4.py`

**Interfaces:**
- Produces: data placement across all groups, extent trees of depth 0/1/2, `large_file` sizes, backup superblocks/GDTs, and `SyntheticExt4` supporting the 35 GB workload. Test helpers `_inode_bytes(img, ino)`, `_extents(img, ino)`, `_read_inode_range(img, ino, offset, n)`, and `_write_metadata(img, path)` live in the test file and may read `img._meta`.

- [ ] **Step 1: Write the failing tests**

```python
def _inode_bytes(img, ino):
    ipg = struct.unpack_from("<I", img._meta[0], 1024 + 0x28)[0]
    g, i = (ino - 1) // ipg, (ino - 1) % ipg
    desc = g * 32
    gdt = img._meta[1 + desc // 4096]
    it = struct.unpack_from("<I", gdt, desc % 4096 + 0x08)[0]
    return img._meta[it + i * 256 // 4096][(i * 256) % 4096:(i * 256) % 4096 + 256]


def _extents(img, ino):
    """Return [(logical, physical, length)] by walking the inode extent tree."""
    inode = _inode_bytes(img, ino)
    root = inode[0x28:0x28 + 60]
    out = []

    def walk(buf, depth):
        magic, entries, _max, stored_depth = struct.unpack_from("<HHHH", buf, 0)
        assert magic == 0xF30A and stored_depth == depth
        for i in range(entries):
            off = 12 + i * 12
            if depth == 0:
                logical, length, hi, lo = struct.unpack_from("<IHHI", buf, off)
                actual = length if length <= 32768 else length - 32768
                out.append((logical, (hi << 32) | lo, actual))
            else:
                _logical, leaf_lo, leaf_hi = struct.unpack_from("<IIH", buf, off)
                walk(img._meta[(leaf_hi << 32) | leaf_lo], depth - 1)

    walk(root, struct.unpack_from("<H", root, 6)[0])
    return out


def _read_inode_range(img, ino, offset, n):
    """Map a byte range through _extents and return bytes read via img."""
    end = offset + n
    out = bytearray()
    for logical, physical, length in _extents(img, ino):
        start = logical * 4096
        stop = start + length * 4096
        take_start = max(offset, start)
        take_end = min(end, stop)
        if take_start < take_end:
            src = physical * 4096 + (take_start - start)
            out += img[src:src + (take_end - take_start)]
    if len(out) != n:
        raise AssertionError(f"extent map covered {len(out)} of {n} bytes")
    return bytes(out)


def _write_metadata(img, path):
    """Create a sparse file of len(img) and write only img._meta blocks."""
    with open(path, "wb") as f:
        f.truncate(len(img))
        for block, data in img._meta.items():
            f.seek(block * 4096)
            f.write(data)


class TestSyntheticMultiGroup(_SyntheticTest):
    def test_multi_group_file_spans_metadata_gap(self):
        p = self.root / "big.bin"
        with open(p, "wb") as f:
            f.truncate(140 << 20)
            for off in (1 << 20, 130 << 20, (140 << 20) - 64):
                f.seek(off); f.write(b"MARK" + off.to_bytes(8, "little"))
        img = SyntheticExt4([str(p)])
        self.addCleanup(img.close)
        ex = _extents(img, 11)
        self.assertGreaterEqual(len(ex), 2)
        self.assertEqual(sum(length for _, _, length in ex),
                         (140 << 20) // 4096)
        edge = (ex[0][0] + ex[0][2]) * 4096
        with open(p, "r+b") as f:
            f.seek(edge - 8)
            f.write(b"EDGE")
            f.seek(edge)
            f.write(b"NEXT")
        _write_metadata(img, self.img_path)
        subprocess.run([E2FSCK, "-fn", self.img_path], check=True)
        self.assertEqual(_read_inode_range(img, 11, edge - 8, 16), b"EDGENEXT")
        self.assertEqual(_read_inode_range(img, 11, 130 << 20, 12),
                         b"MARK" + (130 << 20).to_bytes(8, "little"))

    def test_backup_super_and_gdt_in_sparse_groups(self):
        p = self.root / "big.bin"
        with open(p, "wb") as f:
            f.truncate(1 << 30)
        img = SyntheticExt4([str(p)])
        self.addCleanup(img.close)
        for group in (1, 3, 5, 7):
            start = group * 32768
            sb = img._meta[start]
            self.assertEqual(struct.unpack_from("<H", sb, 0x38)[0], 0xEF53)
            self.assertEqual(struct.unpack_from("<H", sb, 0x5A)[0], group)
            gdt = img._meta[start + 1]
            self.assertEqual(gdt, img._meta[1])

    def test_4gib_file_has_large_file_and_depth_one_extents(self):
        size = (4 << 30) + (5 << 20)
        p = self.root / "huge.bin"
        with open(p, "wb") as f:
            f.truncate(size)
            for off in (0, 2 << 30, size - 128):
                f.seek(off); f.write(b"MARK" + off.to_bytes(8, "little"))
        img = SyntheticExt4([str(p)])
        self.addCleanup(img.close)
        inode = _inode_bytes(img, 11)
        self.assertEqual(struct.unpack_from("<I", inode, 0x6C)[0], 1)
        self.assertEqual(struct.unpack_from("<H", inode, 0x28 + 6)[0], 1)  # depth
        ex = _extents(img, 11)
        self.assertGreater(len(ex), 4)
        self.assertGreater(struct.unpack_from("<I", inode, 0x1C)[0],
                           (size // 4096) * 8)      # leaf block counted
        _write_metadata(img, self.img_path)
        subprocess.run([E2FSCK, "-fn", self.img_path], check=True)
        self.assertEqual(_read_inode_range(img, 11, 2 << 30, 12),
                         b"MARK" + (2 << 30).to_bytes(8, "little"))

    def test_35gb_workload_builds_without_reading_data(self):
        big = self.root / "installer.zip"
        with open(big, "wb") as f:
            f.truncate(35 << 30)
        variants = []
        for i in range(4):
            p = self.root / f"variant{i}.img"
            with open(p, "wb") as f:
                f.truncate(10 << 20)
            variants.append(str(p))
        with mock.patch("os.pread",
                        side_effect=AssertionError("read at build")):
            img = SyntheticExt4([str(big)] + variants)
            self.assertEqual(img.file_count, 5)
            self.assertEqual(img.data_bytes, (35 << 30) + 4 * (10 << 20))
            self.assertGreater(len(img) // (4096 * 32768), 250)
            img.close()

    def test_multi_group_build_is_deterministic(self):
        p = self.root / "big.bin"
        with open(p, "wb") as f:
            f.truncate(140 << 20)
        a = SyntheticExt4([str(p)]); b = SyntheticExt4([str(p)])
        self.addCleanup(a.close); self.addCleanup(b.close)
        self.assertEqual(a._meta, b._meta)
        self.assertEqual(len(a), len(b))
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv/bin/python test/test_synthetic_ext4.py TestSyntheticMultiGroup -v`
Expected: FAIL — data does not fit group 0 / missing depth-1 tree / missing backups.

- [ ] **Step 3: Generalize placement and extent trees**

1. Remove the group-0-only guard. Build one free-range list per group from the metadata/root ranges; consume groups in order. Each contiguous run within a group is one extent and one `_runs` entry. Do not iterate per data block; operate on ranges.
2. Split any extent longer than 32768 blocks. Build each file's extent list `(logical_block, physical_block, length)`.
3. Extent reserve: before placing data, compute an upper bound of extents per non-empty file = `ceil(file_blocks/32768) + groups`; leaves = `ceil(extents/340)`; index blocks = `ceil(leaves/340)`. Reserve that many blocks in group 0's free area (mark used) so a full 35 GB file cannot consume the leaf space. After building each tree, free the unused reserved blocks and update the bitmap/counts.
4. Write depth 0 when ≤4 extents. For more, allocate a 4 KiB leaf (header `depth=0`, `max=340`, extents), and set the inode header `depth=1`, entries = number of leaves, `max=4`, index entries `(first logical, leaf block)`. If >4 leaves, allocate index blocks (`depth=1`, `max=340`, leaf pointers) and set the inode `depth=2`; >4 index blocks raises `ValueError("extent tree too deep")`. Split leaves/index entries at 340.
5. `i_blocks = (data_blocks + allocated_leaf_blocks + allocated_index_blocks) * 8`. Compute `i_size_high = size >> 32`; `i_size_lo = size & 0xFFFFFFFF`.
6. Backups: for every sparse-super group, copy the final primary superblock with `s_block_group_nr = group` to the group's first block and copy the primary GDT blocks after it; mark used.
7. Fill group free counts and superblock free counts after all allocation and after freeing unused extent reserves.
8. Keep `read_into` run lookup correct across groups and across metadata gaps. Zero-fill a short `pread`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python test/test_synthetic_ext4.py -v`
Expected: PASS — all Task 1–4 tests, including the 4 GiB and 35 GB cases.

- [ ] **Step 5: Commit**

```bash
git add software/synthetic_ext4.py test/test_synthetic_ext4.py
git commit -m "synthetic-ext4: multi-group placement, large files, extent trees"
```

## Task 5: Server payload path and status line

**Files:**
- Modify: `software/nvme_ft601_server.py` (`DiskImage`, `_put_payload`, `serve`, `main` cleanup)
- Modify: `test/test_nvme_ft601_proto.py`

**Interfaces:**
- Produces: `DiskImage.kind = "mapped"`; `_put_payload` accepts any image with `read_into`; `serve` prints `synthetic: N files, M bytes`; `main` closes any image with `close()`. Task 6 uses these.

- [ ] **Step 1: Write the failing tests**

Add to `test/test_nvme_ft601_proto.py`. Add `import contextlib`, `import io`, and `import tempfile` to the test module's imports, and add `_put_payload` and `serve` to its existing `from nvme_ft601_server import (...)` list.

```python
class _SyntheticLike:
    kind = "synthetic"
    file_count = 1
    data_bytes = 4096
    def __init__(self):
        self.data = bytes(range(256)) * 16
        self.closed = False
    def __len__(self):
        return 4096
    def __getitem__(self, s):
        return self.data[s]
    def read_into(self, out, n, start, nbytes):
        out[n:n + nbytes] = self.data[start:start + nbytes]
    def close(self):
        self.closed = True


class SyntheticServerTests(unittest.TestCase):
    def test_disk_image_kind_is_mapped(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "disk.img")
            open(p, "wb").write(bytes(4096))
            image = open_image(p)
            self.addCleanup(image.close)
            self.assertEqual(image.kind, "mapped")

    def test_serve_banner_is_mapped_for_a_real_image(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "disk.img")
            open(p, "wb").write(bytes(4096))
            image = open_image(p)
            stop = threading.Event(); stop.set()
            out = io.StringIO()
            with mock.patch("nvme_ft601_server._offer_hello", return_value=True), \
                    contextlib.redirect_stdout(out):
                serve(_QuietDevice(), image, stop=stop)
            image.close()
        self.assertIn("(4096 bytes, mapped)", out.getvalue())

    def test_serve_banner_reports_synthetic_counts(self):
        image = _SyntheticLike()
        stop = threading.Event(); stop.set()
        out = io.StringIO()
        with mock.patch("nvme_ft601_server._offer_hello", return_value=True), \
                contextlib.redirect_stdout(out):
            serve(_QuietDevice(), image, stop=stop)
        self.assertIn("(4096 bytes, synthetic: 1 files, 4096 bytes)",
                      out.getvalue())

    def test_put_payload_uses_read_into(self):
        image = _SyntheticLike()
        out = bytearray(4096)
        _put_payload(out, 0, image, 0, 4096)
        self.assertEqual(bytes(out), image.data)

    def test_hello_reports_the_synthetic_block_count(self):
        image = _SyntheticLike()
        dev = _ReloadDevice()
        stop = threading.Event(); stop.set()
        with mock.patch("nvme_ft601_server._offer_hello", return_value=True), \
                contextlib.redirect_stdout(io.StringIO()):
            serve(dev, image, stop=stop)
        header = struct.unpack_from("<IIII", swap_words(dev.written[0]))
        self.assertEqual(header, (MAGIC, OP_HELLO, 8, BLOCK))

    def test_pack_replies_synthetic_matches_bytes(self):
        image = _SyntheticLike()
        out = bytearray(HEADER.size + 512)
        n = pack_replies(out, 0, image, [(0, 1)])
        self.assertEqual(bytes(out[:n]),
                         HEADER.pack(MAGIC, OP_DATA, 0, 1) + image.data[:512])
```

Import `_put_payload` and `serve` in the test's import block.

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv/bin/python test/test_nvme_ft601_proto.py SyntheticServerTests -v`
Expected: FAIL — no `kind`, no `read_into` branch, banner says `resident`.

- [ ] **Step 3: Implement the server changes**

1. `DiskImage` class attribute `kind = "mapped"`.
2. `_put_payload`: keep the `DiskImage` branch; change the `else` that currently treats the image as a bytes-like object to `elif hasattr(image, "read_into")` and call `image.read_into(out, n, start, nbytes)`; the final `else` remains the plain `bytes` path. Keep the existing memoryview path for mapped images.
3. `serve`:
   ```python
   where = getattr(image, "kind", "resident")
   note = ""
   if where == "synthetic":
       note = f", synthetic: {image.file_count} files, {image.data_bytes} bytes"
   elif isinstance(image, DiskImage) and image.file_size != len(image):
       note = f", file is {image.file_size} bytes"
   print(f"serving {nblocks} blocks ({len(image)} bytes, {where}{note})", flush=True)
   ```
4. `main` finally: replace `if isinstance(image, DiskImage): image.close()` with a `close = getattr(image, "close", None)` check.
5. Keep `DiskServer` image behavior unchanged; follow-up (2026-12-14): add
   the synthetic `files`, `files_from`, `size`, and `label` options to
   `DiskServer` as well.

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python test/test_nvme_ft601_proto.py SyntheticServerTests -v`
Expected: PASS (6 tests).

- [ ] **Step 5: Commit**

```bash
git add software/nvme_ft601_server.py test/test_nvme_ft601_proto.py
git commit -m "nvme-ft601: serve synthetic images and report their status"
```

## Task 6: CLI, documentation, and full-suite verification

**Files:**
- Modify: `software/nvme_ft601_server.py` (`main`)
- Modify: `test/test_nvme_ft601_proto.py`
- Modify: `NVME_SOC.md` (lines describing the server/mode)

**Interfaces:**
- Consumes: `SyntheticExt4`, `parse_size` (Task 1/4), `serve` (Task 5).
- Produces: `--files`, `--files-from`, `--size`, `--label`; synthetic image construction and cleanup in `main`.

- [ ] **Step 1: Write the failing tests**

Add `from synthetic_ext4 import SyntheticExt4` to the test module's imports (after the server import block), then add:

```python
class SyntheticCliTests(unittest.TestCase):
    def _run_main(self, argv, serve_side_effect=KeyboardInterrupt):
        with mock.patch.object(sys, "argv", argv), \
                mock.patch("nvme_ft601_server.open_ft601",
                           return_value=_QuietDevice()), \
                mock.patch("nvme_ft601_server.serve",
                           side_effect=serve_side_effect) as serve:
            main()
        return serve

    def test_files_build_a_synthetic_image_and_close_it(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.bin")
            open(p, "wb").write(b"a" * 10)
            closed = []
            original = SyntheticExt4.close
            def close(self):
                closed.append(self); original(self)
            with mock.patch.object(SyntheticExt4, "close", close):
                serve = self._run_main(["nvme_ft601_server.py", "--files", p])
        image = serve.call_args.args[1]
        self.assertEqual(image.kind, "synthetic")
        self.assertEqual(image.file_count, 1)
        self.assertEqual(len(closed), 1)

    def test_files_from_combines_comments_and_blank_lines(self):
        with tempfile.TemporaryDirectory() as d:
            a = os.path.join(d, "a.bin"); open(a, "wb").write(b"a")
            b = os.path.join(d, "b.bin"); open(b, "wb").write(b"b")
            listing = os.path.join(d, "files.txt")
            open(listing, "w").write(f"# install set\n\n{a}\n{b}\n")
            serve = self._run_main(
                ["nvme_ft601_server.py", "--files-from", listing])
        self.assertEqual(serve.call_args.args[1].file_count, 2)

    def test_positional_image_still_works(self):
        image = _QuietImage()
        with mock.patch("nvme_ft601_server.open_image", return_value=image) as oi:
            serve = self._run_main(["nvme_ft601_server.py", "disk.img"])
        oi.assert_called_once_with("disk.img")
        self.assertEqual(serve.call_args.args[1], image)

    def test_load_and_files_are_rejected(self):
        with self.assertRaises(SystemExit):
            self._run_main(["nvme_ft601_server.py", "--load", "--files", "x"])

    def test_image_and_files_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit):
            self._run_main(["nvme_ft601_server.py", "disk.img", "--files", "x"])

    def test_no_image_and_no_files_is_an_error(self):
        with self.assertRaises(SystemExit):
            self._run_main(["nvme_ft601_server.py"])

    def test_missing_file_fails_before_opening_the_device(self):
        with mock.patch.object(sys, "argv",
                               ["nvme_ft601_server.py", "--files", "/no/such"]), \
                mock.patch("nvme_ft601_server.open_ft601") as of:
            with self.assertRaises(SystemExit):
                main()
        of.assert_not_called()

    def test_size_and_label_are_passed_through(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.bin"); open(p, "wb").write(b"a")
            serve = self._run_main(
                ["nvme_ft601_server.py", "--files", p,
                 "--size", "8M", "--label", "INSTALLER"])
        self.assertEqual(len(serve.call_args.args[1]), 8 << 20)
        self.assertEqual(serve.call_args.args[1]._label, "INSTALLER")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv/bin/python test/test_nvme_ft601_proto.py SyntheticCliTests -v`
Expected: FAIL — unrecognized `--files`, shutdown error.

- [ ] **Step 3: Implement the CLI**

1. Add `_size_arg(text)` wrapping `parse_size` in `argparse.ArgumentTypeError`, and `_read_files_from(path)` reading UTF-8, stripping, skipping blank lines and lines starting with `#`.
2. Add arguments: `--files` (`nargs="+"`, metavar `PATH`), `--files-from` (metavar `LIST`), `--size` (`type=_size_arg`, metavar `BYTES`), `--label` (default `""`).
3. In `main`, after the existing `--probe`/`--reload` early returns:
   - If no `--files`/`--files-from` and no positional image, `parser.error("the following arguments are required: image")` as today. If `--size`/`--label` are given without a files option, reject them.
   - If `args.files or args.files_from`: reject `args.image` ("image and --files are mutually exclusive") and `args.load` ("--load cannot be used with --files"); in one `try` block build `paths = list(args.files or [])`, `paths += _read_files_from(args.files_from)` when `args.files_from` is set, and `image = SyntheticExt4(paths, size=args.size, label=args.label)`; catch `(OSError, ValueError) as exc: parser.error(str(exc))`.
   - Else require `args.image` as today and use `load_image`/`open_image`.
4. Keep the reconnect loop and `serve(dev, image, tunnel)` unchanged. `main`'s finally already closes via Task 5.
5. Update `NVME_SOC.md`: at lines 13, 53, 102, 308–309, and 367, say the server serves a mapped image, a resident `--load` image, or a synthetic ext4 built from files. Add a short usage block in the FT601 backend / bring-up section:
   ```bash
   # No image file: synthesize ext4 from the extracted installer set
   venv/bin/python software/nvme_ft601_server.py \
       --files-from installer-files.txt --label INSTALLER
   ```
   Note the `serving ... synthetic: N files, M bytes` line and that the disk remains read-only.

- [ ] **Step 4: Run the focused tests**

Run: `venv/bin/python test/test_nvme_ft601_proto.py SyntheticCliTests -v`
Expected: PASS (8 tests).

Run: `venv/bin/python test/test_nvme_ft601_proto.py`
Expected: PASS — all existing plus new tests.

Run: `venv/bin/python test/test_synthetic_ext4.py`
Expected: PASS — all tasks.

Run: `venv/bin/python test/test_disk_image.py`
Expected: PASS (unchanged FAT12 self-check).

- [ ] **Step 5: Commit**

```bash
git add software/nvme_ft601_server.py test/test_nvme_ft601_proto.py NVME_SOC.md
git commit -m "nvme-ft601: add --files synthetic ext4 mode"
```

## Hardware acceptance (operator, after the branch is green)

1. Start the server against the real installer set:
   `venv/bin/python software/nvme_ft601_server.py --files-from installer-files.txt --label INSTALLER`
   Confirm the banner shows `serving ... synthetic: 5 files, ... bytes`.
2. On the Android host, mount the NVMe namespace read-only as ext4, list the root, and checksum the 35 GB installer zip against the source.
3. Confirm the existing modes still work: `... nvme_ft601_server.py disk.img` prints `mapped`, and `--load disk.img` prints `resident`.
