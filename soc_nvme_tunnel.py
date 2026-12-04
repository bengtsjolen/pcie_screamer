#!/usr/bin/env python3
#
# NVMe disk plus the FT601 memory tunnel, on the PCIe Screamer Squirrel.
#
# Same CPU, endpoint and disk engine as soc_nvme_squirrel.py. Opcode 6 on the
# disk pipe is steered to Ft601Tunnel, which issues the memory TLP and sends
# opcode 7 back. The disk-only top does not include this path.

import os
import argparse

from gateware.ft601 import FT601Sync
from gateware.ft601_link import FT601CpuLink
from gateware.disk_read_dma import DiskReadDMA
from gateware.ft601_tunnel import Ft601Tunnel

from soc_nvme_squirrel import Builder, CPU_SPIN_SCALE, SoCNVMeSquirrel
from platforms.pcie_squirrel import Platform


class SoCNVMeTunnel(SoCNVMeSquirrel):
    def _connect_ft601(self, platform, endpoint, pcie_phy):
        self.submodules.usb_phy = FT601Sync(
            platform.request("usb_fifo"), dw=32,
            # Once a reply word is waiting, keep reading the command for
            # this many cycles before turning around. 16384 cycles is one
            # full read FIFO. The deadline still fires, so a command
            # larger than the FIFO cannot pin the PHY in read. Disk
            # bursts hold read themselves and are not cut by this.
            timeout=16384,
            # Disk replies are a handful of words and still leave immediately.
            # 2048 words is 8 KiB in front of the chip, so a PCIe gap does
            # not flush a short packet. Deeper than this does not fit the
            # XC7A35T next to the stream buffer.
            read_fifo_depth=16384, write_fifo_depth=2048)
        self.submodules.ft601 = cpu_link = FT601CpuLink(self.usb_phy)
        self.submodules.disk_dma = disk_dma = DiskReadDMA(endpoint)
        self.submodules.tunnel = tunnel = Ft601Tunnel(endpoint)
        self.comb += [
            # Abandoned reads must clear the controller tag queue.
            endpoint.crossbar.tlp_ctrl_rst.eq(self.host_dma.ctrl_rst | tunnel.ctrl_rst),
            cpu_link.steer_en.eq(1),
            cpu_link.dma_grant.eq(disk_dma.active & ~tunnel.hold),
            cpu_link.dma_tx_data.eq(disk_dma.usb_tx_data),
            cpu_link.dma_tx_valid.eq(disk_dma.usb_tx_valid),
            disk_dma.usb_tx_ready.eq(cpu_link.dma_tx_ready),
            disk_dma.usb_rx_data.eq(cpu_link.dma_rx_data),
            disk_dma.usb_rx_valid.eq(cpu_link.dma_rx_valid),
            cpu_link.dma_rx_ready.eq(disk_dma.usb_rx_ready),
            disk_dma.requester_id.eq(pcie_phy.id),
            tunnel.requester_id.eq(pcie_phy.id),
            cpu_link.pcie_id.eq(pcie_phy.id),
            tunnel.disk_active.eq(disk_dma.active),
            tunnel.disk_at_header.eq(disk_dma.at_header),
            tunnel.rx_data.eq(cpu_link.ext_rx_data),
            tunnel.rx_valid.eq(cpu_link.ext_rx_valid),
            cpu_link.ext_rx_ready.eq(tunnel.rx_ready),
            cpu_link.ext_disk_rx_data.eq(tunnel.disk_rx_data),
            cpu_link.ext_disk_rx_valid.eq(tunnel.disk_rx_valid),
            tunnel.disk_rx_ready.eq(cpu_link.ext_disk_rx_ready),
            cpu_link.ext_cpu_rx_data.eq(tunnel.cpu_rx_data),
            cpu_link.ext_cpu_rx_valid.eq(tunnel.cpu_rx_valid),
            tunnel.cpu_rx_ready.eq(cpu_link.ext_cpu_rx_ready),
            cpu_link.ext_tx_data.eq(tunnel.tx_data),
            cpu_link.ext_tx_valid.eq(tunnel.tx_valid),
            tunnel.tx_ready.eq(cpu_link.ext_tx_ready),
            tunnel.cpu_tx_data.eq(cpu_link.tx.storage),
            tunnel.cpu_tx_valid.eq(cpu_link.tx.re),
            cpu_link.ext_cpu_tx_ready.eq(tunnel.cpu_tx_ready),
            # Disk payloads must not be torn. A tunnel command is not held:
            # the read timeout above is what lets a slice of it land before
            # the reply takes the bus.
            self.usb_phy.hold_read.eq(disk_dma.active),
        ]


def main():
    parser = argparse.ArgumentParser(description="NVMe disk with an FT601 memory tunnel")
    parser.add_argument("--build", action="store_true", help="Build bitstream (needs Vivado)")
    parser.add_argument("--elaborate", action="store_true", help="Generate gateware Verilog only (no Vivado)")
    parser.add_argument("--load", action="store_true", help="Load via JTAG")
    parser.add_argument("--flash", action="store_true", help="Flash to SPI flash")
    parser.add_argument("--cpu-variant", default="minimal", choices=sorted(CPU_SPIN_SCALE),
                        help="VexRiscv variant: minimal is smaller, lite is faster (default: minimal)")
    parser.add_argument("--timer-waits", action="store_true",
                        help="Firmware bounds its waits by timer0 time and not by spin counts")
    args = parser.parse_args()

    platform = Platform()
    soc = SoCNVMeTunnel(platform, backend="ft601",
                        cpu_variant=args.cpu_variant, timer_waits=args.timer_waits)
    soc.build_name = "soc_nvme_tunnel"
    out_dir = "build/soc_nvme_tunnel"
    csr_csv = "test/soc_nvme_tunnel_csr.csv"

    builder = Builder(soc, output_dir=out_dir, csr_csv=csr_csv)
    builder.software_packages = []
    builder.software_libraries = []
    fw_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "software", "soc_nvme")
    builder.add_software_package("bios", fw_dir)

    if args.elaborate:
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
