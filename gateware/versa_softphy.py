"""Versa Gen1 x1 SoftPCIEPHY: onboard 156.25 MHz refclk, 75 MHz link clock.

The six CMU values are the loop from the working ECP5-PCIe gen1_ref156 netlist.
The Lattice wizard set (100 MHz x25) leaves this board's TX PLL unlocked.
"""

from migen import *

from litepcie.phy.soft import SoftPCIEPHY
from litepcie.phy.soft.serdes.ecp5 import ECP5PCIeSerDes

REFCLK_FREQ = 156.25e6
LINK_FREQ = 75e6
SYS_CLK_FREQ = int(62.5e6)

# Amaranth gen1_ref156 CMU loop. analog="wizard" is the 100 MHz x25 set.
_CMU = dict(
    p_D_CMUSETI4CPP   = "0d3",
    p_D_CMUSETI4CPZ   = "0b101",
    p_D_CMUSETZGM     = "0b000",
    p_D_SETICONST_CH  = "0b00",
    p_D_SETIRPOLY_AUX = "0b00",
    p_D_SETIRPOLY_CH  = "0b00",
)


def build_versa_softphy(platform, sys_clk, bar0_size, vendor_id=0x10ee, device_id=0x0667):
    """SerDes plus endpoint. ``sys_clk`` is the fabric clock the datapath is crossed into.

    Requests ``pcie_x1`` (pads and PERST#). LTSSM starts on its own.
    """
    pads = platform.request("pcie_x1")
    serdes = ECP5PCIeSerDes(platform, pads,
        link_freq   = LINK_FREQ,
        refclk_freq = REFCLK_FREQ,
        dual        = 0,
        channel     = 0,
        analog      = "wizard",
    )
    serdes.gt.serdes_params.update(_CMU)
    phy = SoftPCIEPHY(platform, pads, serdes=serdes,
        data_width = 64,
        bar0_size  = bar0_size,
        link_freq  = LINK_FREQ,
        vendor_id  = vendor_id,
        device_id  = device_id,
    )
    phy.add_timing_constraints(sys_clk)
    phy.add_debug(enable_reset=1)
    return serdes, phy


def softphy_leds(soc, platform, serdes, pcie_phy, active_low=True):
    """Eight user LEDs from the soft PHY, same map as the bring-up image."""
    leds = platform.request_all("user_led")
    phy = pcie_phy.phy_layer
    lane = serdes.lanes[0]
    detected = Signal()
    soc.sync.pcie_pipe += If(lane.detect_done, detected.eq(lane.rx_detected))
    heartbeat = Signal(26)
    soc.sync += heartbeat.eq(heartbeat + 1)
    bits = [serdes.ready, serdes.rx_ready, serdes.perst, detected,
            lane.rx_elecidle, phy.ltssm.link_up, phy.ltssm.l0, heartbeat[25]]
    for led, bit in zip(leds, bits):
        soc.comb += led.eq(~bit if active_low else bit)
