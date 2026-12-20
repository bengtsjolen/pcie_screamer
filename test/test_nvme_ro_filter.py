import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from migen import *
from litex.gen import *
from litex.soc.interconnect import wishbone

from gateware.wb_readonly import WishboneWriteBlock


BASE = 0x20000000 >> 2


class TestWishboneWriteBlock(unittest.TestCase):
    def _run(self, adr, we, exp_we):
        dut = WishboneWriteBlock((BASE, BASE + 1, BASE + 2))
        got = {}

        def generator():
            yield dut.sink.adr.eq(adr)
            yield dut.sink.cyc.eq(1)
            yield dut.sink.stb.eq(1)
            yield dut.sink.we.eq(we)
            yield dut.sink.sel.eq(0xf)
            yield dut.sink.dat_w.eq(0x12345678)
            yield dut.source.ack.eq(1)
            yield dut.source.dat_r.eq(0xdeadbeef)
            yield
            got.update(
                we=(yield dut.source.we),
                cyc=(yield dut.source.cyc),
                stb=(yield dut.source.stb),
                adr=(yield dut.source.adr),
                dat_w=(yield dut.source.dat_w),
                ack=(yield dut.sink.ack),
                dat_r=(yield dut.sink.dat_r),
            )

        run_simulation(dut, generator())
        self.assertEqual(got["we"], exp_we)
        self.assertEqual(got["cyc"], 1)
        self.assertEqual(got["stb"], 1)
        self.assertEqual(got["adr"], adr)
        self.assertEqual(got["dat_w"], 0x12345678)
        self.assertEqual(got["ack"], 1)
        self.assertEqual(got["dat_r"], 0xdeadbeef)

    def test_host_write_to_cap_lo_is_blocked(self):
        self._run(BASE, 1, 0)

    def test_host_write_to_cap_hi_is_blocked(self):
        self._run(BASE + 1, 1, 0)

    def test_host_write_to_vs_is_blocked(self):
        self._run(BASE + 2, 1, 0)

    def test_host_write_to_other_register_passes(self):
        self._run(BASE + 5, 1, 1)

    def test_host_read_of_cap_lo_passes_as_read(self):
        self._run(BASE, 0, 0)


if __name__ == "__main__":
    unittest.main()
