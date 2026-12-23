import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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

    def _sparse_image(self, tmp, size):
        path = os.path.join(tmp, "sparse.bin")
        with open(path, "wb") as f:
            f.truncate(size)
        img = SyntheticExt4([path])
        self.addCleanup(img.close)
        return img

    def test_prefetch_windows_are_sparse_and_monotonic(self):
        size = 24 << 20
        with tempfile.TemporaryDirectory() as tmp:
            img = self._sparse_image(tmp, size)
            profile = server.ServeProfile()
            img.set_profiler(profile)
            first = img._run_starts[0]
            out = bytearray(64 * 1024)
            calls = []

            def fake_fadvise(fd, offset, length, advice):
                calls.append((offset, length, advice))

            with mock.patch("synthetic_ext4.os.posix_fadvise",
                            side_effect=fake_fadvise):
                for off in (0, 5 << 20, 6 << 20, 13 << 20, 14 << 20, 22 << 20):
                    block = first + off // 4096
                    lba = block * 4096 // server.BLOCK
                    n = server.pack_replies(out, 0, img, [(lba, 8)])
                    self.assertEqual(n, server.HEADER.size + 4096)

            self.assertEqual(calls, [
                (0, 8 << 20, os.POSIX_FADV_WILLNEED),
                (8 << 20, 8 << 20, os.POSIX_FADV_WILLNEED),
                (16 << 20, 8 << 20, os.POSIX_FADV_WILLNEED),
            ])
            self.assertEqual(profile.prefetch_calls, 3)
            self.assertEqual(profile.prefetch_bytes, 24 << 20)
            self.assertEqual(profile.prefetch_failures, 0)
            self.assertIsNone(profile.prefetch_error)
            self.assertIn(
                "prefetch: calls=3 bytes=25165824 ", profile.report()
            )
            self.assertIn("failures=0 error=none", profile.report())

    def test_prefetch_rearms_after_tail_read_then_forward_reads(self):
        size = 24 << 20
        with tempfile.TemporaryDirectory() as tmp:
            img = self._sparse_image(tmp, size)
            first = img._run_starts[0]
            out = bytearray(64 * 1024)
            calls = []

            def fake_fadvise(fd, offset, length, advice):
                calls.append((offset, length, advice))

            with mock.patch("synthetic_ext4.os.posix_fadvise",
                            side_effect=fake_fadvise):
                for off in (23 << 20, 0, 6 << 20, 14 << 20, 22 << 20):
                    block = first + off // 4096
                    lba = block * 4096 // server.BLOCK
                    n = server.pack_replies(out, 0, img, [(lba, 8)])
                    self.assertEqual(n, server.HEADER.size + 4096)

            self.assertEqual(calls, [
                (23 << 20, 1 << 20, os.POSIX_FADV_WILLNEED),
                (0, 8 << 20, os.POSIX_FADV_WILLNEED),
                (8 << 20, 8 << 20, os.POSIX_FADV_WILLNEED),
                (16 << 20, 8 << 20, os.POSIX_FADV_WILLNEED),
            ])

    def test_prefetch_dense_sequential_reads_do_not_overfetch(self):
        size = 24 << 20
        with tempfile.TemporaryDirectory() as tmp:
            img = self._sparse_image(tmp, size)
            first = img._run_starts[0]
            out = bytearray(64 * 1024)
            calls = []

            def fake_fadvise(fd, offset, length, advice):
                calls.append((offset, length, advice))

            with mock.patch("synthetic_ext4.os.posix_fadvise",
                            side_effect=fake_fadvise):
                for off in range(0, size, 4096):
                    block = first + off // 4096
                    lba = block * 4096 // server.BLOCK
                    n = server.pack_replies(out, 0, img, [(lba, 8)])
                    self.assertEqual(n, server.HEADER.size + 4096)

            self.assertEqual(calls, [
                (0, 8 << 20, os.POSIX_FADV_WILLNEED),
                (8 << 20, 8 << 20, os.POSIX_FADV_WILLNEED),
                (16 << 20, 8 << 20, os.POSIX_FADV_WILLNEED),
            ])

    def test_prefetch_failure_falls_back_without_retrying(self):
        size = 24 << 20
        with tempfile.TemporaryDirectory() as tmp:
            img = self._sparse_image(tmp, size)
            profile = server.ServeProfile()
            img.set_profiler(profile)
            first = img._run_starts[0]
            out = bytearray(64 * 1024)
            calls = []

            def fail_fadvise(fd, offset, length, advice):
                calls.append((offset, length, advice))
                raise OSError("prefetch unsupported")

            with mock.patch("synthetic_ext4.os.posix_fadvise",
                            side_effect=fail_fadvise):
                lba = first * 4096 // server.BLOCK
                n = server.pack_replies(out, 0, img, [(lba, 8)])
                self.assertEqual(n, server.HEADER.size + 4096)
                self.assertEqual(
                    bytes(out[server.HEADER.size:server.HEADER.size + 4096]),
                    bytes(4096),
                )
                self.assertTrue(img._sources[0].prefetch_failed)
                self.assertEqual(profile.prefetch_calls, 0)
                self.assertEqual(profile.prefetch_failures, 1)
                self.assertEqual(
                    profile.prefetch_error, "OSError: prefetch unsupported"
                )

                off = 14 << 20
                block = first + off // 4096
                lba = block * 4096 // server.BLOCK
                n = server.pack_replies(out, 0, img, [(lba, 8)])
                self.assertEqual(n, server.HEADER.size + 4096)
                self.assertEqual(profile.prefetch_failures, 1)

            self.assertEqual(len(calls), 1)
            self.assertIn(
                "failures=1 error=OSError: prefetch unsupported",
                profile.report(),
            )

    def test_prefetch_without_profile_does_not_call_timer(self):
        size = 24 << 20
        with tempfile.TemporaryDirectory() as tmp:
            img = self._sparse_image(tmp, size)
            first = img._run_starts[0]
            lba = first * 4096 // server.BLOCK
            out = bytearray(64 * 1024)
            with mock.patch("synthetic_ext4.os.posix_fadvise",
                            return_value=None) as fadvise, \
                    mock.patch(
                        "synthetic_ext4.time.perf_counter",
                        side_effect=AssertionError("timer called")):
                n = server.pack_replies(out, 0, img, [(lba, 8)])
            self.assertEqual(n, server.HEADER.size + 4096)
            fadvise.assert_called_once_with(
                img._sources[0].fd, 0, 8 << 20, os.POSIX_FADV_WILLNEED
            )

    def test_small_file_read_does_not_call_prefetch(self):
        data = bytes((i * 3) & 0xff for i in range(9000))
        with tempfile.TemporaryDirectory() as tmp:
            img, _ = self._image(tmp, data)
            block = img._run_starts[0]
            lba = block * 4096 // server.BLOCK
            out = bytearray(64 * 1024)
            with mock.patch(
                "synthetic_ext4.os.posix_fadvise",
                side_effect=AssertionError("prefetch should not be called"),
            ):
                n = server.pack_replies(out, 0, img, [(lba, 8)])
            self.assertEqual(n, server.HEADER.size + 4096)
            self.assertEqual(
                bytes(out[server.HEADER.size:server.HEADER.size + 4096]),
                data[:4096],
            )
            self.assertFalse(img._sources[0].prefetch_failed)


if __name__ == "__main__":
    unittest.main()
