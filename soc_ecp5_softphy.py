#!/usr/bin/env python3
"""ECP5 Versa trial of LitePCIe's Migen soft PHY (Gen1 x1).

This image does not use the Amaranth netlist or the March LiteX checkout in
litex/. Imports come from the current trees under contrib/: litex, liteiclink,
litex-boards, and litepcie. The DCU stays in raw 10BSER with 8b/10b in the
fabric. EXTREF0 is the onboard 156.25 MHz synthesizer (multiplier 16), so the
Versa does not need the J4 slot-clock jumper.

The LTSSM is held in Detect until UARTBone sets the enable CSR. sys is
62.5 MHz and pcie_link is 75 MHz, the rates the soft PHY closes on this part.
The endpoint enumerates as 1204:ec11, which the driver in contrib/litepcie
already lists.
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# The venv editable-installs the March trees. These checkouts have to win.
for _name in ("litex", "liteiclink", "litex-boards", "litepcie"):
    sys.path.insert(0, str(ROOT / "contrib" / _name))

from migen import *  # noqa: E402
from migen.genlib.cdc import MultiReg  # noqa: E402

from litex.gen import *  # noqa: E402

from platforms.pcie_versa import Platform  # noqa: E402

from litex.soc.cores.clock import ECP5PLL  # noqa: E402
from litex.soc.integration.soc_core import SoCMini  # noqa: E402
from litex.soc.integration.builder import Builder  # noqa: E402

from litepcie.phy.soft import SoftPCIEPHY  # noqa: E402
from litepcie.phy.soft.serdes.ecp5 import ECP5PCIeSerDes  # noqa: E402
from litepcie.software import generate_litepcie_software  # noqa: E402

# Vendor 1204 / device ec11 is PCIE_LATTICE_DEVICE_ID_ECP5_GEN1_X1 in the current driver.
VENDOR_ID = 0x1204
DEVICE_ID = 0xec11
BAR0_SIZE = 0x20000
SYS_CLK_FREQ = int(62.5e6)
LINK_FREQ = 75e6
REFCLK_FREQ = 156.25e6


class CRG(LiteXModule):
    """sys from the local 100 MHz oscillator, divided by the fabric PLL."""

    def __init__(self, platform, sys_clk_freq):
        self.cd_sys = ClockDomain()

        self.pll = pll = ECP5PLL()
        pll.register_clkin(platform.request("clk100"), 100e6)
        pll.create_clkout(self.cd_sys, sys_clk_freq)


class SoCECP5SoftPHY(SoCMini):
    def __init__(self, platform, sys_clk_freq=SYS_CLK_FREQ, link_freq=LINK_FREQ,
        refclk_freq=REFCLK_FREQ, analog="wizard", with_analyzer=False):
        SoCMini.__init__(self, platform, sys_clk_freq,
            ident         = "pcie_screamer ECP5 soft PHY",
            ident_version = True,
        )

        self.crg = CRG(platform, sys_clk_freq)
        self.add_uartbone(uart_name="serial", baudrate=115200)

        # ispCLOCK: without these the SERDES refclk pins stay quiet.
        self.comb += [
            platform.request("refclk_en").eq(1),
            platform.request("refclk_rst_n").eq(1),
        ]

        # pcie_x1 owns the serdes pads and PERST#. The ECP5-PCIe netlist has those
        # pads inside the primitive, so those SoCs request only pcie_perst_n.
        pads = platform.request("pcie_x1")
        self.serdes = serdes = ECP5PCIeSerDes(platform, pads,
            link_freq   = link_freq,
            refclk_freq = refclk_freq,
            dual        = 0,
            channel     = 0,
            analog      = analog,
        )
        # analog="wizard" is the Lattice 100 MHz x25 PCIe-wizard CMU. On this
        # board's 156.25 MHz x16 reference that set leaves the TX PLL unlocked
        # (measured: init stuck in WAIT-TX-PLL-LOCK, tx_lol=1). These six values
        # are the CMU loop from the working ECP5-PCIe gen1_ref156 netlist.
        if refclk_freq == 156.25e6:
            serdes.gt.serdes_params.update(
                p_D_CMUSETI4CPP   = "0d3",
                p_D_CMUSETI4CPZ   = "0b101",
                p_D_CMUSETZGM     = "0b000",
                p_D_SETICONST_CH  = "0b00",
                p_D_SETIRPOLY_AUX = "0b00",
                p_D_SETIRPOLY_CH  = "0b00",
            )
        self.pcie_phy = pcie_phy = SoftPCIEPHY(platform, pads, serdes=serdes,
            data_width = 64,
            bar0_size  = BAR0_SIZE,
            link_freq  = link_freq,
            vendor_id  = VENDOR_ID,
            device_id  = DEVICE_ID,
        )
        pcie_phy.add_timing_constraints(self.crg.cd_sys.clk)
        # enable_reset=0: LTSSM stays in Detect until the debug CSR is set.
        pcie_phy.add_debug(enable_reset=0)
        pcie_phy.add_ltssm_tracer()

        # MSE | BME once the link is up, so the host does not have to setpci.
        # cfg_mgmt is sampled in sys; the PHY crosses it into the link clock.
        bme_done  = Signal()
        bme_timer = Signal(20)
        bme_pulse = Signal()
        self.sync += [
            bme_pulse.eq(0),
            If(~bme_done,
                If(pcie_phy._link_status.fields.status,
                    If(bme_timer < (1 << 20) - 1,
                        bme_timer.eq(bme_timer + 1),
                    ).Elif(~bme_pulse,
                        bme_pulse.eq(1),
                        bme_done.eq(1),
                    ),
                ),
            ),
        ]
        self.comb += [
            pcie_phy.cfg_mgmt_dwaddr.eq(1),
            pcie_phy.cfg_mgmt_di.eq(0x00000006),
            pcie_phy.cfg_mgmt_byte_en.eq(0x3),
            pcie_phy.cfg_mgmt_wr_en.eq(bme_pulse),
        ]

        self.add_pcie(phy=pcie_phy, ndmas=1, address_width=64, with_dma_loopback=True)

        # Active-low user LEDs: TX ready, RX lock, PERST#, detect, RX idle, link, L0, heartbeat.
        leds = platform.request_all("user_led")
        phy  = pcie_phy.phy_layer
        lane = serdes.lanes[0]
        detected = Signal()
        self.sync.pcie_pipe += If(lane.detect_done, detected.eq(lane.rx_detected))
        heartbeat = Signal(26)
        self.sync += heartbeat.eq(heartbeat + 1)
        self.comb += [
            leds[0].eq(~serdes.ready),
            leds[1].eq(~serdes.rx_ready),
            leds[2].eq(~serdes.perst),
            leds[3].eq(~detected),
            leds[4].eq(~lane.rx_elecidle),
            leds[5].eq(~phy.ltssm.link_up),
            leds[6].eq(~phy.ltssm.l0),
            leds[7].eq(~heartbeat[25]),
        ]

        if with_analyzer:
            from litescope import LiteScopeAnalyzer
            ltssm_state = Signal(6)
            self.specials += MultiReg(phy.ltssm.state, ltssm_state, "pcie_pipe")
            self.analyzer = LiteScopeAnalyzer([
                    lane.source.valid, lane.source.data, lane.source.ctrl,
                    lane.sink.valid,   lane.sink.data,   lane.sink.ctrl,
                    lane.rx_elecidle,  lane.tx_elecidle, lane.rx_errors, lane.ready,
                    lane.tx_detect_rx, lane.detect_done, lane.rx_detected,
                    phy.ts_chk.detected, phy.ts_chk.error, phy.eios_det.detected,
                    ltssm_state,
                ],
                depth        = 1024,
                clock_domain = "pcie_pipe",
                csr_csv      = "analyzer.csv",
            )


def _print_bringup(output_dir):
    print(f"PCIe ID {VENDOR_ID:04x}:{DEVICE_ID:04x}  BAR0 {BAR0_SIZE:#x}")
    print("LTSSM is held in Detect. After SRAM load, from the repo root:")
    uart = "/dev/serial/by-id/usb-Lattice_Lattice_ECP5_Versa_Board-if01-port0"
    print(f"  ./venv/bin/litex_server --uart --uart-port {uart} --uart-baudrate 115200 &")
    print(f"  ./venv/bin/python contrib/litepcie/bench/soft/status.py \\")
    print(f"    --csr-csv {output_dir}/csr.csv status enable status")
    print("The endpoint sets Memory Space and Bus Master itself after the link is up.")
    print("Then rescan the root port and use the driver under")
    print(f"  {output_dir}/litepcie_software")
    print("The current driver binds 1204:ec11 without new_id.")


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=1, help="nextpnr placement seed")
    parser.add_argument("--analog", default="wizard", choices=["wizard", "default"])
    parser.add_argument("--with-analyzer", action="store_true")
    parser.add_argument("--build", action="store_true", help="Run Yosys/nextpnr/ecppack")
    parser.add_argument("--load", action="store_true", help="Load the bitstream into SRAM over JTAG")
    parser.add_argument("--flash", action="store_true", help="Write the bitstream to SPI flash over JTAG")
    args = parser.parse_args()

    tools_bin = ROOT / "tools" / "bin"
    if tools_bin.is_dir():
        os.environ["PATH"] = f"{tools_bin}{os.pathsep}{os.environ.get('PATH', '')}"

    # litex-boards defaults this platform to LFE5UM5G. This Versa is the non-5G part.
    platform = Platform(device="LFE5UM")
    build_name = "soc_ecp5_softphy"
    output_dir = ROOT / "build" / build_name

    soc = SoCECP5SoftPHY(platform,
        analog        = args.analog,
        with_analyzer = args.with_analyzer,
    )
    builder = Builder(soc, output_dir=str(output_dir), csr_csv=str(output_dir / "csr.csv"))
    builder.build(run=args.build, build_name=build_name, seed=args.seed)

    software = output_dir / "litepcie_software"
    generate_litepcie_software(soc, str(software))
    _print_bringup(output_dir)

    bitstream = builder.get_bitstream_filename()
    programmer = platform.create_programmer()
    if args.load:
        programmer.load_bitstream(bitstream)
    if args.flash:
        programmer.flash(0, bitstream)


if __name__ == "__main__":
    main()
