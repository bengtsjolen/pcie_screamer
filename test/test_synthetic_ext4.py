import os
import shutil
import struct
import subprocess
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


if __name__ == "__main__":
    unittest.main()
