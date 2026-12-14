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


if __name__ == "__main__":
    unittest.main()
