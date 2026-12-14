import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from bisect import bisect_right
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
        os.chmod(a, 0o644)
        os.chmod(b, 0o755)
        return [str(a), str(b)]

    def test_superblock_geometry_and_features(self):
        img = SyntheticExt4(self._empty_files())
        self.addCleanup(img.close)
        _write_full(img, self.img_path)
        with open(self.img_path, "rb") as f:
            sb = f.read(2048)[1024:]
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
            f.seek(edge - 4)
            f.write(b"EDGE")
            f.seek(edge)
            f.write(b"NEXT")
        _write_metadata(img, self.img_path)
        subprocess.run([E2FSCK, "-fn", self.img_path], check=True)
        self.assertEqual(_read_inode_range(img, 11, edge - 4, 8), b"EDGENEXT")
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

    def test_depth_two_extent_tree(self):
        # One file spanning >1360 groups forces >1360 extents and therefore a
        # depth-2 tree (5+ leaf blocks behind a single index block). The source
        # is sparse and only its metadata is built; e2fsck is skipped for this
        # huge volume.
        size = 200 << 30
        p = self.root / "deep.bin"
        with open(p, "wb") as f:
            f.truncate(size)
            for off in (0, 100 << 30, size - 128):
                f.seek(off); f.write(b"MARK" + off.to_bytes(8, "little"))
        img = SyntheticExt4([str(p)])
        self.addCleanup(img.close)
        inode = _inode_bytes(img, 11)
        self.assertEqual(struct.unpack_from("<H", inode, 0x28 + 6)[0], 2)  # depth
        self.assertEqual(struct.unpack_from("<I", inode, 0x6C)[0], size >> 32)
        ex = _extents(img, 11)
        self.assertGreater(len(ex), 1360)
        self.assertEqual(sum(length for _, _, length in ex), size // 4096)
        self.assertEqual(ex[0][0], 0)
        for a, b in zip(ex, ex[1:]):
            self.assertEqual(a[0] + a[2], b[0])      # contiguous logical map
            self.assertLessEqual(a[1] + a[2], b[1])  # no physical overlap
        self.assertEqual(_read_inode_range(img, 11, 100 << 30, 12),
                         b"MARK" + (100 << 30).to_bytes(8, "little"))
        self.assertEqual(_read_inode_range(img, 11, size - 128, 12),
                         b"MARK" + (size - 128).to_bytes(8, "little"))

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

    def test_extent_reserve_does_not_overlap_data_runs(self):
        sizes = (44_592_807, 44_531_712)   # the re-review counterexample
        paths = []
        for i, n in enumerate(sizes):
            p = self.root / f"reserve{i}.bin"
            with open(p, "wb") as f:
                f.truncate(n * 4096)
            paths.append(str(p))
        img = SyntheticExt4(paths)
        self.addCleanup(img.close)
        starts = img._run_starts
        for block in img._meta:
            i = bisect_right(starts, block) - 1
            if i >= 0:
                first, end, _, _ = img._runs[i]
                self.assertFalse(first <= block < end,
                                 f"metadata block {block} overlaps a data run")


if __name__ == "__main__":
    unittest.main()
