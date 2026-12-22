import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "software"))

import synthetic_ext4 as synthetic
import nvme_ft601_server as server


def _make_file(root, name, data):
    path = Path(root) / name
    path.write_bytes(data)
    return path


def _first_data_block(img):
    for first, _end, src_index, src_block_off in img._runs:
        if src_index == 0 and src_block_off == 0:
            return first
    raise AssertionError("file data run not found")


class _Profile:
    def __init__(self):
        self.preads = 0
        self.pread_bytes = 0
        self.data_blocks = 0
        self.meta_blocks = 0
        self.zero_blocks = 0

    def note_pread(self, seconds, nbytes):
        self.preads += 1
        self.pread_bytes += nbytes
        self.data_blocks += 1

    def note_prefetch(self, seconds, nbytes):
        pass

    def note_prefetch_failed(self, seconds, error):
        pass

    def note_meta_block(self):
        self.meta_blocks += 1

    def note_zero_block(self):
        self.zero_blocks += 1


class TestSyntheticMmap(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.size = (2 << 20) + 500
        data = bytes(range(256)) * ((self.size // 256) + 1)
        self.data = data[:self.size]
        self.path = _make_file(self.tmp.name, "large.bin", self.data)
        self.img = synthetic.SyntheticExt4([str(self.path)])
        self.addCleanup(self.img.close)
        self.base = _first_data_block(self.img) * synthetic.BLOCK_SIZE

    def test_large_source_reads_via_mmap_without_pread(self):
        buf = bytearray(synthetic.BLOCK_SIZE)
        with mock.patch.object(
                synthetic.os, "pread",
                side_effect=AssertionError("pread called for mmap file")):
            self.img.read_into(buf, 0, self.base, synthetic.BLOCK_SIZE)
        self.assertEqual(bytes(buf), self.data[:synthetic.BLOCK_SIZE])
        self.assertIsNotNone(self.img._sources[0].mm)
        self.assertIsNotNone(self.img._sources[0].mv)

    def test_mmap_unaligned_cross_block_and_short_tail(self):
        buf = bytearray(5000)
        with mock.patch.object(
                synthetic.os, "pread",
                side_effect=AssertionError("pread called for mmap file")):
            self.img.read_into(buf, 0, self.base + 100, len(buf))
            tail = bytearray(2000)
            tail_start = self.base + self.size - 1000
            self.img.read_into(tail, 0, tail_start, len(tail))
        self.assertEqual(bytes(buf), self.data[100:100 + 5000])
        self.assertEqual(bytes(tail), self.data[-1000:] + bytes(1000))

    def test_mmap_source_closed(self):
        buf = bytearray(synthetic.BLOCK_SIZE)
        self.img.read_into(buf, 0, self.base, synthetic.BLOCK_SIZE)
        source = self.img._sources[0]
        self.assertIsNotNone(source.mm)
        self.assertIsNotNone(source.mv)
        self.img.close()
        self.assertIsNone(source.mm)
        self.assertIsNone(source.mv)
        self.assertIsNone(source.fd)

    def test_disabled_read_does_not_call_timer_for_mmap(self):
        buf = bytearray(synthetic.BLOCK_SIZE)
        with mock.patch.object(
                synthetic.time, "perf_counter",
                side_effect=AssertionError("timer called while disabled")):
            self.img.read_into(buf, 0, self.base, synthetic.BLOCK_SIZE)
        self.assertEqual(bytes(buf), self.data[:synthetic.BLOCK_SIZE])

    def test_profile_counts_mmap_block(self):
        profile = _Profile()
        self.img.set_profiler(profile)
        buf = bytearray(synthetic.BLOCK_SIZE)
        with mock.patch.object(
                synthetic.os, "pread",
                side_effect=AssertionError("pread called for mmap file")):
            self.img.read_into(buf, 0, self.base, synthetic.BLOCK_SIZE)
        self.assertEqual(profile.preads, 1)
        self.assertEqual(profile.pread_bytes, synthetic.BLOCK_SIZE)
        self.assertEqual(profile.data_blocks, 1)
        self.assertEqual(profile.meta_blocks, 0)
        self.assertEqual(profile.zero_blocks, 0)


    def test_multigroup_metadata_blocks_are_full_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sparse.bin"
            with open(path, "wb") as f:
                f.truncate(600 * 1024 * 1024)
            img = synthetic.SyntheticExt4([str(path)])
            try:
                for block, data in img._meta.items():
                    self.assertEqual(len(data), synthetic.BLOCK_SIZE, block)
                short = [b for b, d in img._meta.items()
                         if len(d) != synthetic.BLOCK_SIZE]
                self.assertEqual(short, [])
                if 6 in img._meta:
                    out = bytearray(64 * 1024)
                    lba = 6 * synthetic.BLOCK_SIZE // server.BLOCK
                    n = server.pack_replies(out, 0, img, [(lba, 8)])
                    self.assertEqual(n, server.HEADER.size + synthetic.BLOCK_SIZE)
                    self.assertEqual(
                        bytes(out[server.HEADER.size:
                                  server.HEADER.size + synthetic.BLOCK_SIZE]),
                        img._meta[6],
                    )
            finally:
                img.close()


if __name__ == "__main__":
    unittest.main()
