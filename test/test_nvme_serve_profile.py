import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "software"))

import nvme_ft601_server as server
import synthetic_ext4 as synthetic


class _BurstDevice:
    TIMEOUT_MS = 20

    def __init__(self, words):
        self.words = list(words)
        self.sent = False
        self.stop = None
        self.written = []

    def read_words(self, timeout, link_swapped=True):
        if self.sent:
            return []
        self.sent = True
        return list(self.words)

    def write(self, data, n=None):
        self.written.append(bytes(data[:n] if n is not None else data))
        if self.stop is not None:
            self.stop.set()
        return True


class ServeProfileTests(unittest.TestCase):
    def test_env_toggle_defaults_off_and_accepts_known_values(self):
        for value in (None, "", "0", "false", "off", "no", "maybe"):
            env = {} if value is None else {"NVME_SERVE_PROFILE": value}
            self.assertFalse(server.serve_profile_enabled(env), value)
        for value in ("1", "true", "TRUE", "on", " yes "):
            self.assertTrue(
                server.serve_profile_enabled({"NVME_SERVE_PROFILE": value}),
                value)

    def test_profile_aggregates_and_reports_useful_fields(self):
        p = server.ServeProfile()
        p.note_pack(0.010)
        p.note_reads([(0, 1), (1, 8)])
        p.note_pread(0.004, 4096)
        p.note_meta_block()
        p.note_zero_block()
        p.note_wait(0.020)
        p.note_activity_start(10.0)
        p.note_write(0.005, 4608, 1, when=10.035)
        p.note_turnaround(0.035)
        text = p.report()
        self.assertIn("serve profile:", text)
        self.assertIn("duration=", text)
        self.assertIn("MB/s=", text)
        self.assertIn("bytes=4608", text)
        self.assertIn("writes=1", text)
        self.assertIn("bursts=1", text)
        self.assertIn("reads=2", text)
        self.assertIn("blocks=9", text)
        self.assertIn("sizes=1:1,8:1", text)
        self.assertIn("data_blocks=1", text)
        self.assertIn("meta_blocks=1", text)
        self.assertIn("zero_blocks=1", text)
        self.assertIn("preads=1", text)
        self.assertIn("pread_bytes=4096", text)
        self.assertIn("pack=", text)
        self.assertIn("pread=", text)
        self.assertIn("write=", text)
        self.assertIn("wait=", text)
        self.assertIn("turnaround_avg=35.0ms", text)
        self.assertIn("active: window=0.035s MB/s=0.13", text)
        self.assertIn("host_busy: total=15.000ms MB/s=0.31", text)
        self.assertIn(
            "turnaround_over: >10ms=1 >100ms=0 >500ms=0 >1000ms=0", text
        )
        self.assertIn(
            "prefetch: calls=0 bytes=0 time=0.000ms failures=0 error=none",
            text,
        )
        self.assertGreaterEqual(text.count("\n"), 3)

    def test_profile_reports_prefetch_stats(self):
        p = server.ServeProfile()
        p.note_prefetch(0.002, 8 << 20)
        p.note_prefetch_failed(0.001, OSError("prefetch unsupported"))
        text = p.report()
        self.assertIn(
            "prefetch: calls=1 bytes=8388608 time=3.000ms "
            "failures=1 error=OSError: prefetch unsupported",
            text,
        )

    def test_slow_turnaround_prints_event_and_counts_buckets(self):
        p = server.ServeProfile()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            p.note_turnaround(0.15, pack_s=0.12, write_s=0.03,
                              nbytes=4096, bursts=1)
        self.assertIn("serve slow turnaround:", out.getvalue())
        self.assertIn("turnaround=150.0ms", out.getvalue())
        self.assertIn("pack=120.0ms", out.getvalue())
        self.assertIn("write=30.0ms", out.getvalue())
        self.assertIn("bytes=4096", out.getvalue())
        self.assertIn("bursts=1", out.getvalue())
        text = p.report()
        self.assertIn(
            "turnaround_over: >10ms=1 >100ms=1 >500ms=0 >1000ms=0", text
        )

    def test_disabled_synthetic_read_does_not_call_timer(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "data.bin")
            with open(path, "wb") as f:
                f.write(bytes(range(256)) * 40)
            img = synthetic.SyntheticExt4([path])
            self.addCleanup(img.close)
            out = bytearray(4096)
            with mock.patch.object(synthetic.time, "perf_counter",
                                   side_effect=AssertionError("timer called")):
                img.read_into(out, 0, img._run_starts[0] * synthetic.BLOCK_SIZE,
                              4096)
            self.assertTrue(any(out))

    def test_disabled_serve_prints_no_profile_and_does_not_construct_one(self):
        stop = threading.Event()
        stop.set()
        out = io.StringIO()
        with mock.patch.object(server, "_offer_hello", return_value=True), \
                mock.patch.object(server, "ServeProfile",
                                  side_effect=AssertionError("profile built")), \
                mock.patch.dict(os.environ, {}, clear=False), \
                contextlib.redirect_stdout(out):
            os.environ.pop("NVME_SERVE_PROFILE", None)
            server.serve(_BurstDevice([]), bytearray(), stop=stop)
        self.assertNotIn("serve profile", out.getvalue())

    def test_enabled_serve_reports_a_synthetic_burst(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "data.bin")
            with open(path, "wb") as f:
                f.write(bytes((i * 7) & 0xff for i in range(9000)))
            img = synthetic.SyntheticExt4([path])
            self.addCleanup(img.close)
            data_block = img._run_starts[0]
            lba = data_block * synthetic.BLOCK_SIZE // server.BLOCK
            dev = _BurstDevice([server.MAGIC, server.OP_READ, lba, 1,
                                server.MAGIC, server.OP_END, 1, 0])
            stop = threading.Event()
            dev.stop = stop
            out = io.StringIO()
            with mock.patch.object(server, "_offer_hello", return_value=True), \
                    mock.patch.dict(os.environ, {"NVME_SERVE_PROFILE": "1"}), \
                    contextlib.redirect_stdout(out):
                server.serve(dev, img, stop=stop)
            self.assertEqual(len(dev.written), 1)
            self.assertEqual(len(dev.written[0]), server.HEADER.size + 512)
            text = out.getvalue()
            self.assertIn("serve profile:", text)
            self.assertIn("writes=1", text)
            self.assertIn("bytes=528", text)
            self.assertIn("reads=1", text)
            self.assertIn("sizes=1:1", text)
            self.assertIn("data_blocks=1", text)
            self.assertIn("preads=1", text)
            self.assertIn("pread_bytes=4096", text)
            self.assertIsNone(img._profile)


class TestServeProfileCommit(unittest.TestCase):
    def test_report_includes_server_commit(self):
        text = server.ServeProfile(commit="abc1234").report()
        self.assertIn("  commit=abc1234\n", text)

    def test_server_commit_reads_frozen_app_dir_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "app_info.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"schema": 1, "version": "2.2.0",
                           "commit": "frozen1"}, f)
            exe = os.path.join(tmp, "CTX-U5-Enigma")
            with mock.patch.object(server.sys, "executable", exe), \
                    mock.patch.object(server.sys, "argv", [exe]), \
                    mock.patch.object(
                        server, "__file__",
                        os.path.join(tmp, "src", "main", "python",
                                     "nvme_ft601_server.py")), \
                    mock.patch.object(server.os, "getcwd", return_value=tmp):
                self.assertEqual(server.server_commit(), "frozen1")

    def test_server_run_logs_exceptions(self):
        with open(server.__file__, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("import traceback", text)
        self.assertIn("traceback.print_exc()", text)

    def test_server_commit_reads_app_info_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "app_info.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {"schema": 1, "version": "2.2.0", "commit": "deadbee"}, f
                )
            self.assertEqual(server.server_commit(path=path), "deadbee")

    def test_server_commit_missing_or_invalid_is_unknown(self):
        self.assertEqual(
            server.server_commit(path="/no/such/dir/app_info.json"),
            "unknown",
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "app_info.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write("not json")
            self.assertEqual(server.server_commit(path=path), "unknown")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"schema": 1, "version": "2.2.0"}, f)
            self.assertEqual(server.server_commit(path=path), "unknown")
        with mock.patch.dict(
            os.environ,
            {"NVME_SERVER_COMMIT": "deadbee", "ENIGMA_COMMIT": "cafebabe"},
        ):
            self.assertEqual(
                server.server_commit(path="/no/such/dir/app_info.json"),
                "unknown",
            )


if __name__ == "__main__":
    unittest.main()
