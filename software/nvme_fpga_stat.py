#!/usr/bin/env python3
"""Read-path profile and MSI delay of the FPGA NVMe (FT601 build).

The firmware counts sys clock cycles per phase of its read path and returns
them in vendor log page 0xC0. Three vendor features tune it: 0xC0 is the
delay between a completion entry and its MSI, 0xC1 the bytes asked for per
USB read, 0xC2 how many commands are staged per round. All of it goes through
the kernel's admin passthrough, so the nvme driver stays bound. Needs root.

    nvme_fpga_stat.py                       print the counters and settings
    nvme_fpga_stat.py --delay 2000          set the MSI delay (cycles)
    nvme_fpga_stat.py --chunk 4096          bytes per USB read, 2048 or 4096
    nvme_fpga_stat.py --batch 8             commands per round, 1..8
    nvme_fpga_stat.py -- dd if=... of=...   profile one command

The device is found by PCI address, never by nvmeN index.
"""

import argparse
import ctypes
import fcntl
import glob
import mmap
import os
import struct
import subprocess
import sys

NVME_IOCTL_ADMIN_CMD = 0xC0484E41
# opcode, flags, rsvd, nsid, cdw2, cdw3, metadata, addr, metadata_len,
# data_len, cdw10..cdw15, timeout_ms, result
PASSTHRU = struct.Struct("<BBHIIIQQIIIIIIIIII")

OP_GET_LOG = 0x02
OP_SET_FEATURES = 0x09
OP_GET_FEATURES = 0x0A
PROF_LOG_ID = 0xC0
IRQ_DELAY_FID = 0xC0
CHUNK_FID = 0xC1
BATCH_FID = 0xC2
PROF_MAGIC = 0x464F5250
LOG_WORDS = 34

# A round of reads that ended in a transfer error. The driver retries those
# commands, so a fault can pass without an I/O error on the host.
FAULT_STEPS = {
    1: "queueing the first command",
    2: "waiting for a header burst to leave",
    3: "queueing a later command",
    4: "waiting for the payload",
}
FAULT_CAUSES = {
    1: "the engine gave up on a reply",
    2: "the firmware's own wait ran out",
    3: "the host stopped the controller",
}
RX_STATES = ("hunting for a header", "at the opcode", "at the LBA",
             "at the block count", "inside a payload")
TX_STATES = ("idle", "sending a READ header", "sending END")
PCIE_STATES = ("idle", "planning a packet", "waiting for a low dword",
               "waiting for a high dword", "offering a beat", "closing a packet")

# How the firmware fetches queue entries and PRP lists: one request per
# dword until bursts have passed its self-check, then one request per read.
BURST_STATES = ("not trusted yet", "in use", "switched off after a fault")

PHASES = (
    "fetch submission entries",
    "decode + PRP list",
    "push first command",
    "header bursts + push rest",
    "payload (USB + PCIe)",
    "completion entries",
)


def find_ctrl(pci):
    """Return /dev/nvmeN for the controller at `pci`, checked by model."""
    names = glob.glob(f"/sys/bus/pci/devices/{pci}/nvme/nvme*")
    if len(names) != 1:
        raise SystemExit(f"no nvme controller bound at {pci}")
    with open(os.path.join(names[0], "model")) as f:
        model = f.read().strip()
    if "FPGA NVMe" not in model:
        raise SystemExit(f"{pci} is {model!r}, not the FPGA NVMe")
    return "/dev/" + os.path.basename(names[0])


def admin(fd, opcode, cdw10=0, cdw11=0, nsid=0, addr=0, data_len=0):
    cmd = bytearray(PASSTHRU.pack(opcode, 0, 0, nsid, 0, 0, 0, addr, 0,
                                  data_len, cdw10, cdw11, 0, 0, 0, 0, 5000, 0))
    status = fcntl.ioctl(fd, NVME_IOCTL_ADMIN_CMD, cmd)
    if status:
        raise SystemExit(f"admin opcode {opcode:#x} failed, status {status:#x}")
    return PASSTHRU.unpack(cmd)[-1]


def read_profile(fd):
    # A page of its own: the log is written by DMA and must not share one.
    page = mmap.mmap(-1, mmap.PAGESIZE)
    try:
        addr = ctypes.addressof(ctypes.c_char.from_buffer(page))
        admin(fd, OP_GET_LOG, cdw10=PROF_LOG_ID | ((LOG_WORDS - 1) << 16),
              nsid=0xFFFFFFFF, addr=addr, data_len=4 * LOG_WORDS)
        words = struct.unpack_from(f"<{LOG_WORDS}I", page)
    finally:
        addr = None
        page.close()
    if words[0] != PROF_MAGIC:
        raise SystemExit(f"no profile page (got {words[0]:#010x}); old firmware?")
    return {
        "hz": words[1],
        "now": words[2],
        "delay": words[3],
        "rounds": words[4],
        "commands": words[5],
        "phases": words[6:6 + len(PHASES)],
        "chunk": words[12],
        "batch": words[13],
        "burst": words[14],
        "burst_reads": words[15],
        "burst_passes": words[16],
        "burst_faults": words[17],
        "timer_waits": words[18],
        "spin_scale": words[19],
        "fault_rounds": words[20],
        "fault_first": words[21:28],
        "engine_fault": words[28:33],
        "engine_faults": words[33],
    }


def waits_line(prof):
    if prof["timer_waits"]:
        return "waits bounded by timer0"
    if prof["spin_scale"] == 0:
        return "waits bounded by spin counts (image does not say more)"
    return f"waits bounded by spin counts x{prof['spin_scale']}"


def _one_hot(bits, names):
    hits = [name for i, name in enumerate(names) if bits >> i & 1]
    return hits[0] if len(hits) == 1 else f"? ({bits:#b})"


def fault_lines(prof):
    """What the image recorded about failed rounds, as lines of text."""
    rounds, engine = prof["fault_rounds"], prof["engine_faults"]
    if not rounds and not engine:
        return ["transfer faults: none"]
    lines = [f"transfer faults: {rounds} rounds failed, the engine gave up "
             f"{engine}{'+' if engine == 0xFFFF else ''} times"]
    if rounds:
        what, status, cycles, before, at, blocks, words0 = prof["fault_first"]
        us = 1e6 / prof["hz"]
        ago = ((prof["now"] - at) & 0xFFFFFFFF) / prof["hz"]
        lines.append(
            f"  first failed round: {FAULT_STEPS.get(what & 15, '?')}, "
            f"{FAULT_CAUSES.get(what >> 4 & 15, '?')}")
        lines.append(
            f"    command {(what >> 8 & 15) + 1} of {what >> 12 & 15}, "
            f"{what >> 16} chunks in the round, {cycles * us / 1000:.3f} ms into it, "
            f"after {before} good rounds")
        lines.append(
            f"    engine status {status:#x}; {ago:.1f} s ago if the cycle "
            f"counter has not wrapped ({2 ** 32 / prof['hz']:.0f} s)")
    f0, f1, f2, want_lba, last_lba = prof["engine_fault"]
    if f0 >> 31:
        wptr, iptr, rxptr, rptr = (f0 >> shift & 63 for shift in (0, 6, 12, 18))
        count = f0 >> 24 & 127
        lines.append(
            f"  engine at its first fault: {count} chunks queued, "
            f"{(wptr - iptr) & 63} headers not sent, "
            f"{(iptr - rxptr) & 63} replies owed, "
            f"{(rxptr - rptr) & 63} received but not all written")
        lines.append(
            f"    receive side {_one_hot(f1 & 31, RX_STATES)}, "
            f"{f1 >> 20 & 0x7FF} payload words still owed for the chunk")
        lines.append(
            f"    waiting for the reply to LBA {want_lba}; the last DATA header "
            f"that came was for LBA {last_lba}")
        if rounds:
            # Only meaningful if the engine's first fault is the one that
            # failed the first round, which it is unless the firmware's own
            # wait ran out before.
            chunks = what >> 16
            whole = 4 * chunks + 128 * blocks
            came = ((f2 & 0xFFFFF) - words0) & 0xFFFFF
            lines.append(
                f"    {came} USB words came in that round; all its replies are "
                f"{whole} ({chunks} headers, {blocks} blocks), {whole - came} short")
        lines.append(
            f"    header side {_one_hot(f1 >> 5 & 7, TX_STATES)}"
            f"{', burst on the wire' if f1 >> 14 & 1 else ''}; "
            f"writer {_one_hot(f1 >> 8 & 63, PCIE_STATES)}, "
            f"{f2 >> 20 & 0x7FF} words in its FIFO")
        flags = [name for bit, name in (
            (15, "a USB word was waiting"), (16, "USB took headers"),
            (17, "FIFO had room"), (18, "FIFO held a word"),
            (19, "PCIe port ready")) if f1 >> bit & 1]
        lines.append(f"    at that moment: {', '.join(flags) or 'nothing ready'}")
    return lines


def burst_line(prof):
    state = BURST_STATES[prof["burst"]] if prof["burst"] < len(BURST_STATES) else "?"
    return (f"burst reads {state}: {prof['burst_reads']} done, self-check "
            f"{prof['burst_passes']} passed, {prof['burst_faults']} faults")


def report(before, after):
    def delta(a, b):
        return (b - a) & 0xFFFFFFFF

    us = 1e6 / after["hz"]
    cmds = delta(before["commands"], after["commands"])
    rounds = delta(before["rounds"], after["rounds"])
    wall = delta(before["now"], after["now"]) * us
    print(f"commands {cmds}  rounds {rounds}  MSI delay {after['delay']} cycles  "
          f"chunk {after['chunk']}  batch {after['batch']}")
    print(burst_line(after))
    print(waits_line(after))
    print("\n".join(fault_lines(after)))
    if not cmds:
        return
    spent = [delta(a, b) * us for a, b in zip(before["phases"], after["phases"])]
    total = sum(spent)
    print(f"{'phase':<28}{'us/command':>12}{'share':>8}")
    for name, t in zip(PHASES, spent):
        print(f"{name:<28}{t / cmds:>12.1f}{100 * t / total:>7.1f}%")
    print(f"{'read path total':<28}{total / cmds:>12.1f}")
    # The cycle counter wraps every 2^32 cycles (43 s at 100 MHz).
    print(f"{'wall clock between samples':<28}{wall / cmds:>12.1f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pci", default="0000:16:00.0", help="PCI address of the FPGA")
    ap.add_argument("--delay", type=int, help="set the MSI delay in sys clock cycles")
    ap.add_argument("--chunk", type=int, choices=(2048, 4096), help="bytes per USB read")
    ap.add_argument("--batch", type=int, choices=range(1, 9), help="commands staged per round")
    ap.add_argument("command", nargs="*", help="command to profile (after --)")
    args = ap.parse_args()

    fd = os.open(find_ctrl(args.pci), os.O_RDWR)
    try:
        if args.delay is not None:
            if not 1 <= args.delay < (1 << 20):
                raise SystemExit("delay must be 1..1048575 cycles")
            admin(fd, OP_SET_FEATURES, cdw10=IRQ_DELAY_FID, cdw11=args.delay)
        if args.chunk is not None:
            admin(fd, OP_SET_FEATURES, cdw10=CHUNK_FID, cdw11=args.chunk)
        if args.batch is not None:
            admin(fd, OP_SET_FEATURES, cdw10=BATCH_FID, cdw11=args.batch)
        if args.command:
            before = read_profile(fd)
            rc = subprocess.call(args.command)
            report(before, read_profile(fd))
            return rc
        else:
            prof = read_profile(fd)
            print(f"MSI delay {prof['delay']} cycles, chunk {prof['chunk']} bytes, "
                  f"batch {prof['batch']}; {prof['commands']} commands "
                  f"in {prof['rounds']} rounds")
            print(burst_line(prof))
            print(waits_line(prof))
            print("\n".join(fault_lines(prof)))
            for name, cycles in zip(PHASES, prof["phases"]):
                print(f"{name:<28}{cycles:>12} cycles")
        return 0
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(main())
