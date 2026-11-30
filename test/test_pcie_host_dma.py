#
# Migen simulation for gateware/pcie_host_dma.py.
#
# Mocks a LitePCIe crossbar master port (request + completion streams) and
# exercises both directions of the single-DWORD host DMA engine:
#   * write-to-host : buffer contents are emitted as MWr requests (adr + data).
#   * read-from-host: MRd requests are answered with completions, then the
#     captured data is read back out of the staging buffer.
#
# Run: venv/bin/python -m pytest test/test_pcie_host_dma.py  (or run directly)

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from migen import *
from litex.soc.interconnect import stream
from litepcie.common import request_layout, completion_layout

from gateware.pcie_host_dma import PCIeHostDMA


class _MockPort:
    def __init__(self, data_width, address_width):
        self.source  = stream.Endpoint(request_layout(data_width, address_width))
        self.sink    = stream.Endpoint(completion_layout(data_width))
        self.channel = 0


class _MockCrossbar:
    def __init__(self, data_width, address_width):
        self.data_width    = data_width
        self.address_width = address_width
        self.port          = None

    def get_master_port(self, **kwargs):
        self.port = _MockPort(self.data_width, self.address_width)
        return self.port


class _MockEndpoint:
    def __init__(self, data_width=64, address_width=64):
        self.crossbar = _MockCrossbar(data_width, address_width)


def _csr_strobe(csr, value):
    # Emulate a CSR bus write: present storage + a one-cycle `re` strobe.
    yield csr.storage.eq(value)
    yield csr.re.eq(1)
    yield
    yield csr.re.eq(0)


STALE = 0x5A5A_0000


class TestPCIeHostDMA(unittest.TestCase):
    def _run(self, generators, depth=16):
        self.dut = PCIeHostDMA(self.ep, depth=depth, timeout_cycles=2000)
        run_simulation(self.dut, generators, vcd_name=None)

    def test_write_to_host(self):
        self.ep = _MockEndpoint()
        data   = [0x1000_0000 + i for i in range(8)]
        base   = 0x1_2345_6000  # 64-bit host address -> exercises MWr64 selection downstream.
        got    = []

        def host():
            dut = self.dut
            yield dut.port.source.ready.eq(1)
            for _ in range(2000):
                if (yield dut.port.source.valid):
                    self.assertEqual((yield dut.port.source.we), 1)
                    self.assertEqual((yield dut.port.source.len), 1)
                    adr = (yield dut.port.source.adr)
                    dat = (yield dut.port.source.dat) & 0xffffffff
                    got.append((adr, dat))
                    if len(got) == len(data):
                        break
                yield
            # Drain to let the FSM finish.
            for _ in range(10):
                yield

        def cpu():
            dut = self.dut
            yield from _csr_strobe(dut.buf_index, 0)
            for d in data:
                yield from _csr_strobe(dut.buf_wdata, d)
            yield dut.addr_lo.storage.eq(base & 0xffffffff)
            yield dut.addr_hi.storage.eq(base >> 32)
            yield dut.length.storage.eq(len(data))
            yield dut.we.storage.eq(1)
            yield
            yield from _csr_strobe(dut.start, 1)
            for _ in range(2000):
                if (yield dut.status.fields.done):
                    break
                yield
            self.assertEqual((yield dut.status.fields.done), 1)
            self.assertEqual((yield dut.status.fields.error), 0)

        self._run([host(), cpu()])
        self.assertEqual(len(got), len(data))
        for i, (adr, dat) in enumerate(got):
            self.assertEqual(adr, base + 4 * i)
            self.assertEqual(dat, data[i])

    def test_read_from_host(self):
        self.ep = _MockEndpoint()
        data = [0xABCD_0000 + i for i in range(6)]
        base = 0x0000_0000_4000_0000

        def host():
            dut = self.dut
            served = 0
            for _ in range(4000):
                # Accept a read request.
                if (yield dut.port.source.valid) and not (yield dut.port.source.we):
                    yield dut.port.source.ready.eq(1)
                    yield
                    yield dut.port.source.ready.eq(0)
                    # Return the matching completion DWORD.
                    yield dut.port.sink.dat.eq(data[served])
                    yield dut.port.sink.err.eq(0)
                    yield dut.port.sink.first.eq(1)
                    yield dut.port.sink.last.eq(1)
                    yield dut.port.sink.valid.eq(1)
                    yield
                    while not (yield dut.port.sink.ready):
                        yield
                    yield dut.port.sink.valid.eq(0)
                    served += 1
                    if served == len(data):
                        break
                else:
                    yield

        def cpu():
            dut = self.dut
            yield dut.addr_lo.storage.eq(base & 0xffffffff)
            yield dut.addr_hi.storage.eq(base >> 32)
            yield dut.length.storage.eq(len(data))
            yield dut.we.storage.eq(0)
            yield
            yield from _csr_strobe(dut.start, 1)
            for _ in range(4000):
                if (yield dut.status.fields.done):
                    break
                yield
            self.assertEqual((yield dut.status.fields.done), 1)
            self.assertEqual((yield dut.status.fields.error), 0)
            # Read back the staging buffer.
            for i, expected in enumerate(data):
                yield dut.buf_index.storage.eq(i)
                yield
                yield
                self.assertEqual((yield dut.buf_rdata.status), expected)

        self._run([host(), cpu()])

    def test_read_issue_times_out(self):
        """A request the host never accepts must not leave the engine busy."""
        self.ep = _MockEndpoint()

        def host():
            yield self.dut.port.source.ready.eq(0)
            for _ in range(4000):
                yield

        def cpu():
            dut = self.dut
            yield dut.addr_lo.storage.eq(0x1000)
            yield dut.addr_hi.storage.eq(0)
            yield dut.length.storage.eq(1)
            yield dut.we.storage.eq(0)
            yield
            yield from _csr_strobe(dut.start, 1)
            for _ in range(4000):
                if (yield dut.status.fields.error):
                    break
                yield
            self.assertEqual((yield dut.status.fields.busy), 0)
            self.assertEqual((yield dut.status.fields.error), 1)
            self.assertEqual((yield dut.status.fields.timeout), 1)

        self._run([host(), cpu()])

    def test_read_wait_times_out_and_resets_tags(self):
        """A completion that never arrives must reset the TLP tag pool."""
        self.ep = _MockEndpoint()
        saw_rst = []

        def host():
            dut = self.dut
            accepted = 0
            for _ in range(4000):
                if (yield dut.ctrl_rst):
                    saw_rst.append(1)
                if (yield dut.port.source.valid) and not accepted:
                    yield dut.port.source.ready.eq(1)
                    accepted = 1
                else:
                    yield dut.port.source.ready.eq(0)
                # Never present a completion.
                yield dut.port.sink.valid.eq(0)
                yield

        def cpu():
            dut = self.dut
            yield dut.addr_lo.storage.eq(0x1000)
            yield dut.addr_hi.storage.eq(0)
            yield dut.length.storage.eq(1)
            yield dut.we.storage.eq(0)
            yield
            yield from _csr_strobe(dut.start, 1)
            for _ in range(4000):
                if (yield dut.status.fields.error):
                    break
                yield
            self.assertEqual((yield dut.status.fields.busy), 0)
            self.assertEqual((yield dut.status.fields.error), 1)

        self._run([host(), cpu()])
        self.assertTrue(saw_rst)

    # Burst reads --------------------------------------------------------------------------------

    def _burst(self, base, ndw, pieces, gap=0, err_at=None, burst=1, limit=6000, depth=16):
        """Read `ndw` dwords in burst mode. The mock host answers the single
        request with `pieces`: one list of dwords per completion, and only the
        final one says `end`. Returns what the engine did."""
        self.ep = _MockEndpoint()
        seen = {"requests": [], "rst": 0, "buf": [], "cpu_done": False}

        def monitor():
            while not seen["cpu_done"]:
                if (yield self.dut.ctrl_rst):
                    seen["rst"] += 1
                yield

        def host():
            dut = self.dut
            port = dut.port
            for _ in range(limit):
                if (yield port.source.valid):
                    seen["requests"].append((
                        (yield port.source.we),
                        (yield port.source.adr),
                        (yield port.source.len),
                        (yield port.source.first),
                        (yield port.source.last)))
                    yield port.source.ready.eq(1)
                    yield
                    yield port.source.ready.eq(0)
                    break
                yield
            beat_no = 0
            for k, piece in enumerate(pieces):
                beats = [piece[i:i + 2] for i in range(0, len(piece), 2)]
                for b, pair in enumerate(beats):
                    for _ in range(gap):
                        yield
                    dat = pair[0] | ((pair[1] if len(pair) > 1 else 0) << 32)
                    yield port.sink.dat.eq(dat)
                    yield port.sink.len.eq(len(piece))
                    yield port.sink.first.eq(b == 0)
                    yield port.sink.last.eq(b == len(beats) - 1)
                    yield port.sink.end.eq(k == len(pieces) - 1)
                    yield port.sink.err.eq(beat_no == err_at)
                    yield port.sink.valid.eq(1)
                    yield
                    while not (yield port.sink.ready):
                        yield
                    yield port.sink.valid.eq(0)
                    beat_no += 1
            for _ in range(40):
                # A second request would be a bug: a burst is one MRd.
                if (yield port.source.valid):
                    seen["requests"].append("extra")
                yield

        def cpu():
            dut = self.dut
            # What the buffer holds before the read, so a test can tell
            # which dwords the engine wrote.
            yield from _csr_strobe(dut.buf_index, 0)
            for i in range(16):
                yield from _csr_strobe(dut.buf_wdata, STALE + i)
            yield dut.addr_lo.storage.eq(base & 0xffffffff)
            yield dut.addr_hi.storage.eq(base >> 32)
            yield dut.length.storage.eq(ndw)
            yield dut.we.storage.eq(0)
            yield dut.burst.storage.eq(burst)
            yield
            yield from _csr_strobe(dut.start, 1)
            yield
            for t in range(limit):
                if not (yield dut.status.fields.busy):
                    break
                yield
            seen["cycles"] = t
            for name in ("busy", "done", "error", "timeout"):
                seen[name] = (yield getattr(dut.status.fields, name))
            for i in range(ndw if ndw <= 16 else 16):
                yield dut.buf_index.storage.eq(i)
                yield
                yield
                seen["buf"].append((yield dut.buf_rdata.status))
            seen["cpu_done"] = True

        self._run([host(), cpu(), monitor()], depth=depth)
        return seen

    def test_burst_is_one_request_and_fills_the_buffer_in_order(self):
        data = [0xC0DE_0000 + i for i in range(16)]
        base = 0x1_2345_6040
        for gap in (0, 1, 3):
            seen = self._burst(base, 16, [data], gap=gap)
            # we, adr, len, first, last
            self.assertEqual(seen["requests"], [(0, base, 16, 1, 1)])
            self.assertEqual((seen["busy"], seen["done"], seen["error"]), (0, 1, 0))
            self.assertEqual(seen["buf"], data)
            self.assertEqual(seen["rst"], 0)

    def test_burst_takes_a_completion_split_at_a_64_byte_boundary(self):
        # 16 dwords from ...28: the host may return 6 up to ...40, then 10.
        data = [0xFACE_0000 + i for i in range(16)]
        seen = self._burst(0x4000_0028, 16, [data[:6], data[6:]], gap=2)
        self.assertEqual(len(seen["requests"]), 1)
        self.assertEqual((seen["busy"], seen["done"], seen["error"]), (0, 1, 0))
        self.assertEqual(seen["buf"], data)
        self.assertEqual(seen["rst"], 0)

    def test_burst_of_two_dwords(self):
        seen = self._burst(0x1000, 2, [[0x11111111, 0x22222222]])
        self.assertEqual(seen["requests"], [(0, 0x1000, 2, 1, 1)])
        self.assertEqual((seen["done"], seen["error"]), (1, 0))
        self.assertEqual(seen["buf"], [0x11111111, 0x22222222])

    def test_burst_the_engine_cannot_take_whole_is_refused_before_it_is_sent(self):
        for base, ndw in ((0x1004, 16),    # not qword aligned
                          (0x1000, 15),    # half a beat at the end
                          (0x1000, 34)):   # more than one request may ask for
            seen = self._burst(base, ndw, [], limit=200, depth=64)
            self.assertEqual(seen["requests"], [], (base, ndw))
            self.assertEqual((seen["busy"], seen["done"], seen["error"], seen["timeout"]),
                             (0, 0, 1, 0), (base, ndw))
            self.assertEqual(seen["rst"], 0)

    def test_burst_error_beat_resets_the_tags(self):
        data = list(range(100, 116))
        seen = self._burst(0x2000, 16, [data], err_at=3)
        self.assertEqual((seen["busy"], seen["done"], seen["error"]), (0, 0, 1))
        self.assertGreater(seen["rst"], 0)

    def test_burst_closed_short_by_the_host_is_an_error(self):
        # `end` after eight of sixteen dwords. Reporting done would hand
        # firmware eight stale dwords as queue entries.
        data = list(range(200, 208))
        seen = self._burst(0x2000, 16, [data])
        self.assertEqual((seen["busy"], seen["done"], seen["error"]), (0, 0, 1))
        self.assertGreater(seen["rst"], 0)
        # Seen on the closing beat, not by waiting out the 2000-cycle timeout.
        self.assertLess(seen["cycles"], 100)

    def test_burst_with_more_to_come_than_was_asked_for_is_an_error(self):
        # Sixteen dwords arrived and the host did not say `end`. The tag is
        # still out and the next read would wait behind it.
        data = list(range(300, 316))
        seen = self._burst(0x2000, 16, [data, [1, 2]])
        self.assertEqual((seen["busy"], seen["done"], seen["error"]), (0, 0, 1))
        self.assertGreater(seen["rst"], 0)

    def test_burst_refuses_a_completion_with_an_odd_dword_count(self):
        # The depacketizer hands an odd completion over a dword short, so
        # the split 5 + 11 can not be put back together.
        data = list(range(400, 416))
        seen = self._burst(0x2000, 16, [data[:5], data[5:]])
        self.assertEqual((seen["busy"], seen["done"], seen["error"]), (0, 0, 1))
        self.assertGreater(seen["rst"], 0)
        # Refused on its first beat: nothing of it reached the buffer.
        self.assertEqual(seen["buf"], [STALE + i for i in range(16)])

    def test_burst_with_no_completion_times_out(self):
        seen = self._burst(0x2000, 16, [])
        self.assertEqual((seen["busy"], seen["done"], seen["error"], seen["timeout"]),
                         (0, 0, 1, 1))
        self.assertGreater(seen["rst"], 0)

    def test_single_dword_mode_ignores_the_burst_limits(self):
        # burst = 0 with an odd count at an odd dword address still works,
        # one request per dword.
        self.ep = _MockEndpoint()
        data = [0x5555_0000 + i for i in range(5)]
        base = 0x3004
        adrs = []

        def host():
            dut = self.dut
            for d in data:
                while not ((yield dut.port.source.valid) and not (yield dut.port.source.we)):
                    yield
                adrs.append(((yield dut.port.source.adr), (yield dut.port.source.len)))
                yield dut.port.source.ready.eq(1)
                yield
                yield dut.port.source.ready.eq(0)
                yield dut.port.sink.dat.eq(d | (0xdeadbeef << 32))
                yield dut.port.sink.len.eq(1)
                yield dut.port.sink.first.eq(1)
                yield dut.port.sink.last.eq(1)
                yield dut.port.sink.end.eq(1)
                yield dut.port.sink.valid.eq(1)
                yield
                while not (yield dut.port.sink.ready):
                    yield
                yield dut.port.sink.valid.eq(0)

        def cpu():
            dut = self.dut
            yield dut.addr_lo.storage.eq(base)
            yield dut.addr_hi.storage.eq(0)
            yield dut.length.storage.eq(len(data))
            yield dut.we.storage.eq(0)
            yield dut.burst.storage.eq(0)
            yield
            yield from _csr_strobe(dut.start, 1)
            for _ in range(2000):
                if (yield dut.status.fields.done):
                    break
                yield
            self.assertEqual((yield dut.status.fields.done), 1)
            for i, expected in enumerate(data):
                yield dut.buf_index.storage.eq(i)
                yield
                yield
                self.assertEqual((yield dut.buf_rdata.status), expected)

        self._run([host(), cpu()])
        self.assertEqual(adrs, [(base + 4 * i, 1) for i in range(len(data))])

    def test_write_is_not_affected_by_the_burst_bit(self):
        # `burst` left set from a read must not change a write, or refuse
        # one for its odd length.
        self.ep = _MockEndpoint()
        data = [0x7000_0000 + i for i in range(5)]
        got = []

        def host():
            dut = self.dut
            yield dut.port.source.ready.eq(1)
            for _ in range(2000):
                if (yield dut.port.source.valid):
                    got.append(((yield dut.port.source.we), (yield dut.port.source.len),
                                (yield dut.port.source.adr),
                                (yield dut.port.source.dat) & 0xffffffff))
                    if len(got) == len(data):
                        break
                yield
            for _ in range(10):
                yield

        def cpu():
            dut = self.dut
            yield from _csr_strobe(dut.buf_index, 0)
            for d in data:
                yield from _csr_strobe(dut.buf_wdata, d)
            yield dut.addr_lo.storage.eq(0x5004)
            yield dut.addr_hi.storage.eq(0)
            yield dut.length.storage.eq(len(data))
            yield dut.we.storage.eq(1)
            yield dut.burst.storage.eq(1)
            yield
            yield from _csr_strobe(dut.start, 1)
            for _ in range(2000):
                if (yield dut.status.fields.done):
                    break
                yield
            self.assertEqual((yield dut.status.fields.done), 1)

        self._run([host(), cpu()])
        self.assertEqual(got, [(1, 1, 0x5004 + 4 * i, d) for i, d in enumerate(data)])


if __name__ == "__main__":
    unittest.main()
