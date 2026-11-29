#
# FT601CpuLink: a CSR write is a word toward the host, a CSR read pops one.

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from migen import *
from litex.soc.interconnect import stream
from litex.soc.cores.usb_fifo import phy_description

from gateware.ft601_link import FT601CpuLink, bswap32


class _MockPhy(Module):
    def __init__(self):
        self.source = stream.Endpoint(phy_description(32))
        self.sink = stream.Endpoint(phy_description(32))


def _csr_strobe(csr, value):
    yield csr.storage.eq(value)
    yield csr.re.eq(1)
    yield
    yield csr.re.eq(0)


class TestFT601CpuLink(unittest.TestCase):
    def test_tx_is_byte_swapped(self):
        phy = _MockPhy()
        dut = FT601CpuLink(phy)
        seen = []

        def host():
            yield phy.sink.ready.eq(1)
            for _ in range(20):
                if (yield phy.sink.valid):
                    seen.append((yield phy.sink.data))
                yield

        def cpu():
            yield from _csr_strobe(dut.tx, 0x314D564E)

        run_simulation(dut, [host(), cpu()])
        self.assertIn(0x4E564D31, seen)

    def test_bswap_matches_constant(self):
        # Cat of the four bytes, reversed. 0xAABBCCDD -> 0xDDCCBBAA.
        word = Signal(32)
        out = Signal(32)
        dut = Module()
        dut.comb += word.eq(0xAABBCCDD)
        dut.comb += out.eq(bswap32(word))

        def check():
            self.assertEqual((yield out), 0xDDCCBBAA)

        run_simulation(dut, [check()])

    def test_rx_pops_and_unswaps(self):
        phy = _MockPhy()
        dut = FT601CpuLink(phy)
        got = []

        def host():
            # Present one swapped word, then stop.
            yield phy.source.data.eq(0x4E564D31)  # bswap(0x314D564E)
            yield phy.source.valid.eq(1)
            while not (yield phy.source.ready):
                yield
            yield
            yield phy.source.valid.eq(0)
            for _ in range(5):
                yield

        def cpu():
            for _ in range(30):
                if (yield dut.status.fields.rx_valid):
                    got.append((yield dut.rx.status))
                    yield dut.rx.we.eq(1)
                    yield
                    yield dut.rx.we.eq(0)
                    break
                yield

        run_simulation(dut, [host(), cpu()])
        self.assertEqual(got, [0x314D564E])


if __name__ == "__main__":
    unittest.main()
