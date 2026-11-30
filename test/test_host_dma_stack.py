#
# PCIeHostDMA against the real LitePCIe endpoint.
#
# test_pcie_host_dma.py drives the engine from a mock port, so it only shows
# the engine agrees with what the mock assumes a completion looks like. Here
# the request goes through LitePCIe's packetizer and the completions come back
# through its depacketizer, tag controller and crossbar, from LitePCIe's own
# host model. That is where the beat layout of a multi-dword read, `end`, and
# the retiring of the tag are decided.
#
# Run it with the litepcie the bitstream is built from. The Squirrel image is
# built on rechner2 (litepcie aceef74), not with the checkout on the dev box.
#
# Run: venv/bin/python test/test_host_dma_stack.py

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import litepcie

# LitePCIe's host model lives in its repository's `test` package, which is
# not installed. This directory has no __init__.py, so that one wins.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(litepcie.__file__))))

from migen import *
from migen.sim import passive

from litepcie.core import LitePCIeEndpoint

from test.model.host import Host

from gateware.pcie_host_dma import PCIeHostDMA


ROOT_ID = 0x100
ENDPOINT_ID = 0x400
MEM_BASE = 0x0001_0000
MEM_BYTES = 0x1000
RCB = 64     # a root complex may cut a completion at these address boundaries


def _pattern(i):
    return (0xA5000000 + i * 0x01010101 + (i << 12)) & 0xffffffff


def _swap(dword):
    # LitePCIe's (de)packetizer swaps the bytes inside every data dword for
    # the PHY's endianness, and its host model keeps memory as the dwords
    # on the wire. So the model's memory reads byte-reversed, the same in
    # both read modes. Dword order is what these tests are about.
    return int.from_bytes(dword.to_bytes(4, "little"), "big")


class _DUT(Module):
    def __init__(self):
        self.submodules.host = Host(64, ROOT_ID, ENDPOINT_ID,
            phy_debug=False, chipset_debug=False, chipset_split=False,
            chipset_reordering=False, host_debug=False)
        self.submodules.endpoint = LitePCIeEndpoint(self.host.phy,
            address_width=64, max_pending_requests=4)
        self.submodules.dma = PCIeHostDMA(self.endpoint, depth=64, timeout_cycles=3000)
        self.comb += [
            self.dma.requester_id.eq(ENDPOINT_ID),
            self.endpoint.crossbar.tlp_ctrl_rst.eq(self.dma.ctrl_rst),
        ]


def _strobe(csr, value):
    yield csr.storage.eq(value)
    yield csr.re.eq(1)
    yield
    yield csr.re.eq(0)


class TestHostDMAStack(unittest.TestCase):
    def _run(self, cpu, split=False):
        dut = _DUT()
        self.pieces = []

        @passive
        def host():
            # The model's own generator answers a read with one completion.
            # A real root complex may cut it at RCB boundaries, and then
            # only the last piece has byte_count == its own length.
            model = dut.host
            while True:
                if model.rd_queue:
                    msg = model.rd_queue.pop(0)
                    adr = msg.address
                    data = model.read_mem(adr, msg.length * 4)
                    cuts = [0]
                    if split:
                        for i in range(1, len(data)):
                            if (adr + 4 * i) % RCB == 0:
                                cuts.append(i)
                    cuts.append(len(data))
                    left = 4 * len(data)
                    for a, b in zip(cuts, cuts[1:]):
                        model.chipset.cmp(msg.requester_id, data[a:b],
                            byte_count=left, tag=msg.tag)
                        left -= 4 * (b - a)
                    self.pieces.append([b - a for a, b in zip(cuts, cuts[1:])])
                yield

        def main():
            dut.host.malloc(MEM_BASE, MEM_BYTES)
            dut.host.chipset.enable()
            dut.host.write_mem(MEM_BASE, [_pattern(i) for i in range(MEM_BYTES // 4)])
            for _ in range(16):   # the controller fills its tag queue
                yield
            yield from cpu(dut)

        generators = {"sys": [
            main(),
            host(),
            dut.host.chipset.generator(),
            dut.host.phy.phy_sink.generator(),
            dut.host.phy.phy_source.generator(),
        ]}
        run_simulation(dut, generators, {"sys": 10}, vcd_name=None)

    def _read(self, dut, adr, ndw, burst, limit=20000):
        dma = dut.dma
        # Stale contents, so a dword the engine did not write shows.
        yield from _strobe(dma.buf_index, 0)
        for i in range(ndw):
            yield from _strobe(dma.buf_wdata, 0xDEAD0000 + i)
        yield dma.addr_lo.storage.eq(adr & 0xffffffff)
        yield dma.addr_hi.storage.eq(adr >> 32)
        yield dma.length.storage.eq(ndw)
        yield dma.we.storage.eq(0)
        yield dma.burst.storage.eq(burst)
        yield
        yield from _strobe(dma.start, 1)
        yield
        for _ in range(limit):
            if not (yield dma.status.fields.busy):
                break
            yield
        status = ((yield dma.status.fields.busy), (yield dma.status.fields.done),
                  (yield dma.status.fields.error))
        got = []
        for i in range(ndw):
            yield dma.buf_index.storage.eq(i)
            yield
            yield
            got.append((yield dma.buf_rdata.status))
        return status, got

    @staticmethod
    def _expect(adr, ndw):
        first = (adr - MEM_BASE) // 4
        return [_swap(_pattern(first + i)) for i in range(ndw)]

    def test_burst_matches_host_memory(self):
        cases = [(MEM_BASE + 0x40, 16),     # one submission queue entry
                 (MEM_BASE + 0x100, 2),
                 (MEM_BASE + 0x108, 8),
                 (MEM_BASE + 0x200, 32)]
        results = []

        def cpu(dut):
            for adr, ndw in cases:
                results.append((yield from self._read(dut, adr, ndw, 1)))

        self._run(cpu)
        for (adr, ndw), (status, got) in zip(cases, results):
            self.assertEqual(status, (0, 1, 0), (hex(adr), ndw))
            self.assertEqual(got, self._expect(adr, ndw), (hex(adr), ndw))
        self.assertEqual(self.pieces, [[16], [2], [8], [32]])

    def test_burst_matches_host_memory_when_the_completion_is_cut_at_64_bytes(self):
        cases = [(MEM_BASE + 0x40, 16),     # aligned: still one piece
                 (MEM_BASE + 0x28, 16),     # 6 + 10
                 (MEM_BASE + 0x138, 16),    # 2 + 14
                 (MEM_BASE + 0x228, 32),    # 6 + 16 + 10
                 (MEM_BASE + 0x300, 32)]    # 16 + 16
        results = []

        def cpu(dut):
            for adr, ndw in cases:
                results.append((yield from self._read(dut, adr, ndw, 1)))

        self._run(cpu, split=True)
        self.assertEqual(self.pieces, [[16], [6, 10], [2, 14], [6, 16, 10], [16, 16]])
        for (adr, ndw), (status, got) in zip(cases, results):
            self.assertEqual(status, (0, 1, 0), (hex(adr), ndw))
            self.assertEqual(got, self._expect(adr, ndw), (hex(adr), ndw))

    def test_many_bursts_in_a_row_give_their_tags_back(self):
        # Four tags. A burst that left its tag out would stop the fifth.
        results = []

        def cpu(dut):
            for k in range(12):
                adr = MEM_BASE + 0x40 * k + (0x28 if k % 3 == 2 else 0)
                results.append((adr, (yield from self._read(dut, adr, 16, 1))))

        self._run(cpu, split=True)
        self.assertEqual(len(results), 12)
        for adr, (status, got) in results:
            self.assertEqual(status, (0, 1, 0), hex(adr))
            self.assertEqual(got, self._expect(adr, 16), hex(adr))

    def test_burst_and_single_dword_reads_agree_and_mix(self):
        # What the firmware self-check does: the same entry both ways.
        adr = MEM_BASE + 0x80
        results = []

        def cpu(dut):
            for burst in (0, 1, 0, 1):
                results.append((yield from self._read(dut, adr, 16, burst)))
            # An odd count at an odd dword address is single-dword only.
            results.append((yield from self._read(dut, adr + 4, 13, 0)))

        self._run(cpu)
        for status, got in results[:4]:
            self.assertEqual(status, (0, 1, 0))
            self.assertEqual(got, self._expect(adr, 16))
        self.assertEqual(results[4], ((0, 1, 0), self._expect(adr + 4, 13)))

    def test_write_then_burst_read_back(self):
        adr = MEM_BASE + 0x400
        data = [0x1234_0000 + i for i in range(16)]
        results = []

        def cpu(dut):
            dma = dut.dma
            yield from _strobe(dma.buf_index, 0)
            for d in data:
                yield from _strobe(dma.buf_wdata, d)
            yield dma.addr_lo.storage.eq(adr)
            yield dma.addr_hi.storage.eq(0)
            yield dma.length.storage.eq(len(data))
            yield dma.we.storage.eq(1)
            yield
            yield from _strobe(dma.start, 1)
            yield
            for _ in range(5000):
                if not (yield dma.status.fields.busy):
                    break
                yield
            self.assertEqual((yield dma.status.fields.done), 1)
            for _ in range(200):   # posted writes reach the model's memory
                yield
            results.append((yield from self._read(dut, adr, 16, 1)))

        self._run(cpu)
        self.assertEqual(results, [((0, 1, 0), data)])


if __name__ == "__main__":
    unittest.main()
