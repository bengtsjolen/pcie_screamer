import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "software"))

import nvme_ft601_server as server  # noqa: E402
from synthetic_ext4 import SyntheticExt4  # noqa: E402


class _CountingMeta(dict):
    def __init__(self, data):
        super().__init__(data)
        self.gets = 0

    def get(self, key, default=None):
        self.gets += 1
        return super().get(key, default)


class TestSyntheticPackFast(unittest.TestCase):
    def _image(self, tmp, data):
        path = os.path.join(tmp, "source.bin")
        with open(path, "wb") as f:
            f.write(data)
        img = SyntheticExt4([path])
        self.addCleanup(img.close)
        return img, path

    def test_pack_replies_synthetic_fast_path_does_not_call_read_into(self):
        data = bytes((i * 7) & 0xff for i in range((1 << 20) + 5000))
        with tempfile.TemporaryDirectory() as tmp:
            img, _ = self._image(tmp, data)
            block = img._run_starts[0]
            lba = block * 4096 // server.BLOCK
            img.read_into = lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("read_into should not be called on fast path")
            )
            out = bytearray(64 * 1024)
            n = server.pack_replies(out, 0, img, [(lba, 8)])
            self.assertEqual(n, server.HEADER.size + 4096)
            self.assertEqual(
                bytes(out[server.HEADER.size:server.HEADER.size + 4096]),
                data[:4096],
            )
            self.assertIsNotNone(img._sources[0].mv)

    def test_pack_replies_data_block_uses_run_hint_before_meta_lookup(self):
        data = bytes((i * 11) & 0xff for i in range((1 << 20) + 5000))
        with tempfile.TemporaryDirectory() as tmp:
            img, _ = self._image(tmp, data)
            block = img._run_starts[0]
            img._run_hint = next(
                i for i, run in enumerate(img._runs)
                if run[0] <= block < run[1]
            )
            meta = _CountingMeta(img._meta)
            img._meta = meta
            lba = block * 4096 // server.BLOCK
            out = bytearray(64 * 1024)
            n = server.pack_replies(out, 0, img, [(lba, 8)])
            self.assertEqual(meta.gets, 0)
            self.assertEqual(n, server.HEADER.size + 4096)
            self.assertEqual(
                bytes(out[server.HEADER.size:server.HEADER.size + 4096]),
                data[:4096],
            )

    def test_pack_replies_synthetic_fast_path_preserves_profile_counts(self):
        data = bytes((i * 5) & 0xff for i in range((1 << 20) + 5000))
        with tempfile.TemporaryDirectory() as tmp:
            img, _ = self._image(tmp, data)
            profile = server.ServeProfile()
            img.set_profiler(profile)
            block = img._run_starts[0]
            lba = block * 4096 // server.BLOCK
            out = bytearray(64 * 1024)
            n = server.pack_replies(out, 0, img, [(lba, 8)])
            self.assertEqual(n, server.HEADER.size + 4096)
            self.assertEqual(profile.data_blocks, 1)
            self.assertEqual(profile.preads, 1)
            self.assertEqual(profile.pread_bytes, 4096)
            self.assertEqual(profile.meta_blocks, 0)
            self.assertEqual(profile.zero_blocks, 0)

    def test_pack_replies_synthetic_fast_path_still_reports_bad_read(self):
        data = bytes((i * 3) & 0xff for i in range((1 << 20) + 5000))
        with tempfile.TemporaryDirectory() as tmp:
            img, _ = self._image(tmp, data)
            out = bytearray(64 * 1024)
            n = server.pack_replies(out, 0, img, [(len(img) // server.BLOCK + 1, 1)])
            self.assertEqual(n, server.HEADER.size)
            self.assertEqual(out[:server.HEADER.size], server.WIRE_HEADER.pack(
                server.MAGIC, server.OP_ERROR, len(img) // server.BLOCK + 1, 1
            ))


if __name__ == "__main__":
    unittest.main()
