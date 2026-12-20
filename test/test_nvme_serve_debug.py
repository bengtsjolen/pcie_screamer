"""The live-server debug pass-through shared with the app's DiskServer."""

import contextlib
import io
import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "software"))

import nvme_ft601_server as server


class _FakeDev:
    TIMEOUT_MS = 5

    def __init__(self):
        self.closed = False

    def write(self, data, n=None):
        return True

    def read_words(self, timeout=0, link_swapped=True):
        time.sleep(0.001)
        return []

    def close(self):
        self.closed = True


class ServeDebugTests(unittest.TestCase):
    def test_serve_services_debug_call_with_live_device(self):
        dev = _FakeDev()
        stop = threading.Event()
        seen = []
        call = server._ServeCall(lambda d: ("value", d))
        calls = [call]

        def debug():
            if calls:
                return calls.pop(0)
            return None

        call.fn = lambda d: seen.append(d) or ("value", 42)

        with mock.patch.object(server, "_offer_hello", return_value=True), \
             contextlib.redirect_stdout(io.StringIO()):
            def stop_in_fn(d):
                seen.append(d)
                stop.set()
                return ("value", d)
            call.fn = stop_in_fn
            server.serve(dev, bytearray(), stop=stop, debug=debug)

        self.assertTrue(call.done.is_set())
        self.assertEqual(call.result, ("value", dev))
        self.assertEqual(seen, [dev])
        self.assertTrue(stop.is_set())

    def test_serve_records_debug_exception_and_keeps_serving(self):
        dev = _FakeDev()
        stop = threading.Event()
        call = server._ServeCall(lambda d: (_ for _ in ()).throw(ValueError("boom")))

        def debug():
            if not call.done.is_set():
                return call
            stop.set()
            return None

        with mock.patch.object(server, "_offer_hello", return_value=True), \
             contextlib.redirect_stdout(io.StringIO()):
            server.serve(dev, bytearray(), stop=stop, debug=debug)

        self.assertTrue(call.done.is_set())
        self.assertIsInstance(call.error, ValueError)
        self.assertEqual(str(call.error), "boom")

    def test_run_in_serve_runs_fn_on_serve_thread(self):
        srv = object.__new__(server.DiskServer)
        srv._serve_call_lock = threading.Lock()
        srv._serve_call = None
        srv._dev = "fake-dev"
        results = []

        def fn(dev):
            return ("result", dev)

        t = threading.Thread(
            target=lambda: results.append(srv.run_in_serve(fn, timeout=2.0)))
        t.start()
        deadline = time.time() + 1.0
        while getattr(srv, "_serve_call", None) is None and time.time() < deadline:
            time.sleep(0.005)
        call = srv._take_serve_call()
        self.assertIsNotNone(call)
        call.result = call.fn(srv._dev)
        call.done.set()
        t.join(1.0)
        self.assertEqual(results, [("result", "fake-dev")])

    def test_run_in_serve_raises_when_not_running(self):
        srv = object.__new__(server.DiskServer)
        srv._serve_call_lock = threading.Lock()
        srv._serve_call = None
        srv._dev = None
        with self.assertRaises(RuntimeError):
            srv.run_in_serve(lambda dev: None, timeout=0.05)

    def test_run_in_serve_times_out_when_not_serviced(self):
        srv = object.__new__(server.DiskServer)
        srv._serve_call_lock = threading.Lock()
        srv._serve_call = None
        srv._dev = "dev"
        with self.assertRaises(TimeoutError):
            srv.run_in_serve(lambda dev: None, timeout=0.05)

    def test_run_in_serve_re_raises_fn_error(self):
        srv = object.__new__(server.DiskServer)
        srv._serve_call_lock = threading.Lock()
        srv._serve_call = None
        srv._dev = "dev"

        def fail(dev):
            raise OSError("usb gone")

        t = threading.Thread(
            target=lambda: self.assertRaises(
                OSError, srv.run_in_serve, fail, 2.0))
        t.start()
        deadline = time.time() + 1.0
        while getattr(srv, "_serve_call", None) is None and time.time() < deadline:
            time.sleep(0.005)
        call = srv._take_serve_call()
        try:
            call.fn(srv._dev)
        except BaseException as exc:
            call.error = exc
        finally:
            call.done.set()
        t.join(1.0)
        self.assertFalse(t.is_alive())


if __name__ == "__main__":
    unittest.main()
