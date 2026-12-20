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
from litex.soc.cores.icap import ICAP
from litex.soc.integration.soc_core import SoCCore
from litex.soc.integration.builder import Builder as LiteXBuilder
from litepcie.phy.s7pciephy import S7PCIEPHY
from litepcie.core import LitePCIeEndpoint, LitePCIeMSI
from litepcie.frontend.wishbone import LitePCIeWishboneBridge

from gateware.pcie_host_dma import PCIeHostDMA
from gateware.disk_image import build_fat12_image, image_to_words
from gateware.ft601 import FT601Sync
from gateware.ft601_link import FT601CpuLink
from gateware.disk_read_dma import DiskReadDMA
from gateware.nvme_irq import NVMeIRQ
from gateware.wb_readonly import WishboneWriteBlock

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
    def __init__(self, platform, sys_clk_freq, with_usb=False):
        self.clock_domains.cd_sys = ClockDomain()
        sys_clk_100 = platform.request("clk100")
        self.submodules.pll = pll = S7PLL(speedgrade=-2)
        pll.register_clkin(sys_clk_100, 100e6)
        pll.create_clkout(self.cd_sys, sys_clk_freq)

        # FT601 provides its own 100 MHz clock. Leave it out of reset even when
        # the PCIe link is down, so the server can attach before the host enumerates.
        if with_usb:
            self.clock_domains.cd_usb = ClockDomain()
            usb_clk = platform.request("usb_fifo_clock")
            platform.add_period_constraint(usb_clk, 1e9/100e6)
            self.comb += [
                self.cd_usb.clk.eq(usb_clk),
                self.cd_usb.rst.eq(0),
            ]


def _nvme_regs_init(ready_timeout=32):
    # Pre-load controller-read-only registers so the host sees sane values even
    # before firmware runs.  Firmware also writes these and drives CSTS.
    #   CAP  @0x00 : MQES=63, CQR=1, TO in 500 ms units, DSTRD=0, CSS=NVM.
    #   VS   @0x08 : 1.4.0
    # Linux waits (TO+1)*500 ms for CSTS.RDY. The ROM image sets RDY at once,
    # so 16 s is only slack. The FT601 image stays not-ready until the server
    # sends HELLO, and a long TO is exactly the boot stall we have to avoid.
    init = [0] * (NVME_REGS_SIZE // 4)
    cap_lo = (63) | (1 << 16) | ((ready_timeout & 0xff) << 24)
    cap_hi = (1 << 5)                         # CSS bit37 (NVM command set)
    init[0x00 // 4] = cap_lo
    init[0x04 // 4] = cap_hi
    init[0x08 // 4] = 0x0001_0400             # VS 1.4.0
    return init


# VexRiscv variants the firmware can run on, and how much sooner each gets
# through a spin count than "minimal", the core the counts were tuned on.
# "lite" adds an instruction cache, bypassing and branch prediction. It has
# no data cache, which matters: the NVMe registers are RAM the host writes
# behind the CPU's back, and a cached read of a doorbell would be stale.
# The factor is deliberately on the high side. A delay that runs long is
# harmless, one that runs short is not.
CPU_SPIN_SCALE = {
    "minimal": 1,
    "lite":    4,
}


class SoCNVMeSquirrel(SoCCore):
    def __init__(self, platform, disk_image=None, endpoint_address_width=64,
                 backend="rom", cpu_variant="minimal", timer_waits=False):
        if backend not in ("rom", "ft601"):
            raise ValueError(f"unknown disk backend {backend!r}")
        if cpu_variant not in CPU_SPIN_SCALE:
            raise ValueError(f"unsupported CPU variant {cpu_variant!r}")
        sys_clk_freq = int(100e6)

        SoCCore.__init__(self, platform, sys_clk_freq,
            cpu_type             = "vexriscv",
            cpu_variant          = cpu_variant,
            integrated_rom_size  = 0x8000,   # 32 KiB firmware ROM.
            integrated_sram_size = 0x4000,   # 16 KiB data/stack.
            uart_name            = "serial",
            uart_baudrate        = 115200,
            uart_rx_fifo_rx_we   = True,
            with_timer           = True,
            with_ctrl            = False,
            ident                = "NVMe Squirrel FT601" if backend == "ft601" else "NVMe Squirrel SoC",
        )

        # CRG --------------------------------------------------------------------------------
        self.submodules.crg = _CRG(platform, sys_clk_freq, with_usb=(backend == "ft601"))

        # ICAP reload. `r` on the UART writes IPROG, which configures the
        # FPGA again from the SPI bitstream. That clears a wedged crossbar
        # or USB session in the fabric without the JTAG programmer.
        self.submodules.icap = icap = ICAP()
        icap.add_timing_constraints(platform, sys_clk_freq, self.crg.cd_sys.clk)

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
        ] + ([
            "set _usb_clks [get_clocks -quiet -of_objects [get_ports usb_fifo_clock]]",
            "if {{[llength $_usb_clks] && [llength $_sys_clks]}} {{",
            "    set_clock_groups -asynchronous -group $_usb_clks -group $_sys_clks",
            "}}",
        ] if backend == "ft601" else [])))

        # Endpoint (TLP depacketizer/packetizer + crossbar) ----------------------------------
        # The whole TLP datapath (depacketizer, packetizer, crossbar and its master-path
        # tag/reorder controller) is synchronous to `sys` and is reset only by the SoC's
        # one-shot `sys_rst`.  A host reboot / PERST# / hot reset / link drop does NOT
        # assert `sys_rst`: the PCIe hard IP is reset and the pcie-domain CDC FIFOs are
        # flushed, but any TLP that was mid-flight leaves the sys-domain dispatch latches
        # (`stream.Dispatcher.sel_locked`, `stream.Status.ongoing`) and FSMs (depacketizer /
        # packetizer / BAR0 Wishbone target) wedged, so later BAR0 reads get no completion
        # (host sees all-ones -> nvme ENODEV).  Wrap the endpoint and the BAR0 bridge in
        # ResetInserter and hold them in reset while the link is down, so a host reset
        # clears the stale target state without reconfiguring the FPGA and without touching
        # the CPU / FT601 / nvme_regs / PCIe config space.
        self.submodules.pcie_endpoint = endpoint = ResetInserter()(LitePCIeEndpoint(
            pcie_phy,
            endianness           = "big",
            address_width        = endpoint_address_width,
            max_pending_requests = 4,
        ))

        # BAR0 target -> NVMe register/doorbell SRAM -----------------------------------------
        self.add_ram("nvme_regs", NVME_REGS_BASE, NVME_REGS_SIZE,
                     contents=_nvme_regs_init(1 if backend == "ft601" else 32),
                     mode="rw")
        self.submodules.pcie_bridge = pcie_bridge = ResetInserter()(LitePCIeWishboneBridge(
            endpoint, base_address=NVME_REGS_BASE))
        # CAP/CAP_HI/VS are read-only register words.  A host BAR write to them
        # is turned into a read at the bridge output, so it cannot overwrite
        # the identity registers (while still getting a normal bus ack).
        self.submodules.pcie_mmio_guard = pcie_mmio_guard = WishboneWriteBlock(
            tuple((NVME_REGS_BASE >> 2) + i for i in (0, 1, 2)))
        self.comb += pcie_bridge.wishbone.connect(pcie_mmio_guard.sink)
        self.bus.add_master(name="pcie_mmio", master=pcie_mmio_guard.source)

        # Link-down reset (sys domain): `_link_status.fields.status` is the hard IP's
        # `user_lnk_up` resynchronized into `sys` (see S7PCIEPHY.add_resync).  Hold the
        # endpoint and BAR0 bridge in reset whenever the link is down so the next link-up
        # starts from a clean datapath.
        self.comb += [
            endpoint.reset.eq(~pcie_phy._link_status.fields.status),
            pcie_bridge.reset.eq(~pcie_phy._link_status.fields.status),
        ]

        # Host-memory DMA (CPU-driven) -------------------------------------------------------
        self.submodules.host_dma = host_dma = PCIeHostDMA(endpoint, depth=1024)
        self.comb += host_dma.requester_id.eq(pcie_phy.id)

        # MSI --------------------------------------------------------------------------------
        self.submodules.pcie_msi = pcie_msi = LitePCIeMSI()
        self.comb += pcie_msi.source.connect(pcie_phy.msi)
        self.submodules.nvme_irq = nvme_irq = NVMeIRQ(delay=2000)
        self.comb += pcie_msi.irqs[0].eq(nvme_irq.pulse)

        # Disk backing store -----------------------------------------------------------------
        if backend == "ft601":
            self._connect_ft601(platform, endpoint, pcie_phy)
            self.add_constant("DISK_BACKEND_FT601", 1)
        else:
            # Abandoned reads must clear the controller tag queue. See PCIeHostDMA.
            self.comb += endpoint.crossbar.tlp_ctrl_rst.eq(self.host_dma.ctrl_rst)
            if disk_image is None:
                disk_image = build_fat12_image(DEFAULT_DISK_SIZE)
            disk_words = image_to_words(disk_image)
            disk_size  = len(disk_words) * 4
            self.add_rom("disk_image", DISK_IMAGE_BASE, disk_size, contents=disk_words)

        # Firmware constants -----------------------------------------------------------------
        # NVME_REGS_BASE/_SIZE and DISK_IMAGE_BASE/_SIZE are auto-emitted from the
        # add_ram/add_rom region names; only the block size needs a manual define.
        self.add_constant("DISK_BLOCK_SIZE", 512)
        # How firmware bounds its waits: spin counts stretched for the core,
        # or time on timer0. See "Bounded waits" in software/soc_nvme/main.c.
        self.add_constant("WAIT_SPIN_SCALE", CPU_SPIN_SCALE[cpu_variant])
        if timer_waits:
            self.add_constant("WAIT_TIMER", 1)

    def _connect_ft601(self, platform, endpoint, pcie_phy):
        """Disk-only FT601 path. A subclass can replace this."""
        # Abandoned reads must clear the controller tag queue. See PCIeHostDMA.
        self.comb += endpoint.crossbar.tlp_ctrl_rst.eq(self.host_dma.ctrl_rst)
        # TX holds one command of READ headers plus END (16*4 + 4 words,
        # with margin). RX holds the payload stream while PCIe drains it.
        self.submodules.usb_phy = FT601Sync(
            platform.request("usb_fifo"), dw=32, timeout=256,
            read_fifo_depth=16384, write_fifo_depth=128)
        self.submodules.ft601 = cpu_link = FT601CpuLink(self.usb_phy)
        self.submodules.disk_dma = disk_dma = DiskReadDMA(endpoint)
        self.comb += [
            cpu_link.dma_grant.eq(disk_dma.active),
            cpu_link.dma_tx_data.eq(disk_dma.usb_tx_data),
            cpu_link.dma_tx_valid.eq(disk_dma.usb_tx_valid),
            disk_dma.usb_tx_ready.eq(cpu_link.dma_tx_ready),
            disk_dma.usb_rx_data.eq(cpu_link.dma_rx_data),
            disk_dma.usb_rx_valid.eq(cpu_link.dma_rx_valid),
            cpu_link.dma_rx_ready.eq(disk_dma.usb_rx_ready),
            disk_dma.requester_id.eq(pcie_phy.id),
            cpu_link.pcie_id.eq(pcie_phy.id),
            self.usb_phy.hold_read.eq(disk_dma.active),
        ]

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
    parser.add_argument("--ft601",      action="store_true",
                        help="Back the disk with an image served over FT601")
    parser.add_argument("--disk-size",  default=DEFAULT_DISK_SIZE, type=int, help="Disk image size (bytes)")
    parser.add_argument("--cpu-variant", default="minimal", choices=sorted(CPU_SPIN_SCALE),
                        help="VexRiscv variant: minimal is smaller, lite is faster (default: minimal)")
    parser.add_argument("--timer-waits", action="store_true",
                        help="Firmware bounds its waits by timer0 time and not by spin counts")
    args = parser.parse_args()

    cpu = dict(cpu_variant=args.cpu_variant, timer_waits=args.timer_waits)
    platform = Platform()
    if args.ft601:
        soc = SoCNVMeSquirrel(platform, backend="ft601", **cpu)
        soc.build_name = "soc_nvme_ft601"
        out_dir = "build/soc_nvme_ft601"
        csr_csv = "test/soc_nvme_ft601_csr.csv"
    else:
        soc = SoCNVMeSquirrel(platform, disk_image=build_fat12_image(args.disk_size), **cpu)
        soc.build_name = "soc_nvme_squirrel"
        out_dir = "build/soc_nvme_squirrel"
        csr_csv = "test/soc_nvme_csr.csv"

    builder = Builder(soc, output_dir=out_dir, csr_csv=csr_csv)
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
