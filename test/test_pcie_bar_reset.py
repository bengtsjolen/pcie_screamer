#
# PCIe BAR0 target (LitePCIeWishboneMaster) recovery on link-down reset.
#
# The BAR0 target path (depacketizer -> crossbar slave dispatch ->
# LitePCIeWishboneMaster FSM -> nvme_regs) runs in the `sys` clock domain and is
# reset only by the SoC's one-shot `sys_rst`.  A host reboot / PERST# / link drop
# does not assert `sys_rst`, so a TLP that was mid-flight leaves the dispatch
# latches (`stream.Dispatcher.sel_locked`, `stream.Status.ongoing`) and the target
# FSM wedged, and later BAR0 reads get no completion (host sees all-ones).
#
# The fix wraps `LitePCIeEndpoint` and `LitePCIeWishboneMaster` in `ResetInserter`
# and drives their `.reset` from the (resynchronized) link-up status.  This test
# checks, against LitePCIe's own Host model, that:
#   1. normal BAR0 writes/reads still work through the wrapped modules, and
#   2. asserting reset (link down) then releasing it (link up) leaves the target
#      able to serve subsequent writes/reads.
#
# Run: venv/bin/python test/test_pcie_bar_reset.py

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import litepcie

# LitePCIe's host model lives in its repository's `test` package, which is not
# installed.  Insert the litepcie repo root so `test.model.host` resolves.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(litepcie.__file__))))

from migen import *
from litex.gen import *
from litex.soc.interconnect import wishbone

from litepcie.core import LitePCIeEndpoint
from litepcie.frontend.wishbone import LitePCIeWishboneMaster

from test.common import seed_to_data
from test.model.host import Host


ROOT_ID     = 0x100
ENDPOINT_ID = 0x400
NWORDS      = 16


class DUT(LiteXModule):
    def __init__(self, data_width=64):
        self.host     = Host(data_width, ROOT_ID, ENDPOINT_ID)
        self.endpoint = ResetInserter()(LitePCIeEndpoint(
            self.host.phy, address_width=32, max_pending_requests=4))
        self.master   = ResetInserter()(LitePCIeWishboneMaster(self.endpoint))
        self.sram     = wishbone.SRAM(NWORDS*4, bus=self.master.wishbone)
        # Model the link-up status (resynchronized in the real SoC): the endpoint
        # and BAR0 bridge are held in reset while the link is down.
        self.link_up  = Signal(reset=1)
        self.comb += [
            self.endpoint.reset.eq(~self.link_up),
            self.master.reset.eq(~self.link_up),
        ]


class TestPCIBarTargetReset(unittest.TestCase):
    def _round_trip(self, dut, wr_datas, rd_datas):
        for i, d in enumerate(wr_datas):
            yield from dut.host.chipset.wr32(i, [d])
        for i in range(len(wr_datas)):
            yield from dut.host.chipset.rd32(i)
            rd_datas.append(dut.host.chipset.rd_data[0])

    def _run(self, wr_datas, rd0, rd1):
        dut = DUT()

        def main_generator():
            # 1. Baseline: normal writes/reads through the wrapped endpoint.
            yield from self._round_trip(dut, wr_datas, rd0)
            # 2. Link down: hold reset, no traffic.
            yield dut.link_up.eq(0)
            for _ in range(64):
                yield
            # 3. Link up: release reset and do another round trip.
            yield dut.link_up.eq(1)
            for _ in range(64):
                yield
            yield from self._round_trip(dut, wr_datas, rd1)

        generators = {
            "sys": [
                main_generator(),
                dut.host.chipset.phy.phy_sink.generator(),
                dut.host.chipset.phy.phy_source.generator(),
            ]
        }
        clocks = {"sys": 10}
        run_simulation(dut, generators, clocks)

    def test_reset_recovers(self):
        wr_datas = [seed_to_data(i, True) for i in range(NWORDS)]
        rd0, rd1 = [], []
        self._run(wr_datas, rd0, rd1)
        self.assertEqual(wr_datas, rd0, "baseline round trip through wrapped endpoint failed")
        self.assertEqual(wr_datas, rd1, "round trip after link-down reset failed")


if __name__ == "__main__":
    unittest.main()
