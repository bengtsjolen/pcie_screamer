# NVMe read-only disk endpoint SoC (Squirrel)

Date: 2026-11-28
Status: **Phase 0+1 implemented**, elaboration- and simulation-verified; hardware
bring-up pending (no Vivado in the dev environment).

`soc_nvme_squirrel.py` turns the LambdaConcept PCIe Screamer **Squirrel**
(XC7A35T) into a PCIe **NVMe controller** that the host enumerates as a real
NVMe drive (`/dev/nvme0n1`). A VexRiscv CPU runs the NVMe protocol in firmware
and serves read commands from a small FAT12 disk image baked into the bitstream.

This is the device/endpoint side of NVMe (the opposite role from the existing
pcileech/`tlp_dma` builds, which make the FPGA a DMA *master* reading host
memory). It reuses the same board, PCIe hard IP, and LiteX/LitePCIe stack.

## Phase roadmap

| Phase | Backing store | Status |
|---|---|---|
| 0 | — (enumerate as NVMe) | ✅ done |
| 1 | FAT12 image in the bitstream (BRAM ROM) | ✅ done |
| 2 | Host application over FT601 (Python) | ✅ `--ft601` |
| 3 | SD card / other storage (litesdcard) | ⬜ later |

The CPU-firmware architecture was chosen precisely because it makes Phases 2–3
a matter of swapping the backing-store accessor, not re-architecting.

## Architecture

```text
host NVMe driver ── PCIe Gen2 x1 ──▶ S7PCIEPHY  (class 0x010802, MSI)
                                          │
                                 LitePCIeEndpoint + crossbar
                        ┌─────────────────┴──────────────────┐
              BAR0 target (WishboneBridge)          host-memory DMA (PCIeHostDMA)
              = NVMe registers + doorbells           = fetch SQE/PRP, write data+CQE
                (shared SRAM, host + CPU)                        │
                        │                                       │
                        └───────────────── VexRiscv ────────────┘
                                   │                 │
                        disk image ROM (BRAM)   UART debug console
```

- **BAR0 target.** `LitePCIeWishboneBridge` maps host MMIO (BAR0) into a plain
  SRAM region (`nvme_regs`, 8 KiB) that the CPU also owns. NVMe register
  semantics (CAP/CC/CSTS, AQA/ASQ/ACQ, doorbells) are enforced entirely in
  firmware: the host writes land in SRAM, the CPU polls them, and the CPU writes
  CSTS back for the host to read. CAP/VS are pre-initialised in the bitstream.
- **Host-memory DMA.** `gateware/pcie_host_dma.py` (`PCIeHostDMA`) is a
  CPU-driven engine on a LitePCIe crossbar master port. It reads submission-queue
  entries and PRP lists from host memory and writes read data and completion-queue
  entries back. One DWORD per TLP (simple and correct); 64-bit host addressing is
  automatic (the packetizer picks MRd32/MRd64/MWr32/MWr64 from `adr[32:]`).
- **MSI.** `LitePCIeMSI` + a firmware-pulsed trigger (`nvme_irq`) raise one MSI
  (vector 0) after each completion.
- **Disk image.** `gateware/disk_image.py` builds a dependency-free FAT12 volume
  (default 64 KiB) baked into a read-only BRAM region the CPU reads to serve
  blocks.

## Files

| File | Role |
|---|---|
| `soc_nvme_squirrel.py` | SoC top level (CRG, VexRiscv, PHY, endpoint, BAR0 bridge, DMA, MSI, disk ROM) |
| `gateware/pcie_host_dma.py` | `PCIeHostDMA`: CPU-driven host-memory read/write DMA |
| `gateware/disk_image.py` | FAT12 image builder + readback verifier + ROM-init helper |
| `software/soc_nvme/main.c` | NVMe controller firmware (no libc) |
| `software/soc_nvme/{Makefile,linker.ld}` | Firmware build (LiteX BIOS slot) |
| `test/test_pcie_host_dma.py` | Migen sim for the DMA engine (both directions) |
| `test/test_disk_image.py` | FAT12 build/parse self-check |
| `platforms/pcie_squirrel.py` | Board pinout (reused, unchanged) |

## Memory map (device bus)

| Region | Base | Size | Notes |
|---|---:|---:|---|
| ROM (firmware) | `0x00000000` | 32 KiB | ~3 KiB used |
| SRAM (data/stack) | `0x10000000` | 16 KiB | includes 4 KiB identify scratch |
| `nvme_regs` (BAR0) | `0x20000000` | 8 KiB | host MMIO target + doorbells |
| `disk_image` | `0x30000000` | 64 KiB | FAT12 volume, read-only |
| CSR | `0xf0000000` | 64 KiB | host_dma, pcie_msi, nvme_irq, pcie_phy, uart, timer |

### NVMe register offsets (within `nvme_regs`)

`CAP` 0x00, `VS` 0x08, `CC` 0x14, `CSTS` 0x1C, `AQA` 0x24, `ASQ` 0x28,
`ACQ` 0x30; doorbells (DSTRD=0): `SQ0TDBL` 0x1000, `CQ0HDBL` 0x1004,
`SQ1TDBL` 0x1008, `CQ1HDBL` 0x100C.

`CAP` advertises MQES=63, CQR=1, TO=16 s, NVM command set, 4 KiB pages;
`VS` = 1.4.0. Identify advertises 1 namespace, 512-byte LBAs, MDTS = 32 KiB.

## Build

A machine with **Vivado** (and `riscv64-unknown-elf-gcc`) is required for the
bitstream:

```sh
source env.sh                     # or activate the venv
venv/bin/python soc_nvme_squirrel.py --build
```

Outputs land in `build/soc_nvme_squirrel/` (`gateware/soc_nvme_squirrel.bit`
and `.bin`, `software/bios/bios.bin`).

Without Vivado you can still validate the design end-to-end (gateware Verilog +
firmware compile + CSR/memory map), which is what CI does here:

```sh
venv/bin/python soc_nvme_squirrel.py --elaborate
venv/bin/python test/test_pcie_host_dma.py
venv/bin/python test/test_disk_image.py
```

Flash / load use the existing board flow (`platform.create_programmer()`), e.g.
`--load` (JTAG) or `--flash` (SPI).

## Hardware bring-up and test plan

1. Flash the bitstream, then rescan PCIe (or reboot the host).
2. Debug console on the FT4232H channel-B UART:
   ```sh
   picocom -b 115200 /dev/ttyUSB1
   ```
   Expect `NVMe Squirrel controller`, `blocks=0x00000080`, and periodic
   `cc=/csts=/link=` heartbeats.
3. On the host:
   ```sh
   lspci -nn | grep -i nvme          # class 0108, our device id
   sudo nvme list                    # /dev/nvme0n1, 64 KiB
   sudo dd if=/dev/nvme0n1 bs=512 count=128 | sha256sum
   sudo mount -o ro /dev/nvme0n1 /mnt && cat /mnt/README.TXT
   ```
   The `dd` hash must match the baked image; `gateware/disk_image.py`
   reproduces it (`build_fat12_image(64*1024)`).

## Known limitations / bring-up caveats

- **Not yet run on hardware** here (no Vivado). The host interop (whether the
  stock Linux `nvme` driver is fully satisfied by this minimal Identify set) is
  the main open risk and is expected to need iteration on Identify fields.
- **Throughput:** the DMA engine issues one TLP per DWORD — correctness-first,
  slow. A burst MWr/MRd engine can drop in behind the same CSR/buffer interface
  later. Fine for Phase-1 functional reads.
- **64-bit host addressing** is implemented (endpoint `address_width=64`) but
  only simulation-verified; most test hosts will use sub-4 GiB buffers anyway.
- **PRP:** supports PRP1 + direct PRP2 + a single PRP-list page (≤ MDTS = 32 KiB,
  ≤ 512 pages); no PRP-list chaining. SGL is not supported (PRP only).
- **Interrupts:** single MSI vector (vector 0) shared by admin + IO queues; no
  MSI-X.
- **Read-only:** writes are rejected; one namespace; one IO queue pair.
- The generated Verilog shows one benign combinational-cycle warning inside the
  stock Xilinx S7 PCIe PHY rx datapath (broken by the hard-IP blackbox), common
  to all LitePCIe S7 designs.
- **BRAM budget:** disk image 64 KiB ≈ 16 RAMB36; with the PCIe hard IP, CPU
  memories, and `nvme_regs`, the estimate is comfortably under the XC7A35T's 50
  tiles, but confirm after a real build and shrink `--disk-size` if needed.

## FT601 backend

`python soc_nvme_squirrel.py --ft601 --build` is the same controller with the
disk ROM left out. Block data comes from `software/nvme_ft601_server.py`,
which serves an image file over the FT601 (pipes `0x02` / `0x82`, the same
ones as `software/ft601.c`). The message layout is a 16-byte header
(`magic 0x314D564E`, opcode, two arguments) documented at the top of that
server and in `software/soc_nvme/main.c`.

Until the server has sent HELLO the controller leaves CSTS.RDY clear and
issues no host DMA. CAP.TO is 1 on this bitstream, so Linux waits about a
second, then drops the probe without submitting Identify. That is what keeps
a boot on a machine that is both the NVMe host and the USB host off the 60 s
admin timeout. Start the server (it uses libftd3xx if present, otherwise
libusb on interface 1, endpoints 0x02/0x82), then rescan the Squirrel's bridge.

Disk data does not pass through the CPU. `DiskReadDMA` queues the chunks
and posts them to host memory as 128-byte Memory Writes. At most two FT601
reads are outstanding, in 2 KiB chunks, because a longer run of headers
holds the bus until the payload times out. A 64 MiB direct read of this
path measured 5.3 MB/s and matched the image. The earlier one-word path
measured 1.3 MB/s. The target is still 50 MB/s, and closer to 200 MB/s if
the payload stream does not turn around between chunks.

The ROM bitstream (`python soc_nvme_squirrel.py --build`, no `--ft601`) is
unchanged and remains the in-bitstream test case.
