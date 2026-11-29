#!/usr/bin/env python3
#
# NVMe read-only disk endpoint on the PCIe Screamer Squirrel (XC7A35T).
#
# Phase 0+1: the FPGA enumerates as a PCIe NVMe controller (class 0x010802) and
# a VexRiscv CPU runs the NVMe protocol in firmware, serving read commands from
# a FAT12 disk image baked into the bitstream.  Later phases swap the backing
# store for an FT601 bridge to a host application, then an SD card.
#
# Architecture:
#
#   host NVMe driver --PCIe x1--> S7PCIEPHY (NVMe class, MSI)
#                                      |
#                             LitePCIeEndpoint + crossbar
#                      +---------------+----------------+
#            BAR0 target (WishboneBridge)      host-memory DMA (PCIeHostDMA)
#            = NVMe regs + doorbells SRAM      = fetch SQE/PRP, write data+CQE
#                      |                                |
#                      +------------- VexRiscv ---------+
#                                     |        |
#                            disk image ROM   UART console
#
# No Vivado in this environment: elaborate with `--elaborate` (emits Verilog
# without a vendor toolchain); build the bitstream on a machine with Vivado.

import os
import argparse

from migen import *

from litex.soc.cores.clock import S7PLL
from litex.soc.integration.soc import SoCRegion
from litex.soc.integration.soc_core import SoCCore
from litex.soc.integration.builder import Builder as LiteXBuilder
from litex.soc.interconnect.csr import CSRStorage, CSRStatus, AutoCSR

from litepcie.phy.s7pciephy import S7PCIEPHY
from litepcie.core import LitePCIeEndpoint, LitePCIeMSI
from litepcie.frontend.wishbone import LitePCIeWishboneBridge

from gateware.pcie_host_dma import PCIeHostDMA
from gateware.disk_image import build_fat12_image, image_to_words

from platforms.pcie_squirrel import Platform


# Memory map (device bus addresses) --------------------------------------------------------------
NVME_REGS_BASE  = 0x2000_0000   # BAR0 target: NVMe controller registers + doorbells.
NVME_REGS_SIZE  = 0x0000_2000   # 8 KiB (covers doorbells for admin + a few IO queues).
DISK_IMAGE_BASE = 0x3000_0000   # CPU-readable ROM holding the disk image.
DEFAULT_DISK_SIZE = 64 * 1024   # 64 KiB FAT12 volume.


class Builder(LiteXBuilder):
    # Mirror soc_squirrel.py: install a custom no-libc BIOS and skip meson/libc.
    def add_software_package(self, name, src_dir=None):
        for index, (package_name, _) in enumerate(self.software_packages):
            if package_name == name:
                if src_dir is not None:
                    self.software_packages[index] = (name, src_dir)
                return
        super().add_software_package(name, src_dir)

    def _check_meson(self):
        pass


class _CRG(Module):
    def __init__(self, platform, sys_clk_freq):
        self.clock_domains.cd_sys = ClockDomain()
        sys_clk_100 = platform.request("clk100")
        self.submodules.pll = pll = S7PLL(speedgrade=-2)
        pll.register_clkin(sys_clk_100, 100e6)
        pll.create_clkout(self.cd_sys, sys_clk_freq)


def _nvme_regs_init():
    # Pre-load controller-read-only registers so the host sees sane values even
    # before firmware runs.  Firmware also writes these and drives CSTS.
    #   CAP  @0x00 : MQES=63, CQR=1, TO=32*500ms, DSTRD=0, CSS=NVM, MPSMIN/MAX=0.
    #   VS   @0x08 : 1.4.0
    init = [0] * (NVME_REGS_SIZE // 4)
    cap_lo = (63) | (1 << 16) | (32 << 24)   # 0x2001003F
    cap_hi = (1 << 5)                         # CSS bit37 (NVM command set)
    init[0x00 // 4] = cap_lo
    init[0x04 // 4] = cap_hi
    init[0x08 // 4] = 0x0001_0400             # VS 1.4.0
    return init


class NVMeIRQ(Module, AutoCSR):
    """Firmware-pulsed MSI source: write 1 to `send` to raise one MSI (vector 0)."""
    def __init__(self):
        self.send  = CSRStorage(1, description="Write 1 to generate one MSI (vector 0).")
        self.pulse = Signal()
        self.comb += self.pulse.eq(self.send.re & self.send.storage)


class SoCNVMeSquirrel(SoCCore):
    def __init__(self, platform, disk_image=None, endpoint_address_width=64):
        sys_clk_freq = int(100e6)

        SoCCore.__init__(self, platform, sys_clk_freq,
            cpu_type             = "vexriscv",
            cpu_variant          = "minimal",
            integrated_rom_size  = 0x8000,   # 32 KiB firmware ROM.
            integrated_sram_size = 0x4000,   # 16 KiB data/stack.
            uart_name            = "serial",
            uart_baudrate        = 115200,
            uart_rx_fifo_rx_we   = True,
            with_timer           = True,
            with_ctrl            = False,
            ident                = "NVMe Squirrel SoC",
        )

        # CRG --------------------------------------------------------------------------------
        self.submodules.crg = _CRG(platform, sys_clk_freq)

        # PCIe PHY (NVMe identity) -----------------------------------------------------------
        self.submodules.pcie_phy = pcie_phy = S7PCIEPHY(
            platform,
            platform.request("pcie_x1"),
            data_width = 64,
            bar0_size  = NVME_REGS_SIZE,
            msi_type   = "msi",
        )
        # NVMe: class 0x01 (mass storage) / 0x08 (NVM) / prog-if 0x02 (NVMe).
        pcie_phy.config["Class_Code_Base"]      = "01"
        pcie_phy.config["Class_Code_Sub"]       = "08"
        pcie_phy.config["Class_Code_Interface"] = "02"
        pcie_phy.config["Device_ID"]            = "0065"   # benign generic id.
        pcie_phy.config["Extended_Tag_Field"]   = "true"
        pcie_phy.config["Extended_Tag_Default"] = "true"

        # GTP placement + CDC false paths (same as soc_squirrel.py).
        platform.toolchain.pre_optimize_commands.append(
            "set_property LOC GTPE2_CHANNEL_X0Y2 [get_cells "
            "{{pcie_s7/inst/inst/gt_top_i/pipe_wrapper_i/pipe_lane[0]"
            ".gt_wrapper_i/gtp_channel.gtpe2_channel_i}}]"
        )
        # Keep the PCIe MMCM clocks asynchronous to the sys PLL. The sys clock
        # net is main_crg_clkout on current LiteX and main_clkout on the 2026-03
        # tree, so accept whichever exists instead of aborting implementation.
        # Doubled braces: LiteX runs this string through str.format().
        platform.toolchain.pre_placement_commands.append("\n".join([
            "set _pcie_clks [get_clocks -quiet main_s7pciephy_clkout*]",
            "set _sys_clks [get_clocks -quiet main_crg_clkout]",
            "if {{[llength $_sys_clks] == 0}} {{",
            "    set _sys_clks [get_clocks -quiet main_clkout]",
            "}}",
            "if {{[llength $_pcie_clks] && [llength $_sys_clks]}} {{",
            "    set_clock_groups -asynchronous -group $_pcie_clks -group $_sys_clks",
            "}}",
        ]))

        # Endpoint (TLP depacketizer/packetizer + crossbar) ----------------------------------
        self.submodules.pcie_endpoint = endpoint = LitePCIeEndpoint(
            pcie_phy,
            endianness           = "big",
            address_width        = endpoint_address_width,
            max_pending_requests = 4,
        )

        # BAR0 target -> NVMe register/doorbell SRAM -----------------------------------------
        self.add_ram("nvme_regs", NVME_REGS_BASE, NVME_REGS_SIZE,
                     contents=_nvme_regs_init(), mode="rw")
        self.submodules.pcie_bridge = LitePCIeWishboneBridge(
            endpoint, base_address=NVME_REGS_BASE)
        self.bus.add_master(name="pcie_mmio", master=self.pcie_bridge.wishbone)

        # Host-memory DMA (CPU-driven) -------------------------------------------------------
        self.submodules.host_dma = host_dma = PCIeHostDMA(endpoint, depth=1024)
        self.comb += [
            host_dma.requester_id.eq(pcie_phy.id),
            # Abandoned reads must clear the controller tag queue. See PCIeHostDMA.
            endpoint.crossbar.tlp_ctrl_rst.eq(host_dma.ctrl_rst),
        ]

        # MSI --------------------------------------------------------------------------------
        self.submodules.pcie_msi = pcie_msi = LitePCIeMSI()
        self.comb += pcie_msi.source.connect(pcie_phy.msi)
        self.submodules.nvme_irq = nvme_irq = NVMeIRQ()
        self.comb += pcie_msi.irqs[0].eq(nvme_irq.pulse)

        # Disk image ROM ---------------------------------------------------------------------
        if disk_image is None:
            disk_image = build_fat12_image(DEFAULT_DISK_SIZE)
        disk_words = image_to_words(disk_image)
        disk_size  = len(disk_words) * 4
        self.add_rom("disk_image", DISK_IMAGE_BASE, disk_size, contents=disk_words)

        # Firmware constants -----------------------------------------------------------------
        # NVME_REGS_BASE/_SIZE and DISK_IMAGE_BASE/_SIZE are auto-emitted from the
        # add_ram/add_rom region names; only the block size needs a manual define.
        self.add_constant("DISK_BLOCK_SIZE", 512)

    def check_bios_requirements(self):
        for mem in ["rom", "sram"]:
            if mem not in self.bus.regions:
                raise RuntimeError(f"custom BIOS needs {mem} region")


def main():
    parser = argparse.ArgumentParser(description="PCIe Screamer Squirrel NVMe endpoint SoC")
    parser.add_argument("--build",      action="store_true", help="Build bitstream (needs Vivado)")
    parser.add_argument("--elaborate",  action="store_true", help="Generate gateware Verilog only (no Vivado)")
    parser.add_argument("--load",       action="store_true", help="Load via JTAG")
    parser.add_argument("--flash",      action="store_true", help="Flash to SPI flash")
    parser.add_argument("--disk-size",  default=DEFAULT_DISK_SIZE, type=int, help="Disk image size (bytes)")
    args = parser.parse_args()

    platform = Platform()
    disk     = build_fat12_image(args.disk_size)
    soc      = SoCNVMeSquirrel(platform, disk_image=disk)
    soc.build_name = "soc_nvme_squirrel"

    builder = Builder(soc, output_dir="build/soc_nvme_squirrel", csr_csv="test/soc_nvme_csr.csv")
    builder.software_packages = []
    builder.software_libraries = []

    fw_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "software", "soc_nvme")
    builder.add_software_package("bios", fw_dir)

    if args.elaborate:
        # Emit the gateware sources (Verilog) + software without the vendor
        # toolchain.  Disable the build-log tee (it spawns helper threads that
        # some sandboxes forbid); it only mirrors stdout to a log file.
        import contextlib
        import litex.soc.integration.builder as _b
        _b.build_log_context = lambda *a, **k: contextlib.nullcontext()
        builder.build(run=False, build_name=soc.build_name)
        return

    builder.build(run=args.build, build_name=soc.build_name)

    if args.load:
        prog = platform.create_programmer()
        prog.load_bitstream(os.path.join(builder.gateware_dir, soc.build_name + ".bit"))
    if args.flash:
        prog = platform.create_programmer()
        prog.flash(0, os.path.join(builder.gateware_dir, soc.build_name + ".bin"))


if __name__ == "__main__":
    main()
