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


class TestPCIeHostDMA(unittest.TestCase):
    def _run(self, generators):
        self.dut = PCIeHostDMA(self.ep, depth=16, timeout_cycles=2000)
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


if __name__ == "__main__":
    unittest.main()
