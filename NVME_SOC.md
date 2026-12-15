# NVMe read-only disk endpoint SoC (Squirrel)

Date: 2026-11-30
Status: **Phases 0–2 run on hardware.** The image under test is the FT601
build: Linux enumerates the Squirrel as an NVMe drive backed by a plain disk
image on the USB host, at about 150 MB/s. Measurements are under
[Results](#results-2026-11-30). The ROM build, a small FAT12 image in the
bitstream, is still built by the default command and was brought up earlier.

`soc_nvme_squirrel.py` turns the LambdaConcept PCIe Screamer **Squirrel**
(XC7A35T) into a PCIe **NVMe controller**. A VexRiscv CPU runs the NVMe
protocol in firmware. With `--ft601` the sectors come from
`software/nvme_ft601_server.py`, which maps a disk image file, reads it into
memory with `--load`, or synthesizes a read-only ext4 volume from a file list
(`--files` / `--files-from`). Without `--ft601` the sectors come from a FAT12
image baked into the bitstream, 64 KiB by default. The `nvmeN` index is not
stable; find the drive by PCI address and by the model, `FPGA NVMe USB` or
`FPGA NVMe ROM`.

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
              = NVMe registers + doorbells           = fetch SQE/PRP, write CQEs
                (shared SRAM, host + CPU)                        │
                        │                                       │
                        └───────────────── VexRiscv ────────────┘
                                   │
              FT601 build: DiskReadDMA posts sector data (128-byte writes)
                           ▲
                           │  file bytes, payload words swapped back
                        FT601 link
                           ▲
                        server: a plain disk image, mapped (or --load),
                                or a synthetic ext4 built from files

              ROM build:   64 KiB FAT12 image in BRAM, read by the CPU
```

- **BAR0 target.** `LitePCIeWishboneBridge` maps host MMIO (BAR0) into a plain
  SRAM region (`nvme_regs`, 8 KiB) that the CPU also owns. NVMe register
  semantics (CAP/CC/CSTS, AQA/ASQ/ACQ, doorbells) are enforced entirely in
  firmware: the host writes land in SRAM, the CPU polls them, and the CPU writes
  CSTS back for the host to read. CAP/VS are pre-initialised in the bitstream.
- **Host-memory DMA.** `gateware/pcie_host_dma.py` (`PCIeHostDMA`) is a
  CPU-driven engine on a LitePCIe crossbar master port. It reads submission-queue
  entries and PRP lists from host memory and writes completion-queue entries
  back. On the ROM build it also writes the sector data, one DWORD per TLP.
  On the FT601 build `DiskReadDMA` writes the sector data and this engine does
  not. A burst read (one MRd for up to 32 dwords) fetches queue entries and
  PRP lists. Firmware reads every admin entry both ways, uses bursts on the IO
  path only after four in a row agreed, and not again after a fault. 64-bit
  host addressing is automatic (the packetizer picks MRd32/MRd64/MWr32/MWr64
  from `adr[32:]`).
- **MSI.** `LitePCIeMSI` raises one MSI (vector 0) per completion. In the ROM
  build firmware pulses the trigger (`nvme_irq`); in the FT601 build a gateware
  timer raises it a set number of cycles after the completion entry is written.
- **Disk image, ROM build only.** `gateware/disk_image.py` builds a
  dependency-free FAT12 volume (default 64 KiB) baked into a read-only BRAM
  region the CPU reads to serve blocks. The FT601 build has no disk ROM. The
  namespace size is whatever the server reports in HELLO, and the bytes are
  the file's own.

## Files

| File | Role |
|---|---|
| `soc_nvme_squirrel.py` | SoC top level. `--ft601` selects the USB disk; otherwise the FAT12 ROM |
| `gateware/pcie_host_dma.py` | `PCIeHostDMA`: CPU-driven host-memory read/write DMA |
| `gateware/disk_image.py` | FAT12 image builder + readback verifier + ROM-init helper |
| `software/soc_nvme/main.c` | NVMe controller firmware (no libc) |
| `software/soc_nvme/{Makefile,linker.ld}` | Firmware build (LiteX BIOS slot) |
| `test/test_pcie_host_dma.py` | Migen sim for the DMA engine (both directions) |
| `test/test_disk_image.py` | FAT12 build/parse self-check |
| `platforms/pcie_squirrel.py` | Board pinout (reused, unchanged) |

FT601 build only:

| File | Role |
|---|---|
| `gateware/disk_read_dma.py` | `DiskReadDMA`: sends READ headers, swaps payload words back, posts them to host memory |
| `gateware/ft601_link.py` | `FT601CpuLink`: byte-swaps every FT601 word. Headers are restored; payload is swapped again by `DiskReadDMA` |
| `gateware/ft601.py` | `FT601Sync` PHY (shared with the pcileech designs) |
| `software/nvme_ft601_server.py` | Host side: serves a mapped image, a resident `--load` image, or a synthetic ext4 built from files over the FT601 |
| `software/nvme_fpga_stat.py` | Read-path profile, fault record and tuning knobs, through the nvme driver |
| `test/test_disk_read_dma.py` | Migen sim for `DiskReadDMA`, including timeouts and cancels |
| `test/test_ft601_phy.py` | `FT601Sync` against a model of the chip that fills up |
| `test/test_host_dma_stack.py` | Host DMA through LitePCIe's packetizer, depacketizer and host model |
| `test/test_nvme_ft601_proto.py` | Server message packing and burst parsing |

## Memory map (device bus)

| Region | Base | Size | Notes |
|---|---:|---:|---|
| ROM (firmware) | `0x00000000` | 32 KiB | 7.2–7.4 KiB used in the FT601 build |
| SRAM (data/stack) | `0x10000000` | 16 KiB | includes 4 KiB identify scratch |
| `nvme_regs` (BAR0) | `0x20000000` | 8 KiB | host MMIO target + doorbells |
| `disk_image` | `0x30000000` | 64 KiB | ROM build only. FAT12 volume, read-only. Absent from the FT601 build |
| CSR | `0xf0000000` | 64 KiB | host_dma, pcie_msi, nvme_irq, pcie_phy, uart, timer. FT601 build also has disk_dma and the FT601 link |

### NVMe register offsets (within `nvme_regs`)

`CAP` 0x00, `VS` 0x08, `CC` 0x14, `CSTS` 0x1C, `AQA` 0x24, `ASQ` 0x28,
`ACQ` 0x30; doorbells (DSTRD=0): `SQ0TDBL` 0x1000, `CQ0HDBL` 0x1004,
`SQ1TDBL` 0x1008, `CQ1HDBL` 0x100C.

`CAP` advertises MQES=63, CQR=1, the NVM command set and 4 KiB pages.
`VS` = 1.4.0. `CAP.TO` is 1 on the FT601 bitstream, so Linux waits about a
second for the controller to become ready, and 32 on the ROM bitstream
(16 s). Identify advertises one namespace, 512-byte LBAs and MDTS = 32 KiB.
The model string is `FPGA NVMe USB` or `FPGA NVMe ROM`. On the FT601 build
the namespace is the image file, rounded up to whole blocks. On the ROM
build it is the baked image.

## Build

A machine with **Vivado** (and `riscv64-unknown-elf-gcc`) is required for the
bitstream:

```sh
source env.sh                     # or activate the venv
venv/bin/python soc_nvme_squirrel.py --ft601 --build
```

That is the build the measurements below were taken from. Outputs land in
`build/soc_nvme_ft601/` (`gateware/soc_nvme_ft601.bin`,
`software/bios/bios.bin`). The FAT12 ROM build is the same command without
`--ft601`, and its outputs land in `build/soc_nvme_squirrel/`. `--disk-size`
sets that image size; it does nothing for `--ft601`.

Without Vivado the design can still be checked (gateware Verilog, firmware
compile, CSR map):

```sh
venv/bin/python soc_nvme_squirrel.py --elaborate
venv/bin/python soc_nvme_squirrel.py --ft601 --elaborate
venv/bin/python test/test_pcie_host_dma.py
venv/bin/python test/test_disk_image.py
venv/bin/python test/test_nvme_ft601_proto.py
```

`test/test_disk_read_dma.py` and `test/test_ft601_phy.py` simulate the disk
engine and the PHY. Both take a few minutes.

The SoC `--load` flag loads the bitstream over JTAG, and `--flash` writes
the SPI flash. Neither is the server's `--load`, which reads the disk
image into RAM. On the test machine the flash step is `./program.sh`, and
it is not followed by a rescan in the same boot. See the bring-up below.

### CPU and wait options

Two independent switches trade size against speed. The defaults are the
smallest build.

| Option | Default | Other | Effect |
|---|---|---|---|
| `--cpu-variant` | `minimal` | `lite` | `lite` adds an instruction cache, bypassing and branch prediction: about 520 more LUTs and one more BRAM tile |
| `--timer-waits` | off | on | Firmware bounds its waits by time on `timer0` and not by spin counts: about 260 more bytes of firmware |

Spin counts are scaled per core (`CPU_SPIN_SCALE` in `soc_nvme_squirrel.py`),
so both wait modes work on both cores. `standard` and larger variants are
refused: they have a data cache, and the NVMe registers are RAM the host
writes behind the CPU's back.

### Resources on the XC7A35T

Placed utilization of the FT601 bitstream that is on the board: `--cpu-variant
lite --timer-waits`, with the payload swap in `DiskReadDMA`. Vivado 2021.2.
The part is an XC7A35T-FGG484-2.

| Resource | Used | Available | Use |
|---|---:|---:|---:|
| Slice LUTs | 6333 | 20800 | 30.4% |
| logic | 4874 | 20800 | 23.4% |
| distributed RAM | 1448 | 9600 | 15.1% |
| shift-register LUTs | 11 |  |  |
| Slice registers | 4822 | 41600 | 11.6% |
| Slices | 2286 | 8150 | 28.0% |
| Block RAM tiles | 45.5 | 50 | 91% |
| RAMB36 | 42 | 50 | 84% |
| RAMB18 | 7 | 100 | 7% |
| DSP slices | 0 | 90 | 0 |
| Bonded I/O | 48 | 250 | 19.2% |
| Output DDR registers | 35 | 250 | 14% |
| Global clock buffers | 9 | 32 | 28% |
| MMCM | 1 | 5 |  |
| PLL | 1 | 5 |  |
| GTP channel | 1 | 4 |  |
| PCIe hard block | 1 | 1 |  |

Every register is a flip-flop. The bonded I/O, the output DDR registers, the
GTP channel and the PCIe block are the placed pins and the hard IP, not
fabric that grew with the design. Block RAM is what the chip is short of.
The same build with the `minimal` CPU, from before the payload swap, used
5811 LUTs, 4561 registers and 44.5 block RAM tiles.

### Link rates

MB/s here is 1,000,000 bytes/s, the unit PCIe and FTDI use. A lane is
full-duplex; the figures are one direction. Multiply a PCIe column by the
link width.

PCIe, per lane. Theoretical is the rate after line coding, with no packet
overhead. The sustained column is what a long sequential copy usually
reaches with a large max payload: about 80% of theoretical on Gen1 and
Gen2, about 90% from Gen3 on. It is not a figure from the specification.

| Generation | Signaling | Theoretical | Sustained |
|---|---|---:|---:|
| Gen1 | 2.5 GT/s, 8b/10b | 250 MB/s | ~200 MB/s |
| Gen2 | 5 GT/s, 8b/10b | 500 MB/s | ~400 MB/s |
| Gen3 | 8 GT/s, 128b/130b | 985 MB/s | ~890 MB/s |
| Gen4 | 16 GT/s, 128b/130b | 1969 MB/s | ~1770 MB/s |
| Gen5 | 32 GT/s, 128b/130b | 3938 MB/s | ~3540 MB/s |
| Gen6 | 64 GT/s, PAM4, 242/256 FLIT | 7563 MB/s | |

This board links at **Gen2 x1**, 5 GT/s, so the theoretical ceiling is
500 MB/s in each direction. The host reports a max payload of 256 bytes.
`DiskReadDMA` writes 128-byte TLPs with a 4-dword header. On Gen2 the
framing around that TLP is 8 bytes, so 128 payload bytes take 152 bytes on
the link: 421 MB/s if the packets ran back to back, before skip ordered
sets and acknowledgement packets. The disk reads measured here are about
152 MB/s. That is the FT601 path, not the PCIe link.

FT601, in the 245 synchronous mode this board uses. The chip drives a
100 MHz clock and a 32-bit bus, which is the bursting rate in the FTDI
datasheet.

| Limit | Rate |
|---|---:|
| USB 3.0 line rate, 5 Gb/s after 8b/10b | 500 MB/s |
| FT601 FIFO burst, 32 bit at 100 MHz | 400 MB/s |
| FTDI's own 4 KB example, 150 idle cycles between bursts | 348 MB/s |
| A saturated one-way transfer, measured outside this project | ~350–370 MB/s |
| This disk, warm `dd` direct | ~152 MB/s |

The gap under 348 MB/s is the protocol. A round sends headers, then turns
the bus around for the payload, and the PHY stays in its write state for
up to 100 µs after the last header word before it can read.

## Hardware bring-up

The procedure that has been used on the test machine is in
[Bring-up on a host that is also the USB host](#bring-up-on-a-host-that-is-also-the-usb-host).
That host oopses if the FPGA is enumerated twice in one boot, so the steps
there apply to whatever bitstream is flashed, ROM or FT601. The UART on the
Squirrel has not been a reliable way to watch the firmware.

The ROM bitstream is the earlier test case. Its namespace is 64 KiB, its
model is `FPGA NVMe ROM`, and `dd` of the first 128 sectors must match
`build_fat12_image(64*1024)` from `gateware/disk_image.py`. The volume
contains `README.TXT`. The measurements in this file are not of that
bitstream.

## Known limitations / bring-up caveats

- **Host interop:** tested against the stock Linux `nvme` driver only (kernel
  6.8), Gen2 x1.
- **Throughput:** the ROM build moves block data one DWORD per TLP, which is
  slow and fine for its 64 KiB image. The FT601 build posts 128-byte writes
  from `DiskReadDMA` and is limited by the USB round trips, see below.
- **Host DMA and disk DMA never overlap.** An image that let the two engines
  run at the same time corrupted host memory, and that has not been
  root-caused. Firmware refuses host DMA while the disk engine is busy. This
  costs speed and must stay until the overlap is understood in simulation.
- **Timing:** setup and hold are met. Vivado still reports the constraints as
  not met, for one max-skew check of 7 ps between PIPECLK and USERCLK inside
  the PCIe hard block. Every build of this design has it.
- **The FT601 pins have no input delay constraints**, and TXE# is used
  unregistered.
- **UART:** the debug console on the Squirrel has not been reliable. The fault
  record and counters in log page 0xC0 are the tool to use.
- **64-bit host addressing** is implemented (endpoint `address_width=64`) but
  only simulation-verified; most test hosts will use sub-4 GiB buffers anyway.
- **PRP:** PRP1, a direct PRP2, or one PRP-list page. No PRP-list chaining.
  MDTS is 32 KiB, so a command never fills that page. SGL is not supported.
- **Interrupts:** single MSI vector (vector 0) shared by admin + IO queues; no
  MSI-X.
- **Read-only:** writes are rejected; one namespace; one IO queue pair.
- The generated Verilog shows one benign combinational-cycle warning inside the
  stock Xilinx S7 PCIe PHY rx datapath (broken by the hard-IP blackbox), common
  to all LitePCIe S7 designs.
- **BRAM budget:** see the table under Resources on the XC7A35T. The FT601
  build uses 44.5 of the 50 tiles with the `minimal` CPU and 45.5 with
  `lite`. That leaves little room for a larger ROM or more FIFO.

## FT601 backend

`python soc_nvme_squirrel.py --ft601 --build` is the same controller with the
disk ROM left out. Block data comes from `software/nvme_ft601_server.py`,
which serves a plain disk image over the FT601 (pipes `0x02` / `0x82`, the
same ones as `software/ft601.c`): it maps the image by default, reads it into
memory with `--load`, or synthesizes a read-only ext4 volume from a file list
(`--files PATH...` / `--files-from LIST`). The mapped file is not loaded and
not rewritten, so it can be larger than the machine's RAM. `--load` reads
it into memory instead, for a file small enough to stay resident so a test
does not take page faults and miss the 100 ms reply deadline. The `serving`
line says `mapped`, `resident`, or `synthetic: N files, M bytes`. A short
last block is zero-padded in the reply only. The message layout is a 16-byte
header (`magic 0x314D564E`, opcode, two arguments) documented at the top of
that server and in `software/soc_nvme/main.c`.

A synthetic volume needs no image file: its filesystem metadata is built in
memory from the file list and the file bytes are read from the sources on
demand, so the disk is served read-only:

```bash
# No image file: synthesize ext4 from the extracted installer set
venv/bin/python software/nvme_ft601_server.py \
    --files-from installer-files.txt --label INSTALLER
```

The banner for that mode is `serving ... synthetic: N files, M bytes`, and
the disk remains read-only (writes are rejected, as for the other modes).
`installer-files.txt` is a plain UTF-8 list, one path per line; blank lines
and `#` comments are skipped. `--size BYTES` (e.g. `8M`) fixes the volume
size instead of sizing it to fit, and `--label` sets the ext4 volume label.

The same synthetic mode is available from Python via `DiskServer`; the
positional image is optional when files are given:

```python
# with software/ on PYTHONPATH
from nvme_ft601_server import DiskServer

server = DiskServer(
    files=["installer.zip", "variant0.img", "variant1.img"],
    label="INSTALLER",
)
server.start()
# ... run NVMe traffic ...
server.stop()
```

`files` accepts one path or an iterable of paths; `files_from` reads the
same line-based list file; `size` accepts a byte count or a string like
`"8M"`; `label` sets the volume label. `DiskServer("disk.img", ...)` and
`DiskServer("disk.img", load=True)` keep their existing behavior.

DATA payload bytes are copied from the file as they are. The FT601 link
byte-swaps every word, and `DiskReadDMA` swaps each payload word back, so
the drive serves the file's own bytes. Header words are still byte-swapped
by the server and restored by the link. The server does not swap the
sectors.

Until the server has sent HELLO the controller leaves CSTS.RDY clear and
issues no host DMA. CAP.TO is 1 on this bitstream, so Linux waits about a
second, then drops the probe without submitting Identify. That is what keeps
a boot on a machine that is both the NVMe host and the USB host off the 60 s
admin timeout. The server uses libftd3xx if present, otherwise libusb on
interface 1, endpoints 0x02/0x82. Starting it and enumerating the FPGA is
the procedure in the next section, not a second rescan of a device that
has already been enumerated in this boot.

The ROM bitstream (`python soc_nvme_squirrel.py --build`, no `--ft601`) is
unchanged and remains the in-bitstream test case.

### Read path

Disk data does not pass through the CPU. Firmware takes up to eight read
commands per round (MDTS is 32 KiB), splits each along its PRP pages into
chunks of at most 4 KiB, and queues them in `DiskReadDMA` (64 slots). The
engine sends one READ header per chunk and an END per command, the server
answers every burst that has fully arrived in one USB transfer, and the
engine posts the payload to host memory as 128-byte Memory Writes. Payload
words have been byte-swapped by the link on the way in, and the engine
swaps them back before the write. Only the reply to the oldest outstanding
READ is written, anything else is skipped.
Completion entries and the MSI follow when the round's payload is written.

If replies are owed and no word arrives for 100 ms, the engine stops.
Firmware cancels the round, waits until the writer has ended the
packet it was in, and completes the commands with Data Transfer Error. Linux
retries that status up to five times, so an application sees a slow read and
no error.

### Gateware version query

`software/nvme_ft601_server.py --probe` prints which image is loaded and, for
the NVMe firmware, its build version: `nvme 2026-12-15-a1497ff*` on firmware
that supports opcode 11, or just `nvme` on an older image. PCILeech builds
print `pcileech` and are not queried. The version string is
`YYYY-MM-DD-<7-hex-git-hash>`, the date in UTC, with a trailing `*` when the
build was dirty (tracked files only — untracked files are ignored, since this
tree carries many unrelated ones).

The string comes from the firmware Makefile (`software/soc_nvme/Makefile`),
which computes `BUILD_VERSION` from `BUILD_DATE` (`date -u +%Y-%m-%d`),
`BUILD_HASH` (`git rev-parse --short=7 HEAD`) and a dirty marker from
`git status --porcelain --untracked-files=no`. All three are overridable with
`?=`, so a build can be reproduced or pinned. On the wire the query is a
4-word header `[magic, 11, cookie, 0]`; the firmware answers with an opcode-7
reply (status 0) whose payload words pack the ASCII string big-endian, four
bytes per dword, at most 32 characters.

The same probe is an importable API for applications that use `DiskServer`:

```python
# with software/ on PYTHONPATH
from nvme_ft601_server import DiskServer, probe_gateware_info

info = probe_gateware_info()          # connects, probes, disconnects
# or while a DiskServer is running:
info = server.probe()
print(info.kind, info.version)        # "pcileech None" or "nvme 2026-12-15-a1497ff*"
```

`probe_gateware_info()` returns a `GatewareInfo` named tuple with `kind`
(`"pcileech"` or `"nvme"`) and `version`. A PCILeech build always has
`version=None` — the 4.14 it reports is the PCILeech compatibility register,
not this gateware's build version — and old NVMe firmware that predates
opcode 11 also reports `version=None`. Called with a running `DiskServer` (or
through `server.probe()`), the answer comes from the version the server cached
at startup, so no second FT601 is opened and the live serving loop is not
touched; a stopped server, or no server, opens the chip, probes, and closes it
again. Pass `lib=` to name the FT601 library (defaults to the server's own,
else `libftd3xx.so`).

### Bring-up on a host that is also the USB host

On the test machine the server and the NVMe driver run on the same host.
Enumerating the device twice in one boot, or flashing and rescanning in the
same boot, has oopsed the kernel there. This sequence has worked every time:

1. With the device idle (not mounted, nothing in flight), remove it:
   `echo 1 > /sys/bus/pci/devices/<fpga>/remove`. Then flash
   (`./program.sh <bitstream.bin>`). Do not rescan.
2. Power-cycle the host. The boot probe ends with `Device not ready; aborting
   initialisation, CSTS=0x0` and leaves the device unbound.
3. Start `nvme_ft601_server.py <image>` — or
   `nvme_ft601_server.py --files-from installer-files.txt --label INSTALLER`
   for a synthetic volume — and wait for its `serving` line.
4. Remove the device again and rescan its bridge once:
   `echo 1 > /sys/bus/pci/devices/<bridge>/rescan`. Never the global rescan.

Find the device by PCI address and model (`FPGA NVMe USB`). The `nvmeN`
index changes between boots.

### Counters and fault record

`sudo software/nvme_fpga_stat.py` reads vendor log page 0xC0 through the
bound nvme driver: cycles per phase of the read path, the settings, and the
first failed round in words (which step, why, which command, what the engine
was waiting for). It also sets the three knobs: `--delay` (cycles from a
completion to its MSI, default 2000), `--chunk` (2048 or 4096 bytes per USB
read, default 4096) and `--batch` (commands per round, 1 to 8, default 8).

The server prints `odd burst` or `odd stray` with the raw words when a
header burst does not add up, and its recent transfers on SIGUSR1.

### Results (2026-11-30)

Squirrel (XC7A35T) in a Linux 6.8 host, Gen2 x1, FT601 on a USB3 port of the
same host, 1152 MiB image, `intel_iommu=off`. Server in Python over libusb.
These builds still swap payload words in the server. The mapped-image build
further down moves that swap into the FPGA.

Builds, all with the PHY fix below:

| Build | LUTs | FFs | BRAM tiles | Firmware | Setup slack | Hold slack |
|---|---:|---:|---:|---:|---:|---:|
| `minimal`, spin waits (default) | 5811 (27.9%) | 4561 | 44.5 | 7168 B | 0.389 ns | 0.023 ns |
| `lite`, spin waits | 6329 (30.4%) | 4822 | 45.5 | 7176 B | 0.452 ns | 0.009 ns |
| `lite`, timer waits | 6329 (30.4%) | 4822 | 45.5 | 7440 B | 0.448 ns | 0.009 ns |

`minimal` with timer waits elaborates and has not been built.

Speed of `lite` with timer waits, default knobs:

| Measurement | Result |
|---|---|
| `dd` direct, bs=1M, 256 MiB | 147–154 MB/s |
| Four `dd` direct in parallel | 152 MB/s in total |
| Buffered, read-ahead 128 KiB / 1024 KiB | 133 / 149 MB/s |
| `dd` direct, bs=4k / bs=32k | 18–19 / 71–85 MB/s |
| QD1 latency, median, 4 KiB / 32 KiB / 128 KiB | 370 / 517 / 1040 µs |
| Random compared reads from Python, 1 / 8 / 32 threads | 50 / 117 / 92 MB/s |

The whole device reads back equal to the image (SHA-256). The random-read
figures are limited by the Python test at 32 threads.

`minimal` measured 147–149 MB/s on the same `dd`, before the fixes of this
date. Firmware spends about 58 µs per 32 KiB command on `lite` and 84 µs on
`minimal`, but the round is dominated by the USB round trip, so the faster
core shows up as a few MB/s.

Knobs, `dd` direct bs=1M over 256 MiB, MB/s:

| Chunk | Batch 1 | Batch 2 | Batch 4 | Batch 8 |
|---|---:|---:|---:|---:|
| 2048 | 98 | 117–121 | 119–124 | 117–118 |
| 4096 | 102–103 | 122–125 | 146–154 | 147 |

The MSI delay does not change sequential speed between 0 and 8000 cycles.
At 8000 the 4 KiB rate drops from 19 to 11 MB/s.

The defaults sit on a plateau near 150 MB/s. The 50 MB/s target is met, the
200 MB/s one is not, and the knobs will not get there. What is left:

- After the last header word the PHY stays in its write state for up to
  100 µs before it can read the reply.
- One END per round in place of one per command, 16 commands per round with
  128 slots.
- Staging the next round while the payload of this one is written. Blocked
  on the overlap corruption under Known limitations.

### Mapped image

The payload swap now lives in `DiskReadDMA`, and the server maps the file
instead of loading and rewriting it. `lite` with timer waits rebuilt at
6333 LUTs (30.4%), 4822 registers, 45.5 BRAM tiles, firmware 7440 bytes,
setup slack 0.523 ns, hold slack 0.033 ns. The 7 ps skew inside the PCIe
hard block is unchanged.

Before the first read the server used 15 MB. The whole 1152 MiB image
hashes equal to the file, and a warm `dd` direct, bs=1M, reads at 152 MB/s.

The reply deadline is 100 ms. The first read, while the file's pages were
still on disk, missed it: 26 rounds failed and the engine gave up 16
times, the first of them on LBA 0 with no word received, 100 ms in and
after no good rounds. Linux retried, so the hashes match. One header burst
in that pass arrived with more READs than its END claimed. A following
256 MiB read, pages resident, added no faults and no odd bursts. An image
larger than RAM will hit the same deadline whenever a reply takes longer
than 100 ms.

`--load` keeps a smaller image resident from the start. On this 1152 MiB
file the server used 1.2 GB before the first read, and the 64 MiB hash
matched.

### The lost header word

Reads were failing about once in 600,000 rounds: one reply never came, the
engine timed out, and before the recovery fixes every read after that
failed too. The server log showed the cause. An END header arrived without
its last word, so the server took the next burst's magic for it and skipped
that burst's first READ. Another burst arrived without its first word.

`FT601Sync` puts a word on the pins two clock edges before the chip samples
it. When TXE# rose right behind a word, the PHY resent it only if another
word was already queued. The last word of a burst, with the FIFO empty
behind it, was lost. `test/test_ft601_phy.py` reproduces it with a model of
the chip, and also a word sent twice.

The PHY now resends whenever a word went out in the cycle before TXE# rose.
Compared random reads at 1, 8 and 32 threads, 120 runs on the old PHY and
180 on the fixed one. Rounds and commands count everything since boot:

| Image | Rounds | Commands | Engine timeouts | Odd bursts at the server | Wrong data | Failed reads |
|---|---:|---:|---:|---:|---:|---:|
| Recovery fixes, old PHY | 3.19 M | 9.36 M | 5 | 2 | 0 | 0 |
| Recovery fixes, fixed PHY | 4.37 M | 13.97 M | 0 | 0 | 0 | 0 |

The server only checked for odd bursts during the last 72 runs on the old
PHY. Three of the five timeouts fell in that time.

`gateware/ft601.py` is shared, so the pcileech designs get the same fix with
their next build. They have not been rebuilt or retested with it.
