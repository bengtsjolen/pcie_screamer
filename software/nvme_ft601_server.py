#!/usr/bin/env python3
"""Serve a disk image to the Squirrel NVMe endpoint over FT601.

The FPGA stays not-ready until this process has sent HELLO, and it issues no
host DMA before that. With CAP.TO = 1 the driver's ready-wait is about a
second, so a boot with no server does not reach the 60 s admin timeout.
Start the server, then rescan the Squirrel's bridge.

Wire format, both directions, little-endian uint32 words. A message is a
4-word header and, for DATA, ``b`` blocks of 512 bytes after it.

    word0  magic 0x314D564E ('NVM1')
    word1  opcode
    word2  a
    word3  b

    1 HELLO  host → FPGA   a = block count, b = 512
    2 READ   FPGA → host   a = LBA,         b = block count (1..8)
    3 DATA   host → FPGA   a = LBA,         b = block count, then the bytes
    4 ERROR  host → FPGA   a = LBA,         b = reason
    5 END    FPGA → host   a = how many READs were in this burst, b = 0
    6 TUNNEL host → FPGA   a = cookie,      b = payload words, then the beats
                         of one or more PCILeech TLPs. Bit 18 of a flags
                         word ends that TLP. Completion dwords come back
                         in TLP order, then a REPLY whose dword count is 0.
    7 REPLY  FPGA → host   a = cookie
                         b = (status << 24) | dword count, then the dwords
    8 STREAM host → FPGA   a = cookie,      b = dword count, then address
                         low and address high. The FPGA sends b data dwords
                         and then a REPLY whose dword count is 0.
    9 REG    host → FPGA   a = cookie,      b = payload words, then the
                         logical words of one or more PCILeech command or
                         config frames. The CPU answers with REPLY, one
                         dword per read. ``--udpraw PORT`` takes the raw
                         FT601 bytes of those frames, sends this opcode,
                         and writes the reply back as FT601 read records.
                         A memory read is opcode 6 instead. Its
                         completions are sent as TLPs: status nibble
                         0 marks a dword, with FIRST and LAST set on
                         the ends, which is what LeechCore assembles.
                         The inactivity-timer arm that every read sends
                         is not answered: a marker of its own is what
                         the next read returns on, before the completions.

TUNNEL is one PCILeech TLP, sent only while no disk burst is outstanding.
Each PCILeech beat is a data dword followed by a flags dword: 0x77 in bits
31:24, type 0 in bits 17:16, and bit 18 set on the last beat. The FPGA turns
a memory read or write into PCIe requests and answers with REPLY. status
is 0 on success, 1 if the frame is malformed, 2 if the TLP is not a
dword-aligned memory read or write of 1..32 dwords, and 3 if the
completion failed. A write's dword count is 0. ``--tunnel ADDR:PORT``
listens for one local client; the framing on that socket is little-endian
cookie, nwords, words, and the answer is cookie, status, nwords, words.
A request whose first word is ``0x5354524D`` is opcode 8 instead: cookie,
dword count, address low, address high, and the answer is cookie, status,
count, and the first dword.

``--udp6 PORT`` and ``--udp8 PORT`` each open one UDP socket. A bare port
binds 0.0.0.0; ``ADDR:PORT`` binds that address. Opcode 6 is one
datagram of cookie, nwords, words, which has to fit in a single datagram.
Its reply is one or more datagrams of cookie, status, total dwords,
dword offset, count, then that many data dwords, at most 1400 data bytes
each. Opcode 8 is one datagram of cookie, count, address low, address
high, and one reply datagram of cookie, status, count, first dword.

One NVMe command is a burst of READ headers followed by END. The server
reads that whole burst, then writes every DATA reply in one transfer so
the payload pipe does not turn around between chunks. If a second burst
has already arrived, its replies go out in the same transfer. HELLO is
sent at start, again as soon as a relay client disconnects, and again
after 20 s of silence, so a reboot of the bitstream is picked up without
restarting this process. It is not resent on every idle poll: the FPGA
only drains the OUT fifo from its main loop, and the firmware prints a
line on the UART for every HELLO it sees.
A failed USB write is retried; it does not kill the process, or the probe
sits out the admin timeout. If the FT601 drops off the bus (libusb -4),
the handle is closed and the process waits for 0403:601f, then opens it
again and sends HELLO. The session command is not retried in a loop.

libftd3xx is used when it loads. Otherwise the server talks to the FT601
directly with libusb: interface 1, bulk OUT 0x02 and bulk IN 0x82.

The image file is a plain disk image. It is mapped, not loaded, so it can
be larger than the machine's RAM. ``--load`` reads it into memory instead,
for a file small enough to stay resident so a test does not take page
faults. DATA payload bytes are copied from the file as they are. The FPGA
byte-swaps each payload word; this process does not. Headers are still
byte-swapped per word on the way out, and the FPGA link swaps those back,
so a header uint32 here is the same uint32 in firmware.

Usage:
    software/nvme_ft601_server.py disk.img
    software/nvme_ft601_server.py --load disk.img
    software/nvme_ft601_server.py --udp6 7786 --udp8 7788 disk.img
    software/nvme_ft601_server.py --udpraw 28474 disk.img
    software/nvme_ft601_server.py --relay 28475 disk.img
    software/nvme_ft601_server.py --probe

Another program can claim and release the same chip::

    server = DiskServer("disk.img", relay=28475)
    server.start()
    server.stop()

Or serve a synthetic ext4 volume built from files, with no image file::

    server = DiskServer(files=["installer.zip", "variant0.img"],
                        label="INSTALLER", relay=28475)
    server.start()
    server.stop()
"""

import atexit
import argparse
import array
import collections
import ctypes
import json
import mmap
import os
import select
import signal
import socket
import struct
import sys
import threading
import time
import traceback
import zlib
from typing import NamedTuple, Optional

from synthetic_ext4 import SyntheticExt4, parse_size

MAGIC = 0x314D564E
OP_HELLO = 1
OP_READ = 2
OP_DATA = 3
OP_ERROR = 4
OP_END = 5
OP_TUNNEL = 6
OP_REPLY = 7
OP_STREAM = 8
OP_REG = 9
OP_RELOAD = 10
OP_VERSION = 11
# Beat words, not TLPs. A message holds as many TLPs as fit in this.
TUNNEL_MAX_WORDS = 1 << 20
STREAM_MAX_DWORDS = 4 << 20
# A stream request on the tunnel socket starts with this word, then cookie,
# dword count, address low, address high. A normal request starts with the cookie.
STREAM_MSG = 0x5354524D
ST_OK = 0
ST_BAD = 1
ST_UNSUP = 2
ST_PCIE = 3
BLOCK = 512
MAX_BLOCKS = 8
HEADER = struct.Struct("<IIII")
# The same four words in the byte order the FT601 OUT pipe wants.
WIRE_HEADER = struct.Struct(">IIII")
# The gateware pads an idle IN stream with this word. It is inserted on the
# pins, after the CPU-link byte swap, so either order can show up.
_PAD_A = 0x66665555
_PAD_B = 0x55556666
_PAD_A_BYTES = _PAD_A.to_bytes(4, sys.byteorder)
_PAD_B_BYTES = _PAD_B.to_bytes(4, sys.byteorder)
# One burst is at most 32 READs of 8 blocks. The reply buffer holds eight,
# which is how many commands the firmware stages in one round.
BURST_BYTES = 32 * (HEADER.size + MAX_BLOCKS * BLOCK)
OUT_BYTES = 8 * BURST_BYTES
HELLO_PERIOD = 20.0      # seconds of silence before HELLO is repeated
STALE_BURST = 1.0        # seconds before a burst with no END is given up
STATS_IDLE = 0.5         # seconds of silence that end a run of writes
STATS_MIN_WRITES = 16    # shorter runs are not worth a log line
RECENT_WRITES = 8192     # reply transfers remembered for SIGUSR1, a few seconds

SERVE_PROFILE_ENV = "NVME_SERVE_PROFILE"
_TRUE_FLAGS = ("1", "true", "on", "yes")


def serve_profile_enabled(env=None):
    """True only when NVME_SERVE_PROFILE requests opt-in timing output."""
    env = os.environ if env is None else env
    return str(env.get(SERVE_PROFILE_ENV, "")).strip().lower() in _TRUE_FLAGS


APP_INFO_RESOURCE = "app_info.json"


def _app_info_candidates():
    here = os.path.dirname(os.path.abspath(__file__))
    yield os.path.join(here, "..", "resources", "base", APP_INFO_RESOURCE)
    yield os.path.join(os.path.dirname(sys.executable), APP_INFO_RESOURCE)
    yield os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])),
                       APP_INFO_RESOURCE)
    yield os.path.join(os.path.dirname(sys.executable), "resources", "base",
                       APP_INFO_RESOURCE)
    yield os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])),
                       "resources", "base", APP_INFO_RESOURCE)
    yield os.path.join(os.getcwd(), "src", "main", "resources", "base",
                       APP_INFO_RESOURCE)


def server_commit(path=None):
    """Short commit hash baked into app_info.json at package build time."""
    paths = [path] if path is not None else _app_info_candidates()
    for candidate in paths:
        try:
            with open(candidate, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError, TypeError):
            continue
        if isinstance(data, dict):
            commit = data.get("commit")
            if isinstance(commit, str) and commit.strip():
                return commit.strip()
    return "unknown"


TURNAROUND_THRESHOLDS = (0.010, 0.100, 0.500, 1.000)
SLOW_TURNAROUND_S = 0.100


class ServeProfile:
    """Aggregate timings for one disk-serve run.

    Built only when NVME_SERVE_PROFILE is on; the normal path never touches it.
    """

    def __init__(self, clock=time.perf_counter, commit=None):
        self._clock = clock
        self._start = clock()
        self.commit = server_commit() if commit is None else commit
        self.bytes = 0
        self.writes = 0
        self.bursts = 0
        self.reads = 0
        self.blocks = 0
        self.sizes = collections.Counter()
        self.data_blocks = 0
        self.meta_blocks = 0
        self.zero_blocks = 0
        self.preads = 0
        self.pread_bytes = 0
        self.pread_s = 0.0
        self.prefetch_calls = 0
        self.prefetch_bytes = 0
        self.prefetch_s = 0.0
        self.prefetch_failures = 0
        self.prefetch_error = None
        self.pack_s = 0.0
        self.write_s = 0.0
        self.wait_s = 0.0
        self.turnaround_n = 0
        self.turnaround_s = 0.0
        self.turnaround_max_s = 0.0
        self.turnaround_over = [0] * len(TURNAROUND_THRESHOLDS)
        self._activity_start = None
        self._activity_last = None

    def note_activity_start(self, when=None):
        if self._activity_start is None:
            self._activity_start = self._clock() if when is None else when

    def note_pack(self, seconds):
        self.pack_s += seconds

    def note_reads(self, reads):
        for _lba, count in reads:
            self.reads += 1
            self.blocks += count
            self.sizes[count] += 1

    def note_pread(self, seconds, nbytes):
        self.preads += 1
        self.pread_bytes += nbytes
        self.pread_s += seconds
        self.data_blocks += 1

    def note_prefetch(self, seconds, nbytes):
        self.prefetch_calls += 1
        self.prefetch_bytes += nbytes
        self.prefetch_s += seconds

    def note_prefetch_failed(self, seconds, error):
        self.prefetch_failures += 1
        self.prefetch_s += seconds
        if self.prefetch_error is None:
            if isinstance(error, BaseException):
                name = type(error).__name__
                message = str(error)
                self.prefetch_error = (
                    f"{name}: {message}" if message else name
                )
            else:
                self.prefetch_error = str(error)

    def note_meta_block(self):
        self.meta_blocks += 1

    def note_zero_block(self):
        self.zero_blocks += 1

    def note_wait(self, seconds):
        self.wait_s += seconds

    def note_write(self, seconds, nbytes, bursts, when=None):
        self.writes += 1
        self.write_s += seconds
        self.bytes += nbytes
        self.bursts += bursts
        self._activity_last = self._clock() if when is None else when

    def note_turnaround(self, seconds, pack_s=None, write_s=None,
                        nbytes=None, bursts=None):
        self.turnaround_n += 1
        self.turnaround_s += seconds
        if seconds > self.turnaround_max_s:
            self.turnaround_max_s = seconds
        for index, threshold in enumerate(TURNAROUND_THRESHOLDS):
            if seconds > threshold:
                self.turnaround_over[index] += 1
        if seconds >= SLOW_TURNAROUND_S:
            print(
                f"serve slow turnaround: t={self._clock() - self._start:.3f}s "
                f"turnaround={seconds * 1000:.1f}ms "
                f"pack={(pack_s or 0.0) * 1000:.1f}ms "
                f"write={(write_s or 0.0) * 1000:.1f}ms "
                f"bytes={nbytes or 0} bursts={bursts or 0}",
                flush=True)

    def report(self):
        duration = max(self._clock() - self._start, 1e-9)
        rate = self.bytes / duration / 1e6
        if self._activity_start is None or self._activity_last is None:
            active_window = 0.0
        else:
            active_window = max(self._activity_last - self._activity_start, 0.0)
        active_rate = (self.bytes / active_window / 1e6
                       if active_window > 0 else 0.0)
        busy = self.pack_s + self.write_s
        busy_rate = self.bytes / busy / 1e6 if busy > 0 else 0.0
        avg_ms = (self.turnaround_s * 1000 / self.turnaround_n
                  if self.turnaround_n else 0.0)
        sizes = ",".join(f"{count}:{self.sizes[count]}"
                         for count in sorted(self.sizes))
        return (
            "serve profile:\n"
            f"  commit={self.commit}\n"
            f"  bytes={self.bytes} writes={self.writes} bursts={self.bursts} "
            f"reads={self.reads} blocks={self.blocks} sizes={sizes}\n"
            f"  blocks: data_blocks={self.data_blocks} "
            f"meta_blocks={self.meta_blocks} zero_blocks={self.zero_blocks} "
            f"preads={self.preads} pread_bytes={self.pread_bytes}\n"
            f"  prefetch: calls={self.prefetch_calls} "
            f"bytes={self.prefetch_bytes} "
            f"time={self.prefetch_s * 1000:.3f}ms "
            f"failures={self.prefetch_failures} "
            f"error={self.prefetch_error or 'none'}\n"
            f"  wall: duration={duration:.3f}s MB/s={rate:.2f}\n"
            f"  active: window={active_window:.3f}s MB/s={active_rate:.2f}\n"
            f"  host_busy: total={busy * 1000:.3f}ms MB/s={busy_rate:.2f} "
            f"pack={self.pack_s * 1000:.3f}ms "
            f"pread={self.pread_s * 1000:.3f}ms "
            f"write={self.write_s * 1000:.3f}ms\n"
            f"  wait={self.wait_s * 1000:.3f}ms "
            f"turnaround_avg={avg_ms:.1f}ms "
            f"turnaround_max={self.turnaround_max_s * 1000:.1f}ms\n"
            "  turnaround_over: "
            + " ".join(f">{threshold * 1000:.0f}ms={count}"
                       for threshold, count
                       in zip(TURNAROUND_THRESHOLDS, self.turnaround_over)))


def _on_wire(blob):
    """Byte-swap every word.

    The FT601 presents the first USB byte on data[7:0], and the gateware
    swaps the word before the CPU sees it. Swapping here too makes a
    logical little-endian uint32 on this side the same uint32 in firmware.
    """
    if len(blob) % 4:
        raise ValueError("FT601 transfer is not a whole number of words")
    out = bytearray(len(blob))
    for i in range(0, len(blob), 4):
        out[i:i + 4] = blob[i:i + 4][::-1]
    return bytes(out)

PIPE_OUT = 0x02
PIPE_IN = 0x82
FT_OPEN_BY_INDEX = 0x10


def swap_words(blob):
    """Byte-swap every 32-bit word. The result is what _on_wire used to build per batch."""
    words = array.array("I")
    words.frombytes(blob)
    words.byteswap()
    return words.tobytes()


# Zeros for the padded tail of a short file. The file itself is not written.
_ZERO = bytes(MAX_BLOCKS * BLOCK)


class DiskImage:
    """A disk image mapped from its file, in the file's own byte order.

    Nothing is read until a reply copies it, and the file is not modified.
    The size served is a whole number of 512-byte blocks; a short last block
    is zero-padded. The map occupies address space of the file's size, not
    RAM: pages come in as they are served, so the image can be larger than
    memory.
    """

    kind = "mapped"

    def __init__(self, path):
        self.path = path
        self._file = open(path, "rb")
        self.file_size = self._file.seek(0, 2)
        if self.file_size <= 0:
            self._file.close()
            raise SystemExit(f"{path} is empty")
        self._map = mmap.mmap(self._file.fileno(), 0, access=mmap.ACCESS_READ)
        # A core dump of this process would otherwise include the whole image.
        if hasattr(self._map, "madvise"):
            self._map.madvise(mmap.MADV_DONTDUMP)
        self.view = memoryview(self._map)
        self.size = (self.file_size + BLOCK - 1) // BLOCK * BLOCK

    def __len__(self):
        return self.size

    def close(self):
        self.view.release()
        self._map.close()
        self._file.close()


def open_image(path):
    return DiskImage(path)


def load_image(path):
    """Read the whole image into memory, in the file's own byte order.

    Padded up to a whole block. This is for a file small enough to stay
    resident, so a test does not take page faults. The default is to map.
    """
    with open(path, "rb") as f:
        data = f.read()
    if not data:
        raise SystemExit(f"{path} is empty")
    if len(data) % BLOCK:
        data += bytes(BLOCK - (len(data) % BLOCK))
    return data


def _put_payload(out, n, image, start, nbytes):
    """Copy `nbytes` of the image at `start` into `out`, byte for byte.

    The FPGA byte-swaps these words. A `DiskImage` or plain-bytes image is
    zero-padded here when its tail is short; a `read_into` image pads its own
    short tail. The file is not modified.
    """
    if isinstance(image, DiskImage):
        src, limit = image.view, image.file_size
    elif hasattr(image, "read_into"):
        image.read_into(out, n, start, nbytes)
        return
    else:
        src, limit = image, len(image)
    end = start + nbytes
    if end <= limit:
        out[n:n + nbytes] = src[start:end]
        return
    have = max(0, limit - start)
    if have:
        out[n:n + have] = src[start:start + have]
    out[n + have:n + nbytes] = _ZERO[:nbytes - have]


def pack_hello(nblocks):
    return HEADER.pack(MAGIC, OP_HELLO, nblocks, BLOCK)


def pack_reload():
    return HEADER.pack(MAGIC, OP_RELOAD, 0, 0)


def pack_version(cookie=0):
    return HEADER.pack(MAGIC, OP_VERSION, cookie & 0xFFFFFFFF, 0)


def _tlp_len(fmt_type, nwords):
    """First TLP dword, Xilinx byte order: fmt/type in the low byte."""
    return ((nwords & 0xFF) << 24) | (((nwords >> 8) & 0x3) << 16) | (fmt_type & 0xFF)


def _tlp_addr(value):
    """One address dword. The first transmitted byte is the high address byte."""
    return int.from_bytes((value & 0xFFFFFFFF).to_bytes(4, "big"), "little")


def tlp_mrd(addr, nwords):
    """Memory-read TLP dwords for `nwords` at `addr` (dword aligned).

    A count of 1024 is the PCIe length field 0. The tunnel splits a read
    longer than 32 dwords itself.
    """
    if nwords < 1 or nwords > 1024:
        raise ValueError(f"bad read length {nwords}")
    if addr & 3:
        raise ValueError(f"address 0x{addr:x} is not dword aligned")
    if addr >= (1 << 32):
        return [_tlp_len(0x20, nwords), 0xFF000000,
                _tlp_addr(addr >> 32), _tlp_addr(addr)]
    return [_tlp_len(0x00, nwords), 0xFF000000, _tlp_addr(addr)]


def tlp_mwr(addr, data):
    """Memory-write TLP dwords. `data` is in the byte order the FPGA stores."""
    nwords = len(data)
    if nwords < 1 or nwords > 32:
        raise ValueError(f"bad write length {nwords}")
    if addr & 3:
        raise ValueError(f"address 0x{addr:x} is not dword aligned")
    if addr >= (1 << 32):
        head = [_tlp_len(0x60, nwords), 0xFF000000,
                _tlp_addr(addr >> 32), _tlp_addr(addr)]
    else:
        head = [_tlp_len(0x40, nwords), 0xFF000000, _tlp_addr(addr)]
    return head + list(data)


def pcileech_beats(dwords):
    """PCILeech FT601 words for one TLP: data, flags, data, flags, ..."""
    words = []
    last = len(dwords) - 1
    for i, dword in enumerate(dwords):
        flags = 0x77000000
        if i == last:
            flags |= 1 << 18
        words.append(dword & 0xFFFFFFFF)
        words.append(flags)
    return words


def _tlp_fields(dword):
    """fmt/type and length from a TLP's first dword, Xilinx byte order."""
    ftype = dword & 0xFF
    length = ((dword >> 24) & 0xFF) | (((dword >> 16) & 0x3) << 8)
    return ftype, length


def _mrd64_32_dwords(beats):
    """Dwords returned by a run of 32-dword 64-bit memory reads.

    ``None`` when the beats are not that shape. The compare is a handful
    of memory scans; walking every beat in Python costs more than the
    USB transfer of a 112 KiB round.
    """
    n = len(beats)
    if not isinstance(beats, array.array) or n < 8 or n % 8:
        return None
    count = n // 8
    if (beats[0::8] != array.array("I", (_tlp_len(0x20, 32),)) * count
            or beats[2::8] != array.array("I", (0xFF000000,)) * count
            or beats[1::8] != array.array("I", (0x77000000,)) * count
            or beats[3::8] != array.array("I", (0x77000000,)) * count
            or beats[5::8] != array.array("I", (0x77000000,)) * count
            or beats[7::8] != array.array("I", (0x77040000,)) * count):
        return None
    for lo, hi in zip(beats[6::8], beats[4::8]):
        addr = (_bswap32(hi) << 32) | _bswap32(lo)
        if not _records_on_fpga(addr, 32):
            return None
    return count * 40


def _records_on_fpga(addr, length):
    """True when the tunnel emits LeechCore records for this read.

    Every issued chunk is then 32 dwords, and each one is five records
    on the wire. A length that is not a multiple of 32, or that breaks
    at a 4 KiB boundary, stays raw dwords.
    """
    if length <= 0 or length > 1024 or (length & 31) or (addr & 4):
        return False
    if (addr & 0x7F) == 0:
        return True
    room = 1024 - ((addr >> 2) & 0x3FF)
    return room >= length


def tunnel_read_dwords(beats):
    """Dwords the tunnel writes before its REPLY trailer.

    ``None`` if the beats are not a sequence of memory reads and writes
    the gateware accepts. Writes contribute nothing. A read the FPGA
    frames contributes 40 words per 32 data dwords.
    """
    if len(beats) < 2 or len(beats) % 2 or len(beats) > TUNNEL_MAX_WORDS:
        return None
    fast = _mrd64_32_dwords(beats)
    if fast is not None:
        return fast
    total = 0
    cur = []
    saw_last = False
    for i in range(0, len(beats), 2):
        data, flags = beats[i], beats[i + 1]
        if (flags >> 24) != 0x77 or ((flags >> 16) & 3) != 0:
            return None
        cur.append(data)
        saw_last = bool(flags & (1 << 18))
        if not saw_last:
            if len(cur) >= 36:
                return None
            continue
        ftype, length = _tlp_fields(cur[0])
        if ftype in (0x00, 0x20):
            hdr = 4 if ftype == 0x20 else 3
            if length == 0:
                length = 1024
            if length > 1024 or len(cur) != hdr:
                return None
            if ftype == 0x20:
                addr = (_bswap32(cur[2]) << 32) | _bswap32(cur[3])
            else:
                addr = _bswap32(cur[2])
            if _records_on_fpga(addr, length):
                total += (length // 32) * 40
            else:
                total += length
        elif ftype in (0x40, 0x60):
            hdr = 4 if ftype == 0x60 else 3
            if length < 1 or length > 32 or len(cur) != hdr + length:
                return None
        else:
            return None
        cur = []
    if cur or not saw_last:
        return None
    return total


def pack_tunnel(cookie, words):
    """TUNNEL message. `words` are the PCILeech beats, logical endian."""
    if len(words) < 2 or len(words) > TUNNEL_MAX_WORDS or len(words) % 2:
        raise ValueError(f"tunnel payload is {len(words)} words")
    if isinstance(words, array.array):
        body = words.tobytes()
    else:
        body = struct.pack(f"<{len(words)}I", *words)
    return HEADER.pack(MAGIC, OP_TUNNEL, cookie & 0xFFFFFFFF, len(words)) + body


def register_frames(data):
    """Command and config frames inside one raw FT601 datagram.

    ``None`` when anything in the datagram is not a pad or one of those
    frames. Each frame is ``(lo, hi)`` in the logical order firmware sees,
    flags word second, with ``0x77`` in bits 7:0.
    """
    if len(data) < 8 or len(data) % 4:
        return None
    words = array.array("I")
    words.frombytes(data)
    words.byteswap()
    frames = []
    i = 0
    n = len(words)
    while i < n:
        if words[i] in (_PAD_A, _PAD_B):
            i += 1
            continue
        if i + 1 >= n:
            return None
        lo, hi = int(words[i]), int(words[i + 1])
        if (hi & 0xFF) != 0x77 or ((hi >> 8) & 3) not in (1, 3):
            return None
        frames.append((lo, hi))
        i += 2
    if not frames or len(frames) > 32:
        return None
    return frames


def pack_reg(cookie, frames):
    """REG message. `frames` are ``(lo, hi)`` logical words."""
    words = []
    for lo, hi in frames:
        words.extend((lo & 0xFFFFFFFF, hi & 0xFFFFFFFF))
    body = struct.pack(f"<{len(words)}I", *words)
    return HEADER.pack(MAGIC, OP_REG, cookie & 0xFFFFFFFF, len(words)) + body


def logical_to_wire(words):
    """FT601 bytes for logical reply words. The first USB byte is bits 31:24."""
    return b"".join((w & 0xFFFFFFFF).to_bytes(4, "big") for w in words)


# LeechCore stops an FT_ReadPipe when the last 32 bytes begin with these.
_FT_MARKER = struct.pack("<II", 0xEFFFFFF3, 0xDECEFFFF) + b"\x00" * 24
# Sent at the start of every FT_ReadPipe. It arms a timer on a real
# FT601; it is not a register the host reads back. Answering it leaves
# a marker in the socket, and the next read returns on that marker
# with no completions behind it.
_INACTIVITY_ARM = bytes.fromhex("0100010080022377")
# A tunnel read that makes no progress for this long is abandoned, so
# one PCIe completion that never arrives cannot stop the next connect.
_STREAM_STALL = 1.0
# One record is 32 bytes. A datagram stays under the UDP maximum and
# on a record boundary, so a split cannot cut a record in half.
_FT_UDP_BYTES = 2046 * 32
# The tunnel accepts at most this many dwords in one read TLP.
_TLP_CHUNK = 32


def _bswap32(word):
    return struct.unpack(">I", struct.pack("<I", word & 0xFFFFFFFF))[0]


def _byteswap_inplace(words):
    """Byte-swap each word. ``array.array`` swaps in place."""
    if isinstance(words, array.array):
        words.byteswap()
        return
    for i, word in enumerate(words):
        words[i] = _bswap32(word)


def _is_inactivity_arm(data):
    """True for the FT_ReadPipe inactivity-timer write, pads included."""
    if len(data) < 8 or len(data) % 4:
        return False
    words = array.array("I")
    words.frombytes(data)
    kept = [int(word) for word in words if word not in (0x55556666, 0x66665555)]
    return len(kept) == 2 and struct.pack("<II", *kept) == _INACTIVITY_ARM


def ft601_config_reply(words, nibbles):
    """FT_ReadPipe bytes for one register reply.

    A record is 32 bytes. The first dword has ``0xE`` in the top nibble and
    one nibble per data dword, equal to the frame type LeechCore matched
    (3 for core, 1 for config). The data dwords are the firmware words in
    FT601 byte order, at most seven per record. The datagram ends with the
    inactivity marker so the read returns. A write has no data dword and is
    the marker alone: an empty datagram makes ``recvfrom`` return 0, and
    that aborts the read before the register data is seen.
    """
    wire = logical_to_wire(words)
    blob = bytearray()
    for i in range(0, len(nibbles), 7):
        group = nibbles[i:i + 7]
        status = 0xE0000000
        for k, nibble in enumerate(group):
            status |= (nibble & 0xF) << (4 * k)
        rec = struct.pack("<I", status) + wire[i * 4:(i + len(group)) * 4]
        blob += rec + b"\x00" * (32 - len(rec))
    blob += _FT_MARKER
    return bytes(blob)


def _split_read(addr, length):
    """(dword offset, dword count) pieces a memory read is answered as.

    The FPGA issues the read. The reply is still framed the way a split
    completion is: at most 32 dwords, an even count when that is more
    than one, and a break at a 4 KiB boundary. A PCIe length of 0 means
    1024 dwords, which is a whole page.
    """
    pieces = []
    done = 0
    while done < length:
        room = 1024 - ((addr >> 2) & 0x3FF)
        n = min(_TLP_CHUNK, length - done, room)
        if n > 1 and n & 1:
            n -= 1
        pieces.append((done, n))
        done += n
        addr += n * 4
    return pieces


def memory_request(data):
    """Turn one raw FT601 datagram into an opcode 6 command.

    ``None`` when the datagram is not pads, loopback beats, and memory
    TLPs. Otherwise ``(beats, reads)``. ``beats`` is what the tunnel
    consumes. ``reads`` is one ``(tag, lower_address, dwords, bytecount)``
    for every completion TLP to send back, in the order the data comes.
    A loopback or resync datagram has neither. A read is one TLP, including
    a length of 0 for 1024 dwords. The FPGA splits that into requests of
    at most 32 dwords. ``reads`` is still one completion per piece, with
    the byte count counting down the way a split PCIe completion does.
    """
    if len(data) < 8 or len(data) % 4:
        return None
    words = array.array("I")
    words.frombytes(data)
    tlps = []
    cur = []
    i = 0
    n = len(words)
    while i < n:
        word = int(words[i])
        if word in (0x55556666, 0x66665555):
            i += 1
            continue
        if i + 1 >= n:
            return None
        flags = int(words[i + 1])
        if (flags >> 24) != 0x77:
            return None
        kind = (flags >> 16) & 3
        i += 2
        if kind == 2:
            continue
        if kind != 0:
            return None
        cur.append(word)
        if flags & (1 << 18):
            tlps.append(cur)
            cur = []
    if cur:
        return None
    fast = _fast_page_request(tlps)
    if fast is not None:
        beats, reads = fast
        if len(beats) > TUNNEL_MAX_WORDS:
            return None
        return beats, reads
    beats = []
    reads = []
    for dwords in tlps:
        if len(dwords) < 3:
            return None
        ftype, length = _tlp_fields(dwords[0])
        if length == 0:
            length = 1024
        if ftype not in (0x00, 0x20, 0x40, 0x60) or length > 1024:
            return None
        wide = ftype in (0x20, 0x60)
        write = ftype in (0x40, 0x60)
        hdr = 4 if wide else 3
        if len(dwords) != hdr + (length if write else 0):
            return None
        if wide:
            addr = (_bswap32(dwords[2]) << 32) | _bswap32(dwords[3])
        else:
            addr = _bswap32(dwords[2])
        if addr & 3:
            return None
        if write:
            payload = dwords[hdr:]
            for done, count in _split_read(addr, length):
                beats.extend(pcileech_beats(tlp_mwr(addr + done * 4, payload[done:done + count])))
            continue
        tag = (dwords[1] >> 16) & 0xFF
        beats.extend(pcileech_beats(tlp_mrd(addr, length)))
        for done, count in _split_read(addr, length):
            piece = addr + done * 4
            reads.append((tag, piece & 0x7F, count, length * 4 - done * 4))
    if len(beats) > TUNNEL_MAX_WORDS:
        return None
    return beats, reads


def _fast_page_request(tlps):
    """Beats and completions for a batch of whole-page memory reads.

    ``None`` when any TLP is not a 4 KiB read on a page boundary. That is
    the shape of a LeechCore dump. Each page is the TLP that arrived: a
    length of 0, which the tunnel reads as 1024 dwords and splits. The
    reply is still 32 completions of 32 dwords, byte count counting down
    from 4096.
    """
    if not tlps:
        return [], []
    beats = []
    reads = []
    for dwords in tlps:
        if len(dwords) < 3:
            return None
        ftype, length = _tlp_fields(dwords[0])
        if length == 0:
            length = 1024
        wide = ftype == 0x20
        if ftype not in (0x00, 0x20) or length != 1024 or len(dwords) != (4 if wide else 3):
            return None
        if wide:
            addr = (_bswap32(dwords[2]) << 32) | _bswap32(dwords[3])
        else:
            addr = _bswap32(dwords[2])
        if addr & 0xFFF:
            return None
        beats.extend(pcileech_beats(dwords))
        tag = (dwords[1] >> 16) & 0xFF
        for i in range(32):
            reads.append((tag, 0, 32, 4096 - i * 128))
    return array.array("I", beats), reads


# A 32-dword completion is five records. These bytes do not change from
# one to the next, so a dump does not pack them a dword at a time.
_REC_MIDDLE = struct.pack("<I", 0xE0000000)
_REC_LAST = struct.pack("<I", 0xE4000000)
_REC_FIRST = struct.pack("<I", 0xE0000008)
_CPL32_H0 = struct.pack("<I", _bswap32((0x4A << 24) | 32))


def _reply_32(reads, payload):
    """FT601 bytes for completions of exactly 32 dwords each.

    ``payload`` is the little-endian dwords, 128 bytes per completion.
    The pieces of every record go on one list and are joined once. A chain
    of ``+`` copies the growing record at each step, then the join copies
    it again.
    """
    parts = []
    sp = 0
    for tag, lower, _nwords, bytecount in reads:
        h1 = struct.pack("<I", _bswap32(bytecount & 0xFFF))
        h2 = struct.pack("<I", _bswap32(((tag & 0xFF) << 8) | (lower & 0x7F)))
        parts += (
            _REC_FIRST, _CPL32_H0, h1, h2, payload[sp:sp + 16],
            _REC_MIDDLE, payload[sp + 16:sp + 44],
            _REC_MIDDLE, payload[sp + 44:sp + 72],
            _REC_MIDDLE, payload[sp + 72:sp + 100],
            _REC_LAST, payload[sp + 100:sp + 128],
        )
        sp += 128
    parts.append(_FT_MARKER)
    return b"".join(parts)


def _copy_records(data, groups):
    """USB bytes of `groups` completions the FPGA already framed, plus the marker."""
    need = 40 * groups
    if isinstance(data, array.array):
        blob = data[:need].tobytes()
    else:
        blob = struct.pack(f"<{need}I", *list(data)[:need])
    return blob + _FT_MARKER


def ft601_memory_reply(reads, data, ok=True):
    """FT_ReadPipe bytes for memory completions.

    Each completion is a three-dword header and its payload. The status
    nibble is 0 for a TLP dword, with bit 3 set on the first dword and
    bit 2 set on the last. LeechCore ignores any other nibble, including
    the inactivity marker this ends with. ``ok`` false is a completion
    without data and with unsupported-request status, so a rejected read
    does not look like a timeout.
    """
    if ok and reads and all(nwords == 32 for _tag, _lower, nwords, _count in reads):
        need = 32 * len(reads)
        if isinstance(data, array.array) and len(data) >= need:
            return _reply_32(reads, data[:need].tobytes())
        if not isinstance(data, array.array) and len(data) >= need:
            return _reply_32(reads, struct.pack(f"<{need}I", *list(data)[:need]))
    data = list(data)
    pos = 0
    dwords = []
    nibbles = []
    for tag, lower, nwords, bytecount in reads:
        if ok:
            chunk = data[pos:pos + nwords]
            pos += nwords
            if len(chunk) < nwords:
                chunk += [0] * (nwords - len(chunk))
            header = _cpl_header(0x4A, tag, lower, nwords, bytecount, 0)
            body = header + chunk
        else:
            body = _cpl_header(0x0A, tag, lower, 0, bytecount, 1)
        for index, word in enumerate(body):
            flag = 0
            if index == 0:
                flag |= 0x8
            if index == len(body) - 1:
                flag |= 0x4
            dwords.append(word & 0xFFFFFFFF)
            nibbles.append(flag)
    return _ft601_records(dwords, nibbles) + _FT_MARKER


def _cpl_header(fmt, tag, lower, nwords, bytecount, status):
    """Three dwords as LeechCore stores them before it swaps them back."""
    native = (
        ((fmt & 0xFF) << 24) | (nwords & 0x3FF),
        ((status & 7) << 13) | (bytecount & 0xFFF),
        ((tag & 0xFF) << 8) | (lower & 0x7F),
    )
    return [_bswap32(word) for word in native]


def _ft601_records(dwords, nibbles):
    blob = bytearray()
    for i in range(0, len(dwords), 7):
        group_d = dwords[i:i + 7]
        group_n = nibbles[i:i + 7]
        status = 0xE0000000
        for k, nibble in enumerate(group_n):
            status |= (nibble & 0xF) << (4 * k)
        rec = struct.pack("<I", status) + struct.pack(f"<{len(group_d)}I", *group_d)
        blob += rec + b"\x00" * (32 - len(rec))
    return bytes(blob)


def pack_stream(cookie, addr, dwords):
    """STREAM message. One read of `dwords` at a linear physical `addr`."""
    if dwords < 2 or dwords > STREAM_MAX_DWORDS or dwords & 1:
        raise ValueError(f"stream length {dwords} dwords")
    if addr & 7:
        raise ValueError(f"address 0x{addr:x} is not 8-byte aligned")
    return HEADER.pack(MAGIC, OP_STREAM, cookie & 0xFFFFFFFF, dwords) + struct.pack(
        "<II", addr & 0xFFFFFFFF, (addr >> 32) & 0xFFFFFFFF)


def pop_reply(words):
    """Pop one complete REPLY from the front of `words`.

    Stray words before it are dropped. A disk header stops the search, so a
    READ burst is left for ``take_burst``. Returns ``(cookie, status, dwords)``
    or None if the reply has not all arrived.
    """
    i = 0
    n = len(words)
    while i + 4 <= n:
        if words[i] != MAGIC:
            i += 1
            continue
        if words[i + 1] != OP_REPLY:
            if i:
                del words[:i]
            return None
        nwords = words[i + 3] & 0xFFFFFF
        end = i + 4 + nwords
        if end > n:
            if i:
                del words[:i]
            return None
        cookie = words[i + 2]
        status = words[i + 3] >> 24
        payload = words[i + 4:end]
        del words[:end]
        return cookie, status, payload
    return None


def pack_data(image, lba, nblocks):
    """DATA reply, or None if the request is outside the image or too big."""
    if nblocks < 1 or nblocks > MAX_BLOCKS:
        return None
    start = lba * BLOCK
    end = start + nblocks * BLOCK
    if end > len(image):
        return None
    return HEADER.pack(MAGIC, OP_DATA, lba, nblocks) + image[start:end]


def parse_header(blob):
    if len(blob) < HEADER.size:
        raise ValueError("short header")
    magic, op, a, b = HEADER.unpack_from(blob)
    if magic != MAGIC:
        raise ValueError(f"bad magic 0x{magic:08x}")
    return op, a, b


class RelayCollision(Exception):
    """A disk message arrived where the tunnel trailer should be."""

    def __init__(self, start):
        super().__init__(start)
        self.start = start


_MAGIC_BYTES = struct.pack("<I", MAGIC)


def relay_memory_ops(wire):
    """Memory reads and writes inside one relay command.

    Each item is ``(kind, addr, dwords, expect)``. ``expect`` is how many
    reply dwords that op contributes before the trailer. ``None`` when the
    bytes are not an opcode-6 command the gateware accepts.
    """
    if len(wire) < 16 or len(wire) % 4:
        return None
    words = array.array("I")
    words.frombytes(wire)
    words.byteswap()
    if int(words[0]) != MAGIC or int(words[1]) != OP_TUNNEL:
        return None
    nbeats = int(words[3])
    if nbeats != len(words) - 4 or nbeats < 2 or nbeats % 2:
        return None
    if nbeats > TUNNEL_MAX_WORDS:
        return None
    beats = words[4:]
    ops = []
    cur = []
    saw_last = False
    for i in range(0, nbeats, 2):
        data, flags = int(beats[i]), int(beats[i + 1])
        if (flags >> 24) != 0x77 or ((flags >> 16) & 3) != 0:
            return None
        cur.append(data)
        saw_last = bool(flags & (1 << 18))
        if not saw_last:
            if len(cur) >= 36:
                return None
            continue
        ftype, length = _tlp_fields(cur[0])
        if ftype in (0x00, 0x20):
            hdr = 4 if ftype == 0x20 else 3
            if length == 0:
                length = 1024
            if length > 1024 or len(cur) != hdr:
                return None
            if ftype == 0x20:
                addr = (_bswap32(cur[2]) << 32) | _bswap32(cur[3])
            else:
                addr = _bswap32(cur[2])
            if _records_on_fpga(addr, length):
                expect = (length // 32) * 40
            else:
                expect = length
            ops.append(("read", addr, length, expect))
        elif ftype in (0x40, 0x60):
            hdr = 4 if ftype == 0x60 else 3
            if length < 1 or length > 32 or len(cur) != hdr + length:
                return None
            if ftype == 0x60:
                addr = (_bswap32(cur[2]) << 32) | _bswap32(cur[3])
            else:
                addr = _bswap32(cur[2])
            ops.append(("write", addr, length, 0))
        else:
            return None
        cur = []
    if cur or not saw_last:
        return None
    return ops


def relay_payload(buf):
    """``(status, words)`` in front of the opcode-7 trailer, pads removed.

    ``None`` when the trailer is not in ``buf`` yet. A memory reply carries
    its dwords before a trailer whose count is 0.
    """
    try:
        end = relay_end(buf)
    except RelayCollision:
        return None
    if end is None:
        return None
    status = int.from_bytes(buf[end - 4:end], "little")
    count = status & 0xFFFFFF
    status >>= 24
    if count:
        body = buf[end - count * 4:end]
    else:
        body = buf[:end - 16]
    words = array.array("I")
    words.frombytes(body[:len(body) - (len(body) % 4)])
    kept = array.array("I", (w for w in words if w not in (_PAD_A, _PAD_B)))
    return status, kept


def relay_trace_lines(wire, buf, reason):
    """One line per memory op, plus a result line when the reply is short.

    The crc covers the reply dwords of that op, including a framed read's
    record headers. Two dumps of a quiet page share a crc. A short reply
    is not sliced, so a later page is not given an earlier page's bytes.
    """
    ops = relay_memory_ops(wire)
    if ops is None:
        return [f"relay undecoded reason={reason} wire={len(wire)}"]
    view = relay_payload(buf)
    if view is None:
        status, got = "-", 0
        payload = array.array("I")
    else:
        status, payload = view
        got = len(payload)
    expect = sum(op[3] for op in ops)
    lines = []
    if got == expect:
        offset = 0
        for kind, addr, dwords, n in ops:
            chunk = payload[offset:offset + n]
            crc = zlib.crc32(chunk.tobytes()) & 0xFFFFFFFF
            lines.append(
                f"relay {kind} addr=0x{addr:x} dwords={dwords} "
                f"words={n}/{n} status={status} crc={crc:08x} {reason}")
            offset += n
        return lines
    lines.append(
        f"relay result reason={reason} status={status} words={got}/{expect}")
    for kind, addr, dwords, n in ops:
        lines.append(
            f"relay ask {kind} addr=0x{addr:x} dwords={dwords} expect={n}")
    return lines


def relay_end(buf):
    """Byte index just past the opcode-7 trailer, or None if it is incomplete.

    Pad dwords are skipped. The bytes in front of the trailer are returned
    unchanged, so the plugin strips pads and reads the records itself.
    """
    n = len(buf) - (len(buf) % 4)
    i = 0
    while i + 16 <= n:
        j = buf.find(_MAGIC_BYTES, i, n)
        if j < 0 or j + 16 > n:
            return None
        if j & 3:
            i = j + 1
            continue
        op = int.from_bytes(buf[j + 4:j + 8], "little")
        if op in (OP_READ, OP_DATA, OP_END):
            raise RelayCollision(j)
        if op != OP_REPLY:
            i = j + 4
            continue
        count = int.from_bytes(buf[j + 12:j + 16], "little") & 0xFFFFFF
        if count > 200000:
            i = j + 4
            continue
        end = j + 16 + count * 4
        if end > n:
            return None
        return end
    return None


def only_filler(raw):
    """True when every word is idle filler, in either byte order.

    A relay reply is not swapped on the link. A disk word is. Either
    layout of ``0x66665555`` / ``0x55556666`` is filler and not a command.
    """
    n = len(raw) - (len(raw) % 4)
    if n < 4:
        return True
    words = array.array("I")
    words.frombytes(raw[:n])
    if all(w in (_PAD_A, _PAD_B) for w in words):
        return True
    words.byteswap()
    return all(w in (_PAD_A, _PAD_B) for w in words)


def wire_to_words(raw, link_swapped=True):
    """Logical words of an IN transfer, with the idle filler removed.

    A buffer with no filler comes back as an array, so a long stream is not
    copied into a Python list one word at a time.

    Disk and CPU words are swapped only by the link, and this undoes that.
    A tunnel reply is swapped in the FPGA as well, so the link puts the
    dword's own bytes on the USB pipe. Pass ``link_swapped=False`` and the
    bytes are copied.
    """
    words = array.array("I")
    words.frombytes(raw)
    if link_swapped:
        words.byteswap()
    blob = words.tobytes()
    if _PAD_A_BYTES not in blob and _PAD_B_BYTES not in blob:
        return words
    return [w for w in words if w != _PAD_A and w != _PAD_B]


def take_burst(words, odd=None, replies=None):
    """Pop one burst of READ headers, up to its END, off the front of `words`.

    Returns the (lba, count) pairs, or None if END has not arrived yet. In
    that case only words that cannot belong to a header are dropped.

    END carries how many READs the FPGA sent in the burst, and its last
    word is zero. With `odd` given, the raw words of a burst that does not
    add up are appended to it, and so are words that were dropped because
    they belong to no header. Nothing else changes: the READs that did
    parse are still answered.
    """
    reads = []
    in_burst = False
    i = 0
    n = len(words)
    while i + 4 <= n:
        if words[i] != MAGIC:
            i += 1
            continue
        in_burst = True
        op = words[i + 1]
        if op == OP_READ:
            reads.append((words[i + 2], words[i + 3]))
        elif op == OP_REPLY:
            nwords = words[i + 3] & 0xFFFFFF
            end = i + 4 + nwords
            if end > n:
                return None
            if replies is not None:
                replies.append((words[i + 2], words[i + 3] >> 24, words[i + 4:end]))
            del words[i:end]
            n = len(words)
            continue
        elif op == OP_END:
            if odd is not None and (words[i + 2] != len(reads) or words[i + 3] != 0):
                odd.append(("burst", words[:i + 4]))
            del words[:i + 4]
            return reads
        i += 4
    if not in_burst:
        # No header has started. Keep a possible partial header at the tail.
        if i and odd is not None:
            odd.append(("stray", words[:i]))
        del words[:i]
    return None


def pack_replies(out, n, image, reads):
    """Write the wire-order reply to each read into `out` at offset `n`.

    `image` is the disk in file order: bytes, or a mapped `DiskImage`. A
    DATA reply is a byte-swapped header plus the sectors copied unchanged.
    Returns the new offset.
    """
    if isinstance(image, SyntheticExt4):
        return image.pack_replies(
            out, n, reads, WIRE_HEADER, HEADER.size, BLOCK,
            MAGIC, OP_DATA, OP_ERROR, MAX_BLOCKS)
    size = len(image)
    read_into = None if isinstance(image, DiskImage) else getattr(image, "read_into", None)
    for lba, count in reads:
        start = lba * BLOCK
        nbytes = count * BLOCK
        if count < 1 or count > MAX_BLOCKS or start + nbytes > size:
            print(f"read rejected lba={lba} n={count}", flush=True)
            WIRE_HEADER.pack_into(out, n, MAGIC, OP_ERROR, lba, 1)
            n += HEADER.size
            continue
        WIRE_HEADER.pack_into(out, n, MAGIC, OP_DATA, lba, count)
        n += HEADER.size
        if read_into is not None:
            read_into(out, n, start, nbytes)
        else:
            _put_payload(out, n, image, start, nbytes)
        n += nbytes
    return n


class _Ft601:
    """Thin ctypes wrapper around libftd3xx. Pipes match software/ft601.c."""

    def __init__(self, libname):
        self.lib = ctypes.CDLL(libname)
        self.handle = ctypes.c_void_p()
        create = self.lib.FT_Create
        create.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_void_p)]
        create.restype = ctypes.c_ulong
        status = create(None, FT_OPEN_BY_INDEX, ctypes.byref(self.handle))
        if status != 0:
            raise SystemExit(f"FT_Create failed: {status}")
        self._set_timeout(PIPE_IN, 1000)
        self._set_timeout(PIPE_OUT, 1000)

    def _set_timeout(self, pipe, ms):
        fn = getattr(self.lib, "FT_SetPipeTimeout", None)
        if fn is None:
            return
        fn.argtypes = [ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_ulong]
        fn.restype = ctypes.c_ulong
        fn(self.handle, pipe, ms)

    def _xfer(self, name, pipe, buf):
        fn = getattr(self.lib, name)
        fn.argtypes = [
            ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_void_p,
            ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
        ]
        fn.restype = ctypes.c_ulong
        got = ctypes.c_ulong(0)
        status = fn(self.handle, pipe, buf, len(buf), ctypes.byref(got), None)
        if status != 0 and got.value == 0:
            return b""
        return bytes(buf[:got.value]) if name == "FT_ReadPipe" else got.value

    TIMEOUT_MS = 1000

    def write(self, data, n=None):
        # Headers in `data` are wire order. Sector bytes are the file's own.
        # One transfer for the whole reply. stop() waits for it to finish
        # rather than cutting it into pieces.
        if _stopped(getattr(self, "stop_flag", None)):
            return False
        if n is None:
            n = len(data)
        buf = ctypes.create_string_buffer(bytes(data[:n]), n)
        sent = self._xfer("FT_WritePipe", PIPE_OUT, buf)
        if sent != n:
            print(f"FT_WritePipe wrote {sent} of {n}", flush=True)
            return False
        return True

    def read_words(self, timeout, link_swapped=True):
        """One IN transfer as logical words. Empty if the pipe is quiet."""
        if _stopped(getattr(self, "stop_flag", None)):
            timeout = min(timeout, 50)
        buf = ctypes.create_string_buffer(16384)
        got = self._xfer("FT_ReadPipe", PIPE_IN, buf)
        self.last_read_rc = 0 if got else None
        self.last_read_got = len(got)
        return wire_to_words(got[:len(got) - (len(got) % 4)], link_swapped)

    def close(self):
        self.lib.FT_Close.argtypes = [ctypes.c_void_p]
        self.lib.FT_Close.restype = ctypes.c_ulong
        self.lib.FT_Close(self.handle)


class _Xfer(ctypes.Structure):
    """libusb_transfer, minus the isochronous tail. Layout matches libusb 1.0."""
    _fields_ = [
        ("dev_handle", ctypes.c_void_p),
        ("flags", ctypes.c_uint8),
        ("endpoint", ctypes.c_uint8),
        ("type", ctypes.c_uint8),
        ("timeout", ctypes.c_uint),
        ("status", ctypes.c_int),
        ("length", ctypes.c_int),
        ("actual_length", ctypes.c_int),
        ("callback", ctypes.c_void_p),
        ("user_data", ctypes.c_void_p),
        ("buffer", ctypes.c_void_p),
        ("num_iso_packets", ctypes.c_int),
    ]


class _Timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


_XFER_CB = ctypes.CFUNCTYPE(None, ctypes.POINTER(_Xfer))
_BULK = 2
_XFER_COMPLETED = 0
_XFER_NO_DEVICE = 5


class Ft601Lost(Exception):
    """The open FT601 handle is dead. libusb NO_DEVICE is -4."""


class Ft601Missing(Exception):
    """0403:601f is not on the bus."""


class _LibusbFt601:
    """FT601 data channel via libusb.

    Interface 1 is the FIFO (bulk OUT 0x02, bulk IN 0x82). The chip does not
    deliver IN data until a 20-byte session command is written to endpoint
    0x01 on interface 0, the same command the ft60x driver sends with cmd=1.
    """

    VID = 0x0403
    PID = 0x601F
    IFACE_CMD = 0
    IFACE_DATA = 1
    EP_CMD = 0x01
    EP_OUT = 0x02
    EP_IN = 0x82
    TIMEOUT_MS = 1000
    ERROR_TIMEOUT = -7
    ERROR_NO_DEVICE = -4
    SESSION_LEN = 1024 * 128
    _SESSION = struct.Struct("<IBBBBIII")

    def __init__(self):
        self.lib = ctypes.CDLL("libusb-1.0.so.0")
        self._bind()
        self.ctx = ctypes.c_void_p()
        rc = self.lib.libusb_init(ctypes.byref(self.ctx))
        if rc:
            raise SystemExit(f"libusb_init failed: {rc}")
        self.handle = self.lib.libusb_open_device_with_vid_pid(
            self.ctx, self.VID, self.PID)
        if not self.handle:
            self.lib.libusb_exit(self.ctx)
            self.ctx = None
            raise Ft601Missing("FT601 (0403:601f) not found")
        self._idx = 0
        # Reused for every transfer. Allocating 16 KiB per poll was a visible
        # part of the gap between two replies.
        self._in = ctypes.create_string_buffer(16384)
        # A stream stays in one IN session and is pulled in large reads.
        # Arming a new session per 16 KiB is what held the dump at 9 MB/s.
        self._stream = ctypes.create_string_buffer(64 * 1024)
        self._in_open = False
        self._in_left = 0
        # Bytes that followed the previous relay trailer. The session stays
        # armed, so they are the start of the next read, not a new transfer.
        self._relay_tail = b""
        # Stream reads are submitted before the STREAM command, four deep,
        # so the chip is drained while the FPGA writes.
        self._order = []
        self._queued = 0
        self._inflight = []
        self._result = []
        self._asked = []
        self._bufs = []
        self._xfer = []
        self._cb = None
        self._cmd = ctypes.create_string_buffer(self._SESSION.size)
        for iface in (self.IFACE_CMD, self.IFACE_DATA):
            if self.lib.libusb_kernel_driver_active(self.handle, iface) == 1:
                self.lib.libusb_detach_kernel_driver(self.handle, iface)
            rc = self.lib.libusb_claim_interface(self.handle, iface)
            if rc:
                self.lib.libusb_close(self.handle)
                self.lib.libusb_exit(self.ctx)
                raise SystemExit(f"libusb_claim_interface({iface}) failed: {rc}")
        try:
            self._discard_stale()
        except Ft601Lost:
            self.close()
            raise

    def _bind(self):
        lib = self.lib
        lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        lib.libusb_init.restype = ctypes.c_int
        lib.libusb_exit.argtypes = [ctypes.c_void_p]
        lib.libusb_open_device_with_vid_pid.argtypes = [
            ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16]
        lib.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
        lib.libusb_close.argtypes = [ctypes.c_void_p]
        lib.libusb_kernel_driver_active.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_kernel_driver_active.restype = ctypes.c_int
        lib.libusb_detach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_detach_kernel_driver.restype = ctypes.c_int
        lib.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_claim_interface.restype = ctypes.c_int
        lib.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_release_interface.restype = ctypes.c_int
        lib.libusb_reset_device.argtypes = [ctypes.c_void_p]
        lib.libusb_reset_device.restype = ctypes.c_int
        lib.libusb_bulk_transfer.argtypes = [
            ctypes.c_void_p, ctypes.c_uint8, ctypes.c_void_p,
            ctypes.c_int, ctypes.POINTER(ctypes.c_int), ctypes.c_uint,
        ]
        lib.libusb_bulk_transfer.restype = ctypes.c_int
        lib.libusb_alloc_transfer.argtypes = [ctypes.c_int]
        lib.libusb_alloc_transfer.restype = ctypes.POINTER(_Xfer)
        lib.libusb_submit_transfer.argtypes = [ctypes.POINTER(_Xfer)]
        lib.libusb_submit_transfer.restype = ctypes.c_int
        lib.libusb_cancel_transfer.argtypes = [ctypes.POINTER(_Xfer)]
        lib.libusb_cancel_transfer.restype = ctypes.c_int
        lib.libusb_handle_events_timeout.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_Timeval)]
        lib.libusb_handle_events_timeout.restype = ctypes.c_int

    def _bulk(self, endpoint, buf, n, timeout=None):
        got = ctypes.c_int(0)
        rc = self.lib.libusb_bulk_transfer(
            self.handle, endpoint, buf, n, ctypes.byref(got),
            self.TIMEOUT_MS if timeout is None else timeout)
        if rc == self.ERROR_NO_DEVICE:
            raise Ft601Lost(rc)
        return rc, got.value

    def _session(self, cmd, length):
        """Session command on endpoint 0x01. cmd 1 arms IN, cmd 0 aborts it."""
        self._idx = (self._idx + 1) & 0xFFFFFFFF
        self._SESSION.pack_into(self._cmd, 0, self._idx, self.EP_IN, cmd, 0, 0,
                                length, 0, 0)
        rc, n = self._bulk(self.EP_CMD, self._cmd, self._SESSION.size)
        if rc or n != self._SESSION.size:
            print(f"ft601 session cmd={cmd} failed rc={rc} n={n}", flush=True)
            return False
        return True

    def _arm_in(self):
        """Tell the FT601 a read is coming, or it never presents FIFO data."""
        return self._session(1, self.SESSION_LEN)

    def _abort_in(self):
        """Drop an IN session so a following OUT is not stuck behind it."""
        self._session(0, 0)

    def read_words(self, timeout, link_swapped=True):
        """One IN transfer as logical words. Empty on timeout or filler only.

        The session has to be armed again for every transfer: the chip ends
        it on the first short packet.
        """
        self.end_read()
        if _stopped(getattr(self, "stop_flag", None)):
            timeout = min(timeout, 50)
        if not self._arm_in():
            return []
        rc, got = self._bulk(self.EP_IN, self._in, len(self._in), timeout)
        self.last_read_rc = rc
        self.last_read_got = got
        if rc == self.ERROR_TIMEOUT or got < 4:
            # A timed-out read leaves the IN session armed, and the chip
            # then refuses OUT. Close it before the caller writes.
            self._abort_in()
            return []
        got -= got % 4
        if got == len(self._in):
            # A full buffer does not end the IN session (only a short packet
            # does). Remember that so end_read()/the next call can abort it;
            # otherwise the chip refuses the next OUT.
            self._in_open = True
            self._in_left = max(1, self.SESSION_LEN - got)
        return wire_to_words(ctypes.string_at(self._in, got), link_swapped)

    def abort_read(self):
        """Unconditionally abort the IN session before a probe OUT.

        A short packet can leave our ``_in_open`` bookkeeping false while the
        chip still refuses OUT, so probing cannot rely on ``end_read`` alone.
        """
        self._cancel_primed()
        self._in_open = False
        self._in_left = 0
        self._abort_in()

    def reset_device(self):
        """Reset the FT601 through libusb so a wedged endpoint clears."""
        self._cancel_primed()
        self._in_open = False
        self._in_left = 0
        rc = self.lib.libusb_reset_device(self.handle)
        return rc == 0

    def probe_write(self, data):
        """Write one probe command after aborting IN; fail fast, no 20 s loop."""
        self.abort_read()
        blob = bytes(data)
        buf = ctypes.create_string_buffer(blob, len(blob))
        rc, sent = self._bulk(self.EP_OUT, buf, len(blob), 1000)
        if rc or sent != len(blob):
            self.abort_read()
            return False
        return True

    def probe_read_words(self, timeout, link_swapped=True):
        """Read during gateware probing, keeping the IN session open.

        Idle filler fills whole transfers and a new read_words() call would
        abort and re-arm the session between them, dropping a late reply.
        Continue the same session across full chunks and only abort on a real
        timeout.
        """
        if not self._in_open:
            if not self._session(1, self.SESSION_LEN):
                return []
            self._in_open = True
            self._in_left = self.SESSION_LEN
        n = min(len(self._stream), self._in_left)
        rc, got = self._bulk(self.EP_IN, self._stream, n, timeout)
        self.last_read_rc = rc
        self.last_read_got = got
        if rc == self.ERROR_TIMEOUT or got < 4:
            self._abort_in()
            self._in_open = False
            self._in_left = 0
            return []
        self._in_left -= got
        if got < n or self._in_left <= 0:
            self._in_open = False
        return wire_to_words(
            ctypes.string_at(self._stream, got - (got % 4)), link_swapped)

    def _pump(self, seconds):
        seconds = max(0.0, seconds)
        tv = _Timeval(int(seconds), int((seconds % 1) * 1_000_000))
        rc = self.lib.libusb_handle_events_timeout(self.ctx, ctypes.byref(tv))
        if rc == self.ERROR_NO_DEVICE:
            raise Ft601Lost(rc)
        return rc

    def _ensure_xfers(self):
        if self._xfer:
            return
        self._cb = _XFER_CB(self._on_xfer)
        for _ in range(4):
            self._bufs.append(ctypes.create_string_buffer(64 * 1024))
            self._xfer.append(self.lib.libusb_alloc_transfer(0))
            self._inflight.append(False)
            self._result.append(None)
            self._asked.append(0)

    def _on_xfer(self, xfer):
        slot = int(xfer.contents.user_data or 1) - 1
        self._inflight[slot] = False
        self._result[slot] = (xfer.contents.status, xfer.contents.actual_length)

    def _submit(self, slot, timeout):
        n = min(len(self._bufs[slot]), self._in_left - self._queued) & ~3
        if n < 4:
            return False
        x = self._xfer[slot]
        x.contents.dev_handle = self.handle
        x.contents.flags = 0
        x.contents.endpoint = self.EP_IN
        x.contents.type = _BULK
        x.contents.timeout = timeout
        x.contents.length = n
        x.contents.buffer = ctypes.cast(self._bufs[slot], ctypes.c_void_p)
        x.contents.user_data = ctypes.c_void_p(slot + 1)
        x.contents.callback = ctypes.cast(self._cb, ctypes.c_void_p)
        x.contents.num_iso_packets = 0
        if self.lib.libusb_submit_transfer(x):
            return False
        self._inflight[slot] = True
        self._asked[slot] = n
        self._queued += n
        self._result[slot] = None
        return True

    def _cancel_primed(self):
        if not self._xfer:
            self._order = []
            self._queued = 0
            return
        for i, inflight in enumerate(self._inflight):
            if inflight:
                self.lib.libusb_cancel_transfer(self._xfer[i])
        deadline = time.monotonic() + 0.5
        while any(self._inflight) and time.monotonic() < deadline:
            self._pump(0.05)
        self._inflight = [False] * len(self._inflight)
        self._result = [None] * len(self._result)
        self._order = []
        self._queued = 0

    def prime_stream(self, session, depth=4):
        """Arm IN and queue the reads before the FPGA is told to send.

        ``depth`` is how many reads to post. A relay posts one: the reply
        ends on a short packet, and cancelling the reads behind that short
        is the gap between batches.
        """
        self.end_read()
        length = max(int(session), self.SESSION_LEN)
        # The chip closes the session at this length. The REPLY trailer
        # has to fit after the payload, so a 4 MiB read needs more than
        # a 4 MiB session. Past this, the read is continued below.
        length = min(length, 16 << 20) & ~1023
        if not self._session(1, length):
            length = self.SESSION_LEN
            if not self._session(1, length):
                return False
        self._in_open = True
        self._in_left = length
        self._queued = 0
        self._ensure_xfers()
        self._order = []
        for i in range(min(depth, len(self._xfer))):
            if self._in_left - self._queued < 4:
                break
            if not self._submit(i, 1000):
                self.end_read()
                return False
            self._order.append(i)
        return True

    def _take_primed(self, timeout, link_swapped=True, as_bytes=False,
                     keep_session=False):
        slot = self._order[0]
        deadline = time.monotonic() + timeout / 1000
        while self._result[slot] is None:
            left = deadline - time.monotonic()
            if left <= 0:
                return b"" if as_bytes else []
            self._pump(min(left, 0.05))
        status, got = self._result[slot]
        self._result[slot] = None
        self._order.pop(0)
        self._queued -= self._asked[slot]
        if status == _XFER_NO_DEVICE:
            raise Ft601Lost(status)
        short = status != _XFER_COMPLETED or got < self._asked[slot]
        raw = b""
        if got >= 4:
            raw = ctypes.string_at(self._bufs[slot], got - (got % 4))
        if not short and self._in_open and self._submit(slot, 1000):
            self._order.append(slot)
        elif short and keep_session:
            # The chip closed this packet. Leave the queued reads; cancelling
            # them is the gap between relay batches. The next prime runs
            # only once this queue has drained.
            self._in_open = False
        elif self._in_open:
            # A short ends the session. Keep bytes already sitting in the
            # other buffers; cancelling those transfers drops them.
            self._in_open = False
            for i, inflight in enumerate(self._inflight):
                if inflight:
                    self.lib.libusb_cancel_transfer(self._xfer[i])
            deadline = time.monotonic() + 0.2
            while any(self._inflight) and time.monotonic() < deadline:
                self._pump(0.02)
            self._abort_in()
        if as_bytes:
            return raw
        return wire_to_words(raw, link_swapped) if raw else []

    def read_continued(self, timeout, session, link_swapped=True):
        """Keep one IN session open and return the next chunk of words.

        A short packet ends the session. The caller arms the next one by
        calling again. Idle filler words are removed.
        """
        if self._order:
            return self._take_primed(timeout, link_swapped)
        if not self._in_open:
            length = max(int(session), self.SESSION_LEN)
            # Same ceiling as the primed session, so the rest of a reply
            # that ran past the first arm still has room for its trailer.
            length = min(length, 16 << 20) & ~1023
            if not self._session(1, length):
                length = self.SESSION_LEN
                if not self._session(1, length):
                    return []
            self._in_open = True
            self._in_left = length
        n = min(len(self._stream), self._in_left)
        rc, got = self._bulk(self.EP_IN, self._stream, n, timeout)
        if rc == self.ERROR_TIMEOUT or got < 4:
            self._in_open = False
            return []
        self._in_left -= got
        # The chip ends the session on a short packet. The next read has
        # to arm a new one; waiting out the timeout instead costs the gap.
        if got < n or self._in_left <= 0:
            self._in_open = False
        return wire_to_words(ctypes.string_at(self._stream, got - (got % 4)),
                             link_swapped)

    def end_read(self):
        """Abort an IN session so the next OUT is not stuck behind it."""
        self._cancel_primed()
        if self._in_open:
            self._abort_in()
            self._in_open = False
            self._in_left = 0

    def _discard_stale(self):
        """Drop READ requests left in the chip from a previous server."""
        while self.read_words(50):
            pass

    def drain_in(self, timeout_ms=50, limit=64):
        """Discard IN bytes until a transfer times out.

        ``read_words`` drops a filler-only buffer and returns empty, so a
        caller that stops there leaves the rest of the FIFO unread. Filler
        is still bytes in the chip. A run of filler with no other data is
        the idle stream, which is produced because this read is open, and
        that is the end of the backlog.
        """
        pads = 0
        taken = 0
        self.end_read()
        for _ in range(limit):
            self.end_read()
            if not self._arm_in():
                break
            rc, got = self._bulk(self.EP_IN, self._in, len(self._in), timeout_ms)
            if rc == self.ERROR_TIMEOUT or got < 4:
                break
            taken += 1
            raw = ctypes.string_at(self._in, got - (got % 4))
            if only_filler(raw):
                pads += 1
                if pads >= 3:
                    break
            else:
                pads = 0
        self.end_read()
        return taken

    def reopen(self):
        """Close the FT601 and claim it again.

        This is the USB step a server restart takes. The handle is dropped
        before any session abort, and the first read after the new claim
        arms IN the same way process start does.
        """
        self._cancel_primed()
        self._in_open = False
        self._in_left = 0
        self._relay_tail = b""
        handle, self.handle = self.handle, None
        if handle:
            for iface in (self.IFACE_DATA, self.IFACE_CMD):
                self.lib.libusb_release_interface(handle, iface)
            self.lib.libusb_close(handle)
        opened = None
        for _ in range(10):
            opened = self.lib.libusb_open_device_with_vid_pid(
                self.ctx, self.VID, self.PID)
            if opened:
                break
            time.sleep(0.05)
        if not opened:
            raise Ft601Lost(self.ERROR_NO_DEVICE)
        self.handle = opened
        for iface in (self.IFACE_CMD, self.IFACE_DATA):
            if self.lib.libusb_kernel_driver_active(self.handle, iface) == 1:
                self.lib.libusb_detach_kernel_driver(self.handle, iface)
            rc = self.lib.libusb_claim_interface(self.handle, iface)
            if rc:
                self.lib.libusb_close(self.handle)
                self.handle = None
                raise Ft601Lost(rc)
        self._discard_stale()

    def _harvest_ready(self, keep_session=False):
        """Copy IN buffers that already completed and keep the session fed."""
        if not self._order:
            return []
        self._pump(0)
        words = array.array("I")
        for _ in range(8):
            if not self._order or self._result[self._order[0]] is None:
                break
            # write_fed drains a tunnel reply. Those bytes are already the dword.
            words.extend(self._take_primed(
                1, link_swapped=False, keep_session=keep_session))
            self._pump(0)
        return words

    def write_fed(self, data, keep_session=False):
        """Write `data` with the IN session closed.

        Idle filler keeps an open IN session full, and the chip then refuses
        OUT. A 40-byte probe never lands while that session is armed. The
        command goes out first. The caller arms IN for the reply afterwards.
        """
        del keep_session
        blob = bytes(data)
        off = 0
        early = array.array("I")
        buf = ctypes.create_string_buffer(blob, len(blob))
        self.end_read()
        while off < len(blob):
            n = min(16 * 1024, len(blob) - off)
            rc, sent = self._bulk(
                self.EP_OUT, ctypes.c_void_p(ctypes.addressof(buf) + off), n, 1000)
            if sent:
                off += sent
                continue
            self.end_read()
            print(f"usb write stalled at {off}/{len(blob)} rc={rc}", flush=True)
            return False, early
        return True, early

    def _only_pads(self, buf):
        n = len(buf) - (len(buf) % 4)
        for i in range(0, n, 4):
            word = int.from_bytes(buf[i:i + 4], "little")
            if word not in (_PAD_A, _PAD_B):
                return False
        return True

    def _drain_preamble(self):
        """Drop IN data that arrived before this command.

        The session stays armed. Stop at a quiet poll or a buffer of filler,
        which is the idle stream between replies. A full buffer is resubmitted.
        """
        for _ in range(6):
            if not self._order:
                break
            chunk = self._take_primed(5, as_bytes=True, keep_session=True)
            if not chunk or self._only_pads(chunk):
                break
        self._relay_tail = b""

    def relay(self, wire, emit):
        """Write raw FT601 bytes and pass each IN chunk to ``emit``.

        The IN session stays armed across calls. ``emit`` receives this
        command's USB bytes as they arrive, through the opcode-7 trailer
        and no further. Returns True when a trailer was handed to ``emit``.
        """
        buf = bytearray()
        sent = 0
        profile = os.environ.get("NVME_PROFILE") == "1"
        t0 = time.perf_counter()
        write_ms = 0.0
        primes = []
        chunks = []
        reason = "error"

        def flush():
            nonlocal sent
            end = relay_end(buf)
            if end is not None:
                if end > sent:
                    emit(bytes(buf[sent:end]))
                return True
            # A trailer is at least 16 bytes. Anything before that cannot
            # be the start of one this buffer has not finished.
            safe = len(buf) - 16
            if safe > sent:
                emit(bytes(buf[sent:safe]))
                sent = safe
            return False

        try:
            # The command is written with IN closed. Filler would hold an
            # armed session open and the chip would refuse these bytes.
            t_w = time.perf_counter()
            ok, early = self.write_fed(wire, keep_session=True)
            write_ms = (time.perf_counter() - t_w) * 1000
            if early:
                buf += early.tobytes()
            if not ok:
                reason = "write"
                self.end_read()
                return False
            if flush():
                reason = "early"
                return True
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                # A short packet closes the chip session. Take anything
                # already sitting in a finished buffer, then arm again.
                # The reply is still in the FIFO.
                if not self._in_open or not self._order:
                    while (self._order
                           and self._result[self._order[0]] is not None):
                        t_c = time.perf_counter()
                        chunk = self._take_primed(
                            0, as_bytes=True, keep_session=True)
                        if profile and chunk:
                            chunks.append((
                                (time.perf_counter() - t0) * 1000,
                                len(chunk),
                                self._only_pads(chunk),
                                (time.perf_counter() - t_c) * 1000,
                            ))
                        if chunk:
                            buf += chunk
                        if flush():
                            reason = "trailer"
                            return True
                    t_p = time.perf_counter()
                    if not self.prime_stream(1 << 20, 1):
                        reason = "prime"
                        return False
                    if profile:
                        primes.append((time.perf_counter() - t_p) * 1000)
                    continue
                t_c = time.perf_counter()
                chunk = self._take_primed(50, as_bytes=True, keep_session=True)
                wait_ms = (time.perf_counter() - t_c) * 1000
                if not chunk:
                    if profile:
                        chunks.append(((time.perf_counter() - t0) * 1000, 0, True, wait_ms))
                    continue
                if profile:
                    chunks.append((
                        (time.perf_counter() - t0) * 1000,
                        len(chunk),
                        self._only_pads(chunk),
                        wait_ms,
                    ))
                buf += chunk
                if flush():
                    reason = "trailer"
                    return True
            self.end_read()
            reason = "timeout"
            return False
        except RelayCollision:
            reason = "collision"
            print("ft601 relay collided with a disk message", flush=True)
            self._relay_tail = b""
            return False
        finally:
            if profile:
                elapsed = (time.perf_counter() - t0) * 1000
                nbytes = sum(c[1] for c in chunks)
                npad = sum(1 for c in chunks if c[1] and c[2])
                nother = sum(1 for c in chunks if c[1] and not c[2])
                waits = [c[3] for c in chunks]
                prime_sum = sum(primes)
                print(
                    f"relay profile {reason} total={elapsed:.1f}ms "
                    f"write={write_ms:.3f}ms "
                    f"primes={len(primes)} prime_sum={prime_sum:.2f}ms "
                    f"prime_max={(max(primes) if primes else 0):.3f}ms "
                    f"chunks={len(chunks)} bytes={nbytes} "
                    f"pad_chunks={npad} other_chunks={nother} "
                    f"chunk_wait_sum={(sum(waits) if waits else 0):.1f}ms "
                    f"chunk_wait_max={(max(waits) if waits else 0):.3f}ms "
                    f"first={(chunks[0][0] if chunks else 0):.3f}ms "
                    f"last={(chunks[-1][0] if chunks else 0):.3f}ms "
                    f"wire={len(wire)}",
                    flush=True,
                )
            if os.environ.get("NVME_RELAY_TRACE") == "1":
                print("\n".join(relay_trace_lines(wire, buf, reason)),
                      flush=True)

    def write(self, data, n=None):
        """Write the first `n` bytes. Retry a timeout; do not exit the process.

        The FPGA drains OUT only between commands. A single timed-out write
        used to kill the server and leave that command waiting out the
        kernel's admin timeout.
        """
        if n is None:
            n = len(data)
        if isinstance(data, bytearray):
            # Send straight out of the caller's buffer.
            buf = (ctypes.c_char * len(data)).from_buffer(data)
        else:
            buf = ctypes.create_string_buffer(data, len(data))
        for attempt in range(4):
            if _stopped(getattr(self, "stop_flag", None)):
                return False
            rc, sent = self._bulk(self.EP_OUT, buf, n, 5000)
            if not rc and sent == n:
                return True
            print(f"usb write rc={rc} n={sent}/{n} attempt={attempt}",
                  flush=True)
            self._abort_in()
        return False

    def close(self):
        handle, self.handle = self.handle, None
        if not handle:
            return
        for iface in (self.IFACE_DATA, self.IFACE_CMD):
            self.lib.libusb_release_interface(handle, iface)
        self.lib.libusb_close(handle)
        if self.ctx:
            self.lib.libusb_exit(self.ctx)
            self.ctx = None


def dump_recent(recent, words, now):
    """Print the remembered reply transfers, oldest first.

    One line per transfer: how long ago it started, how long the write
    took, its size, and the reads it answered as lba+count. The firmware
    records when a round of reads failed, and this is the other half: did
    the reads of that round arrive here, and when were they answered.
    """
    print(f"recent: {len(recent)} transfers, {len(words)} words waiting for END",
          flush=True)
    for started, took, nbytes, bursts in recent:
        reads = " | ".join(" ".join(f"{lba}+{count}" for lba, count in burst)
                           for burst in bursts)
        print(f"recent: -{(now - started) * 1000:.3f} ms  write {took * 1000:.3f} ms  "
              f"{nbytes} bytes  {reads}", flush=True)
    if words:
        print("recent: waiting " + " ".join(f"{w:08x}" for w in words[:64]), flush=True)


_REQ = struct.Struct("<II")
_ANS = struct.Struct("<III")
_STREAM_REQ = struct.Struct("<IIIII")
_STREAM_ANS = struct.Struct("<IIII")
# Opcode 6 replies are split so each datagram fits in one Ethernet frame.
_UDP6_ANS = struct.Struct("<IIIII")
_UDP8_REQ = struct.Struct("<IIII")
UDP_CHUNK = 1400


RELAY_MAX = 8 << 20
# A connected plugin that sends and receives nothing for this long is closed,
# so a stalled client cannot hold the USB session.
RELAY_IDLE = 2.0
# status != 0, dword count 0. The plugin fails the read and stops waiting.
_RELAY_FAIL = struct.pack("<IIII", MAGIC, OP_REPLY, 0, 1 << 24)


def _relay_listen(spec):
    """TCP listener for one raw FT601 exchange at a time.

    ``28475`` binds 0.0.0.0. ``127.0.0.1:28475`` binds that address.
    """
    if ":" in str(spec):
        host, port = str(spec).rsplit(":", 1)
    else:
        host, port = "0.0.0.0", spec
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, int(port)))
    sock.listen(1)
    sock.setblocking(False)
    host, port = sock.getsockname()[:2]
    print(f"relay listening on {host}:{port}", flush=True)
    return sock


def _udp_socket(spec, what):
    """Bind a non-blocking UDP socket. ``PORT`` is 0.0.0.0, or ``ADDR:PORT``."""
    if ":" in spec:
        host, port_s = spec.rsplit(":", 1)
        if not host:
            host = "0.0.0.0"
    else:
        host, port_s = "0.0.0.0", spec
    try:
        port = int(port_s)
    except ValueError:
        raise SystemExit(f"bad {what} port {spec!r}")
    if not 0 <= port <= 65535:
        raise SystemExit(f"bad {what} port {port}")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.setblocking(False)
    host, port = sock.getsockname()[:2]
    print(f"{what} listening on udp {host}:{port}", flush=True)
    return sock


class TunnelHub:
    """Local clients, answered on the FT601 only while the disk pipe is quiet.

    The TCP request is cookie, nwords, then nwords little-endian payload
    words. The answer is cookie, status, nwords, then the completion dwords.
    ``--udp6`` and ``--udp8`` are the same two opcodes on their own datagrams.
    """

    def __init__(self, tcp=None, udp6=None, udp8=None, udpraw=None, relay=None):
        self.sock = None
        if tcp is not None:
            host, port = tcp.rsplit(":", 1)
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind((host, int(port)))
            self.sock.listen(1)
            self.sock.setblocking(False)
            host, port = self.sock.getsockname()[:2]
            print(f"tunnel listening on {host}:{port}", flush=True)
        self.udp6 = _udp_socket(udp6, "opcode 6") if udp6 else None
        self.udp8 = _udp_socket(udp8, "opcode 8") if udp8 else None
        self.udpraw = _udp_socket(udpraw, "raw registers") if udpraw else None
        self.relay_listen = _relay_listen(relay) if relay else None
        self.relay_client = None
        self.relay_buf = bytearray()
        self.relay_need = None
        self.relay_wire = None
        self._relay_queued_at = None
        self.relay_active = None
        # Set when a relay client is dropped. The disk loop reopens the
        # FT601 and sends HELLO before it reads the disk again.
        self.resume_disk = False
        self.client = None
        self.buf = b""
        self.pending = None
        self.pending_stream = None
        self.pending_reg = None
        self.reg_nibbles = []
        self.raw_reads = None
        self._cookie = 1
        self.stream = None
        self.waiting = None
        self.waiting_since = None
        self.quiet_since = None
        # ("tcp", None), ("udp6"|"udp8"|"udpraw", address). Saved onto the
        # in-flight reply so the next datagram cannot redirect it.
        self.reply_to = ("tcp", None)

    def close(self):
        if self.client is not None:
            self.client.close()
            self.client = None
        if self.sock is not None:
            self.sock.close()
        for sock in (self.udp6, self.udp8, self.udpraw):
            if sock is not None:
                sock.close()
        self._drop_relay()
        if self.relay_listen is not None:
            self.relay_listen.close()
            self.relay_listen = None

    def _take_client(self):
        if self.sock is None or self.client is not None:
            return
        try:
            self.client, _addr = self.sock.accept()
        except BlockingIOError:
            return
        self.client.setblocking(False)
        self.buf = b""

    def _read_client(self):
        if self.client is None or self.pending is not None or self.waiting is not None:
            return
        try:
            # A 112 KiB LeechCore round is about 29 KiB of command. One
            # read takes the whole thing; 4 KiB at a time put a loop
            # between the request and the USB write.
            chunk = self.client.recv(256 * 1024)
        except BlockingIOError:
            return
        except ConnectionError:
            self.client.close()
            self.client = None
            self.buf = b""
            return
        if not chunk:
            self.client.close()
            self.client = None
            self.buf = b""
            return
        self.buf += chunk
        if len(self.buf) >= 4 and struct.unpack_from("<I", self.buf)[0] == STREAM_MSG:
            if len(self.buf) < _STREAM_REQ.size:
                return
            _magic, cookie, count, lo, hi = _STREAM_REQ.unpack_from(self.buf)
            self.buf = self.buf[_STREAM_REQ.size:]
            addr = (hi << 32) | lo
            self.reply_to = ("tcp", None)
            if count < 2 or count & 1 or count > STREAM_MAX_DWORDS or addr & 7:
                self._answer_stream(cookie, ST_BAD, 0, 0)
                return
            self.pending_stream = (cookie, addr, count, self.reply_to)
            return
        if len(self.buf) < _REQ.size:
            return
        cookie, nwords = _REQ.unpack_from(self.buf)
        if nwords > TUNNEL_MAX_WORDS or nwords % 2 or nwords < 2:
            self.reply_to = ("tcp", None)
            self._answer(cookie, ST_BAD, [])
            self.client.close()
            self.client = None
            self.buf = b""
            return
        need = _REQ.size + nwords * 4
        if len(self.buf) < need:
            return
        payload = array.array("I")
        payload.frombytes(self.buf[_REQ.size:need])
        self.buf = self.buf[need:]
        self.reply_to = ("tcp", None)
        self.pending = (cookie, payload, self.reply_to)

    def _sendto(self, sock, blob, addr):
        while True:
            try:
                sock.sendto(blob, addr)
                return
            except BlockingIOError:
                _, ready, _ = select.select([], [sock], [], 60)
                if not ready:
                    return
            except ConnectionError:
                return

    def _read_udp(self):
        """Take one datagram when no request is already queued."""
        if (self.pending is not None or self.pending_stream is not None
                or self.pending_reg is not None
                or self.stream is not None or self.waiting is not None):
            return
        for take, sock in ((self._take_udp6, self.udp6),
                           (self._take_udp8, self.udp8),
                           (self._take_udpraw, self.udpraw)):
            if sock is None:
                continue
            try:
                data, addr = sock.recvfrom(65535)
            except BlockingIOError:
                continue
            take(data, addr)
            return

    def _take_udp6(self, data, addr):
        if len(data) < 4:
            return
        cookie = struct.unpack_from("<I", data)[0]
        self.reply_to = ("udp6", addr)
        if len(data) < _REQ.size or (len(data) - _REQ.size) % 4:
            self._answer(cookie, ST_BAD, [])
            return
        cookie, nwords = _REQ.unpack_from(data)
        if (nwords < 2 or nwords % 2 or nwords > TUNNEL_MAX_WORDS
                or _REQ.size + nwords * 4 != len(data)):
            self._answer(cookie, ST_BAD, [])
            return
        payload = array.array("I")
        payload.frombytes(data[_REQ.size:])
        self.pending = (cookie, payload, self.reply_to)

    def _take_udp8(self, data, addr):
        if len(data) < 4:
            return
        self.reply_to = ("udp8", addr)
        if len(data) != _UDP8_REQ.size:
            cookie = struct.unpack_from("<I", data)[0]
            self._answer_stream(cookie, ST_BAD, 0, 0)
            return
        cookie, count, lo, hi = _UDP8_REQ.unpack(data)
        phys = (hi << 32) | lo
        if count < 2 or count & 1 or count > STREAM_MAX_DWORDS or phys & 7:
            self._answer_stream(cookie, ST_BAD, 0, 0)
            return
        self.pending_stream = (cookie, phys, count, self.reply_to)

    def _take_udpraw(self, data, addr):
        if _is_inactivity_arm(data):
            return
        frames = register_frames(data)
        self.reply_to = ("udpraw", addr)
        if not frames:
            got = memory_request(data)
            if got is None:
                self._sendto(self.udpraw, b"", addr)
                return
            beats, self.raw_reads = got
            if not beats:
                self._answer(0, ST_OK, [])
                return
            if not isinstance(beats, array.array):
                beats = array.array("I", beats)
            self._cookie = (self._cookie + 1) & 0xFFFFFFFF or 1
            self.pending = (self._cookie, beats, ("udpraw", addr))
            return
        self._cookie = (self._cookie + 1) & 0xFFFFFFFF or 1
        self.pending_reg = (self._cookie, frames, ("udpraw", addr))

    def _send_udp6(self, addr, cookie, status, payload):
        if isinstance(payload, array.array):
            raw = payload.tobytes()
        elif payload:
            raw = struct.pack(f"<{len(payload)}I", *payload)
        else:
            raw = b""
        total = len(raw) // 4
        off = 0
        while True:
            chunk = raw[off:off + UDP_CHUNK]
            n = len(chunk) // 4
            pkt = _UDP6_ANS.pack(cookie & 0xFFFFFFFF, status, total, off // 4, n) + chunk
            self._sendto(self.udp6, pkt, addr)
            off += n * 4
            if n == 0 or off >= len(raw):
                break

    def _send_client(self, blob):
        """Write `blob` to the tunnel client.

        The socket is non-blocking so a disk poll is never stuck behind
        it. A reply larger than the socket buffer used to raise and drop
        the connection after a few megabytes.
        """
        if self.client is None:
            return
        view = memoryview(blob)
        while len(view):
            try:
                sent = self.client.send(view)
            except BlockingIOError:
                _, ready, _ = select.select([], [self.client], [], 60)
                if not ready:
                    self.client.close()
                    self.client = None
                    return
                continue
            except ConnectionError:
                self.client.close()
                self.client = None
                return
            if not sent:
                self.client.close()
                self.client = None
                return
            view = view[sent:]

    def _send_raw(self, blob, addr):
        step = _FT_UDP_BYTES
        for off in range(0, len(blob), step):
            self._sendto(self.udpraw, blob[off:off + step], addr)

    def _answer(self, cookie, status, payload):
        kind, dest = self.reply_to
        if kind == "udpraw":
            reads = self.raw_reads or []
            self.raw_reads = None
            groups = len(reads)
            framed = (status == ST_OK and groups
                      and all(nwords == 32 for _t, _l, nwords, _b in reads)
                      and len(payload) >= 40 * groups)
            if framed:
                blob = _copy_records(payload, groups)
            else:
                blob = ft601_memory_reply(reads, payload, status == ST_OK)
            self._send_raw(blob, dest)
            return
        if kind == "udp6":
            self._send_udp6(dest, cookie, status, payload)
            return
        if self.client is None:
            return
        blob = _ANS.pack(cookie & 0xFFFFFFFF, status, len(payload))
        if isinstance(payload, array.array):
            blob += payload.tobytes()
        elif payload:
            blob += struct.pack(f"<{len(payload)}I", *payload)
        self._send_client(blob)

    def _answer_stream(self, cookie, status, count, first):
        kind, dest = self.reply_to
        if kind == "udp8":
            blob = _STREAM_ANS.pack(cookie & 0xFFFFFFFF, status, count, first & 0xFFFFFFFF)
            self._sendto(self.udp8, blob, dest)
            return
        if self.client is None:
            return
        blob = _STREAM_ANS.pack(cookie & 0xFFFFFFFF, status, count, first & 0xFFFFFFFF)
        self._send_client(blob)

    def absorb(self, words):
        """Pull one STREAM payload and its REPLY trailer out of `words`.

        Data dwords are discarded apart from the first, which is returned to
        the client so a known page can be checked without keeping the rest.
        """
        st = self.stream
        if st is None:
            return
        early = st.get("early")
        if early:
            need = st["count"] - st["got"]
            take = min(len(early), need)
            if take:
                if st["got"] == 0:
                    st["first"] = early[0]
                if st.get("keep") is not None:
                    st["keep"].extend(early[:take])
                del early[:take]
                st["got"] += take
            if early and st["got"] >= st["count"]:
                words[:0] = early
                del early[:]
        need = st["count"] - st["got"]
        if need and words:
            take = min(len(words), need)
            if st["got"] == 0:
                st["first"] = words[0]
            if st.get("keep") is not None:
                st["keep"].extend(words[:take])
            del words[:take]
            st["got"] += take
        if st["got"] < st["count"]:
            return
        got = pop_reply(words)
        if got is None:
            return
        # This read was copied, not swapped. The trailer is the last tunnel
        # word: anything after it is a disk or CPU word, still in link order.
        if words:
            _byteswap_inplace(words)
        cookie, status, _payload = got
        if cookie != st["cookie"]:
            status = ST_BAD
        self.reply_to = st.get("reply_to", self.reply_to)
        if st.get("keep") is not None:
            dt = time.perf_counter() - st["t0"]
            nbytes = st["got"] * 4
            rate = nbytes / dt / 1e6 if dt else 0
            print(f"tunnel {nbytes} bytes in {dt:.3f}s  {rate:.3f} MB/s  status {status}",
                  flush=True)
            self._answer(cookie, status, st["keep"])
            self.stream = None
            return
        dt = time.perf_counter() - st["t0"]
        nbytes = st["got"] * 4
        rate = nbytes / dt / 1e6 if dt else 0
        print(f"stream {nbytes} bytes in {dt:.3f}s  {rate:.3f} MB/s  status {status}",
              flush=True)
        self._answer_stream(cookie, status, st["got"], st["first"])
        self.stream = None

    def ready(self, words, now):
        """True once a request is waiting and the disk pipe has nothing in it."""
        if self.waiting is not None or self.stream is not None:
            return False
        if (self.pending is None and self.pending_stream is None
                and self.pending_reg is None):
            return False
        if words:
            self.quiet_since = None
            return False
        return True

    def send(self, dev):
        if self.pending_reg is not None:
            cookie, frames, self.reply_to = self.pending_reg
            # Bit 12 is the read. The type nibble is what the host matches.
            self.reg_nibbles = [(hi >> 8) & 3 for _lo, hi in frames if (hi >> 12) & 1]
            dev.write(swap_words(pack_reg(cookie, frames)))
            self.waiting = cookie
            self.waiting_since = time.monotonic()
            self.pending_reg = None
            self.quiet_since = None
            return
        if self.pending_stream is not None:
            cookie, addr, count, self.reply_to = self.pending_stream
            end = getattr(dev, "end_read", None)
            if end is not None:
                end()
            dev.write(swap_words(pack_stream(cookie, addr, count)))
            prime = getattr(dev, "prime_stream", None)
            if prime is not None:
                prime(max(count * 8, 64 * 1024), 1)
            self.stream = {"cookie": cookie, "count": count, "got": 0,
                           "first": 0, "t0": time.perf_counter(),
                           "reply_to": self.reply_to}
            self.pending_stream = None
            self.quiet_since = None
            return
        cookie, payload, self.reply_to = self.pending
        expect = tunnel_read_dwords(payload)
        if expect is None:
            self._answer(cookie, ST_BAD, [])
            self.pending = None
            self.quiet_since = None
            return
        blob = swap_words(pack_tunnel(cookie, payload))
        early = array.array("I")
        t0 = time.perf_counter()
        # OUT while IN is closed. Arming first lets the idle filler hold
        # the chip, and the command never leaves the host.
        end = getattr(dev, "end_read", None)
        if end is not None:
            end()
        fed = getattr(dev, "write_fed", None) if expect >= 256 else None
        if fed is not None:
            ok, early = fed(blob)
            if not ok:
                self._answer(cookie, ST_PCIE, [])
                self.pending = None
                self.quiet_since = None
                return
        else:
            dev.write(blob)
        prime = getattr(dev, "prime_stream", None)
        if prime is not None:
            # Two bytes of session per payload byte, so the trailer still
            # fits when the read is several megabytes. One posted read:
            # cancelling the ones behind a short packet is the gap.
            prime(max((expect or 1) * 8, 64 * 1024), 1)
        self.stream = {"cookie": cookie, "count": expect, "got": 0,
                       "first": 0, "keep": array.array("I"), "early": early, "t0": t0,
                       "reply_to": self.reply_to}
        self.pending = None
        self.quiet_since = None

    def abort_stream(self):
        """Answer a tunnel read that stopped producing data, and drop it.

        The host is sitting in FT_ReadPipe until a marker shows up. A
        completion that never arrives used to leave that read, and every
        connect after it, waiting on a socket this loop no longer reads.
        """
        st = self.stream
        if st is None:
            return
        self.reply_to = st.get("reply_to", self.reply_to)
        cookie = st["cookie"]
        print(f"tunnel stalled after {st['got']} of {st['count']} dwords", flush=True)
        self.stream = None
        self._answer(cookie, ST_PCIE, [])

    def complete(self, cookie, status, payload):
        if self.waiting != cookie:
            return False
        self.waiting = None
        self.waiting_since = None
        if self.reply_to[0] == "udpraw":
            nibbles = self.reg_nibbles
            self.reg_nibbles = []
            if status != ST_OK:
                blob = ft601_config_reply([], [])
            else:
                n = min(len(payload), len(nibbles))
                blob = ft601_config_reply(list(payload)[:n], nibbles[:n])
            self._sendto(self.udpraw, blob, self.reply_to[1])
            return True
        self._answer(cookie, status, payload)
        return True

    def expire(self, now):
        """Drop a register reply that the CPU did not send."""
        if self.waiting is None or self.waiting_since is None:
            return
        if now - self.waiting_since < 0.2:
            return
        self.waiting = None
        self.waiting_since = None
        if self.reply_to[0] == "udpraw":
            self._sendto(self.udpraw, b"", self.reply_to[1])

    def poll(self):
        self._take_client()
        self._read_client()
        self._read_udp()
        self._read_relay()
        self._expire_relay(time.monotonic())

    def serve_relay(self, dev, words):
        """Write one queued relay buffer and stream the IN bytes back.

        ``words`` is unused. Disk traffic is left alone while a relay
        client is connected; the USB session stays armed for the next batch.
        """
        del words
        wire = self.relay_wire
        queued = self._relay_queued_at
        self.relay_wire = None
        self._relay_queued_at = None
        if os.environ.get("NVME_PROFILE") == "1" and queued is not None:
            print(f"relay queue {(time.perf_counter() - queued) * 1000:.3f} ms "
                  f"wire={len(wire)}", flush=True)
        fn = getattr(dev, "relay", None)
        if fn is None:
            print("ft601 relay is not available on this usb backend", flush=True)
            self._send_relay_bytes(_RELAY_FAIL)
            return
        ok = fn(wire, self._send_relay_bytes)
        if not ok:
            self._send_relay_bytes(_RELAY_FAIL)
            # A truncated relay write leaves the tunnel engine waiting for the
            # rest of the frame. The gateware gap watchdog resets it once RX
            # goes quiet, but that takes a no-progress window; raise resume_disk
            # now so the serve loop re-HELLOes promptly instead of sitting
            # through HELLO_PERIOD with the next message eaten as payload.
            self.resume_disk = True

    def _drop_relay(self):
        if self.relay_client is not None:
            self.relay_client.close()
            self.relay_client = None
        self.relay_buf = bytearray()
        self.relay_need = None
        self.relay_wire = None
        self._relay_queued_at = None
        self.relay_active = None
        self.resume_disk = True

    def _touch_relay(self):
        self.relay_active = time.monotonic()

    def _expire_relay(self, now):
        """Close a plugin that has stopped sending and stopped reading."""
        if self.relay_client is None or self.relay_wire is not None:
            return
        if self.relay_active is None or now - self.relay_active < RELAY_IDLE:
            return
        print("ft601 relay client idle, dropped", flush=True)
        self._drop_relay()

    def _send_relay_bytes(self, blob):
        """Write raw reply bytes. The plugin reads until the trailer."""
        if self.relay_client is None or not blob:
            return
        try:
            self.relay_client.settimeout(2)
            self.relay_client.sendall(blob)
            self.relay_client.setblocking(False)
        except OSError:
            self._drop_relay()
            return
        self._touch_relay()

    def _read_relay(self):
        if self.relay_listen is None or self.relay_wire is not None:
            return
        if self.relay_client is None:
            try:
                client, _addr = self.relay_listen.accept()
            except BlockingIOError:
                return
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            client.setblocking(False)
            self.relay_client = client
            self.relay_buf = bytearray()
            self.relay_need = None
            self._touch_relay()
        try:
            chunk = self.relay_client.recv(256 * 1024)
        except BlockingIOError:
            return
        if not chunk:
            self._drop_relay()
            return
        self._touch_relay()
        self.relay_buf += chunk
        if self.relay_need is None and len(self.relay_buf) >= 4:
            n = struct.unpack_from("<I", self.relay_buf)[0]
            if n < 16 or n > RELAY_MAX:
                self._drop_relay()
                return
            self.relay_need = 4 + n
        if self.relay_need is not None and len(self.relay_buf) >= self.relay_need:
            self.relay_wire = bytes(self.relay_buf[4:self.relay_need])
            self._relay_queued_at = time.perf_counter()
            del self.relay_buf[:self.relay_need]
            self.relay_need = None


def _stopped(stop):
    return stop is not None and stop.is_set()


# One core-register read. The firmware answers opcode 9 and does not
# answer HELLO, so this is the check that the CPU parsed a message.
_HELLO_CHECK = (0x00000000, 0x00001377)


def _reply_seen(dev, cookie, wait_s, stop=None):
    """True when a REPLY with `cookie` arrives."""
    words = []
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if _stopped(stop):
            return False
        left_ms = max(1, int((deadline - time.monotonic()) * 1000))
        new = dev.read_words(min(50, left_ms))
        if not new:
            time.sleep(0.005)
            continue
        words.extend(int(w) for w in new)
        while True:
            got = pop_reply(words)
            if got is None:
                break
            if got[0] == cookie:
                return True
    return False


def _offer_hello(dev, hello, label, tries=4, pause=0.002, reply_s=0.15,
                  stop=None):
    """Send HELLO once the tunnel engine has given up on any stalled frame.

    A word that is not the magic makes the firmware drop the FIFO, and a
    HELLO already queued behind that word is dropped with it. A tunnel
    message that is still short of its word count is not dropped by the
    CPU: the steer counts every following word, HELLO included, as
    payload. Such a frame is abandoned by the engine's own no-progress
    timeout (the gateware gap watchdog) once RX goes quiet; the reply
    wait below outlasts that window, so a later HELLO lands on a released
    steer. HELLO goes out alone, and a register read follows. A reply
    means the CPU parsed that read, so the HELLO in front of it was
    parsed too. No reply, both are sent again.
    """
    end = getattr(dev, "end_read", None)
    for attempt in range(tries):
        if _stopped(stop):
            return False
        if end is not None:
            end()
        time.sleep(pause)
        if _stopped(stop):
            return False
        if not dev.write(hello):
            print(f"{label}, HELLO write failed", flush=True)
            return False
        time.sleep(pause)
        if end is not None:
            end()
        cookie = 0xC0FFEE00 + attempt
        if not dev.write(swap_words(pack_reg(cookie, [_HELLO_CHECK]))):
            print(f"{label}, HELLO check write failed", flush=True)
            return False
        if _reply_seen(dev, cookie, reply_s, stop):
            print(f"{label}, HELLO accepted", flush=True)
            return True
        print(f"{label}, HELLO not answered, try {attempt + 1}", flush=True)
    print(f"{label}, HELLO not confirmed", flush=True)
    return False


def _resume_disk(dev, hello):
    """Confirm HELLO before the disk pipe is read again."""
    return _offer_hello(dev, hello, "relay closed")


def serve(dev, image, tunnel=None, stop=None, ready=None, reload=None, debug=None):
    """Answer disk reads until the FT601 drops or `stop` is set.

    `stop` is a threading.Event. The loop notices it between USB reads, so
    a caller waiting in stop() returns after the transfer already in flight.
    `ready` is set once HELLO has been accepted, before disk traffic.
    `reload` is a threading.Event: when set, the loop sends one OP_RELOAD
    frame and clears it. No REPLY is ever read for it: the IPROG reset
    surfaces as Ft601Lost on the next USB op.
    `debug` is a callable returning a pending `_ServeCall` (or None); it is
    serviced at a safe idle point between disk bursts so callers can use the
    live device without opening a second handle.

    With NVME_SERVE_PROFILE=1, one timing summary is printed when serving
    ends; when the variable is off nothing here constructs a profiler.
    """
    if not serve_profile_enabled():
        return _serve(dev, image, tunnel=tunnel, stop=stop, ready=ready,
                      reload=reload, debug=debug)
    profile = ServeProfile()
    setter = getattr(image, "set_profiler", None)
    if setter is not None:
        setter(profile)
    try:
        return _serve(dev, image, tunnel=tunnel, stop=stop, ready=ready,
                      reload=reload, debug=debug, profile=profile)
    finally:
        if setter is not None:
            setter(None)
        print(profile.report(), flush=True)


def _serve(dev, image, tunnel=None, stop=None, ready=None, reload=None,
           debug=None, profile=None):
    """Run the disk serve loop; `profile` is only set by opt-in profiling."""
    nblocks = len(image) // BLOCK
    hello = swap_words(pack_hello(nblocks))
    while not _offer_hello(dev, hello, "startup", stop=stop):
        if _stopped(stop):
            return
        time.sleep(0.2)
    if ready is not None:
        ready.set()
    where = getattr(image, "kind", "resident")
    note = ""
    if where == "synthetic":
        note = f": {image.file_count} files, {image.data_bytes} bytes"
    elif isinstance(image, DiskImage) and image.file_size != len(image):
        note = f", file is {image.file_size} bytes"
    print(f"serving {nblocks} blocks ({len(image)} bytes, {where}{note})", flush=True)
    out = bytearray(OUT_BYTES)
    words = []
    last_data = last_hello = time.monotonic()
    # Totals for the current run of back-to-back writes, printed when it ends.
    writes = bursts = sent = 0
    write_s = gap_s = 0.0
    last_write = None
    # The last transfers, for a look back after the firmware reports a fault.
    # SIGUSR1 asks for them. The handler only sets a flag: the list is
    # printed from this loop, between transfers.
    recent = collections.deque(maxlen=RECENT_WRITES)
    odd = []
    asked = [False]
    profile_turn_start = None
    # signal() is only legal on the main thread. A DiskServer thread skips it.
    if (threading.current_thread() is threading.main_thread()
            and hasattr(signal, "SIGUSR1")):
        signal.signal(signal.SIGUSR1, lambda signum, frame: asked.__setitem__(0, True))
    while True:
        if _stopped(stop):
            return
        # Service a pending serve-thread call (e.g. a debug-register read)
        # before touching the disk pipe, so it never races a burst and its
        # reply words never mix into `words`.
        if debug is not None:
            call = debug()
            if call is not None:
                try:
                    call.result = call.fn(dev)
                except BaseException as exc:
                    call.error = exc
                finally:
                    call.done.set()
                continue
        if reload is not None and reload.is_set():
            reload.clear()
            dev.write(swap_words(pack_reload()))
        # A tunnel reply can sit in front of a disk burst, or inside one
        # if the two directions met in the same read. Take it before the
        # disk parser, and again from whatever take_burst steps over.
        if tunnel is not None:
            tunnel.expire(time.monotonic())
            tunnel.poll()
            if tunnel.resume_disk:
                tunnel.resume_disk = False
                del words[:]
                del odd[:]
                if _stopped(stop):
                    return
                if _resume_disk(dev, hello):
                    last_hello = time.monotonic()
            if tunnel.stream is not None:
                tunnel.absorb(words)
                if tunnel.stream is not None:
                    left = tunnel.stream["count"] - tunnel.stream["got"]
                    read = getattr(dev, "read_continued", None)
                    if read is None:
                        new = dev.read_words(1000, link_swapped=False)
                    else:
                        new = read(1000, max(left * 8, 64 * 1024),
                                   link_swapped=False)
                    now = time.monotonic()
                    if new:
                        # Count this chunk in place. Only a short tail, the
                        # reply that follows the data, is kept on `words`.
                        tunnel.absorb(new)
                        if new:
                            words.extend(new)
                        last_data = now
                    if tunnel.stream is not None:
                        now = time.monotonic()
                        st = tunnel.stream
                        mark = (st["got"], len(words))
                        if mark != st.get("_mark"):
                            st["_mark"] = mark
                            st["_mark_at"] = now
                        elif now - st["_mark_at"] > _STREAM_STALL:
                            tunnel.abort_stream()
                            end = getattr(dev, "end_read", None)
                            if end is not None:
                                end()
                        continue
                end = getattr(dev, "end_read", None)
                if end is not None:
                    end()
            while True:
                got = pop_reply(words)
                if got is None:
                    break
                tunnel.complete(*got)
        # Every burst that has fully arrived is answered in one transfer.
        n = 0
        answered = []
        while n + BURST_BYTES <= len(out):
            found = []
            reads = take_burst(words, odd, found)
            if tunnel is not None:
                for got in found:
                    tunnel.complete(*got)
            if reads is None:
                break
            if profile is not None:
                tp0 = time.perf_counter()
            n = pack_replies(out, n, image, reads)
            if profile is not None:
                profile.note_pack(time.perf_counter() - tp0)
                profile.note_reads(reads)
            answered.append(reads)
        k = len(answered)
        if odd:
            # A header word went missing or came twice on the way here.
            for kind, raw in odd:
                print(f"odd {kind}, {len(raw)} words: "
                      + " ".join(f"{w:x}" for w in raw[:96]), flush=True)
            del odd[:]
        if n == 0:
            now = time.monotonic()
            if tunnel is not None:
                # The reply was just handed to the client, so the next
                # round may already be sitting on the socket.
                tunnel.poll()
                if tunnel.resume_disk:
                    tunnel.resume_disk = False
                    del words[:]
                    del odd[:]
                    if _stopped(stop):
                        return
                    if _resume_disk(dev, hello):
                        last_hello = time.monotonic()
                if (tunnel.relay_wire is not None and tunnel.waiting is None
                        and tunnel.stream is None):
                    tunnel.serve_relay(dev, words)
                    continue
                if tunnel.ready(words, now):
                    tunnel.send(dev)
                if tunnel.stream is not None:
                    continue
            # A relay client keeps the IN session armed. read_words aborts
            # that session, so the disk read waits until the client leaves.
            if tunnel is not None and tunnel.relay_client is not None:
                try:
                    select.select([tunnel.relay_client], [], [], 0.02)
                except (OSError, ValueError):
                    pass
                continue
            # The relay left the IN session armed. Drop what it already
            # queued before the disk parser reads the pipe.
            if getattr(dev, "_order", None):
                drop = getattr(dev, "_drain_preamble", None)
                if drop is not None:
                    drop()
                dev.end_read()
            # Short enough that stop() is not stuck behind an idle read
            # while a disk reply is what actually blocks the thread.
            if profile is not None:
                tw0 = time.perf_counter()
            new = dev.read_words(min(dev.TIMEOUT_MS, 200))
            if profile is not None:
                profile.note_wait(time.perf_counter() - tw0)
            now = time.monotonic()
            if asked[0]:
                asked[0] = False
                dump_recent(recent, words, time.perf_counter())
            if new:
                if profile is not None and profile_turn_start is None:
                    profile_turn_start = time.perf_counter()
                    profile.note_activity_start(profile_turn_start)
                words.extend(new)
                last_data = now
                continue
            # The idle stream is filler, so a quiet pipe still returns here
            # many times a millisecond. Everything below goes by the clock.
            if words and now - last_data > STALE_BURST:
                print(f"burst dropped, {len(words)} words and no END", flush=True)
                dump_recent(recent, words, time.perf_counter())
                del words[:]
            if now - max(last_data, last_hello) > HELLO_PERIOD:
                dev.write(hello)
                last_hello = now
            if writes and now - last_data > STATS_IDLE:
                if writes >= STATS_MIN_WRITES:
                    print(f"run writes={writes} bursts={bursts} bytes={sent} "
                          f"write_ms={write_s * 1000 / writes:.3f} "
                          f"gap_ms={gap_s * 1000 / max(writes - 1, 1):.3f}",
                          flush=True)
                writes = bursts = sent = 0
                write_s = gap_s = 0.0
                last_write = None
            continue
        t0 = time.perf_counter()
        if not dev.write(out, n):
            if _stopped(stop):
                return
            print(f"data write failed, {k} bursts", flush=True)
            last_write = None
            continue
        t1 = time.perf_counter()
        recent.append((t0, t1 - t0, n, answered))
        if profile is not None:
            profile.note_write(t1 - t0, n, k, when=t1)
            if profile_turn_start is not None:
                profile.note_turnaround(
                    t1 - profile_turn_start,
                    pack_s=t0 - profile_turn_start,
                    write_s=t1 - t0,
                    nbytes=n,
                    bursts=k,
                )
                profile_turn_start = None
        if last_write is not None:
            gap_s += t0 - last_write
        last_write = t1
        write_s += t1 - t0
        writes += 1
        bursts += k
        sent += n


# One PCILeech v4 read of core read-only register 0. Data and mask are zero,
# the address is 0, and the flags byte is the read bit plus destination core.
# The write bit is clear, so neither image changes a register. PCILeech
# answers with magic 0xab89. These two words are not the NVMe header magic,
# so that image drains them and sends nothing back.
_CORE_READ = bytes((0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x13, 0x77))
_CORE_MAGIC = 0xAB89


def _sees_core_magic(words):
    """True when a reply word carries the PCILeech core magic."""
    pair = b"\x89\xab"
    flipped = b"\xab\x89"
    for word in words:
        raw = int(word).to_bytes(4, "little")
        if pair in raw or flipped in raw:
            return True
    return False


def _probe_abort_read(dev):
    abort = getattr(dev, "abort_read", None)
    if abort is not None:
        abort()
        return
    end = getattr(dev, "end_read", None)
    if end is not None:
        end()


def _probe_write(dev, data):
    write = getattr(dev, "probe_write", None)
    if write is not None:
        return write(data)
    _probe_abort_read(dev)
    return dev.write(data)


def probe_gateware(dev, timeout=50):
    """Return ``pcileech`` or ``nvme`` for the gateware on this FT601.

    ``timeout`` is in milliseconds, matching the FT601 read primitives.
    The IN session is closed before the command and again before returning,
    including when the NVMe image answers with idle pads. An armed IN session
    is what makes the chip refuse the next OUT.
    """
    # Drop a reply already sitting in the pipe, then close that session so
    # the command below is not stuck behind it. This is only a flush, so do
    # not spend the whole probe timeout here on a quiet pipe.
    flushed = dev.read_words(min(timeout, 50))
    _probe_abort_read(dev)
    if not _probe_write(dev, _CORE_READ):
        _probe_abort_read(dev)
        raise RuntimeError("ft601 probe write failed")
    read = getattr(dev, "probe_read_words", None) or dev.read_words
    deadline = time.monotonic() + timeout / 1000.0
    try:
        while True:
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            words = read(max(1, remaining_ms))
            if _sees_core_magic(words):
                return "pcileech"
            if not words:
                time.sleep(0.002)
        return "nvme"
    finally:
        _probe_abort_read(dev)


def query_gateware_version(dev, timeout=1.0, cookie=0x56455253):
    """Ask the NVMe gateware for its build version string, or None."""
    if not _probe_write(dev, swap_words(pack_version(cookie))):
        _probe_abort_read(dev)
        raise RuntimeError("ft601 version write failed")
    try:
        deadline = time.monotonic() + timeout
        words = []
        while True:
            left_ms = int((deadline - time.monotonic()) * 1000)
            if left_ms <= 0:
                return None
            chunk = dev.read_words(min(50, left_ms))
            words.extend(chunk)
            reply = pop_reply(words)
            if reply is None:
                continue
            reply_cookie, status, payload = reply
            if reply_cookie != cookie:
                continue
            if status != ST_OK:
                return None
            data = logical_to_wire(payload)
            nul = data.find(b"\x00")
            if nul >= 0:
                data = data[:nul]
            return data.decode("ascii", errors="replace")
    finally:
        _probe_abort_read(dev)


class GatewareInfo(NamedTuple):
    """What is loaded on the FT601, and its NVMe build version.

    ``kind`` is ``"pcileech"`` or ``"nvme"``. ``version`` is the NVMe
    firmware's build string when the image reports one, otherwise ``None``.
    PCILeech builds always carry ``version=None``: the 4.14 they report is the
    PCILeech compatibility register, not this gateware's build version.
    """

    kind: str
    version: Optional[str]



def probe_gateware_info(server=None, *, lib=None, timeout=50):
    """Probe the connected FT601 gateware kind and version.

    ``timeout`` is the kind-probe read timeout in milliseconds; the separate
    NVMe version query uses its own one-second deadline.
    """
    if server is not None and getattr(server, "running", False):
        version = getattr(server, "_version", None)
        return GatewareInfo("nvme", version)
    if lib is None:
        lib = getattr(server, "_lib", None) or "libftd3xx.so"
    dev = open_ft601(lib, wait=False)
    try:
        kind = probe_gateware(dev, timeout=timeout)
        version = None
        if kind == "nvme":
            try:
                version = query_gateware_version(dev)
            except Exception:
                version = None
        return GatewareInfo(kind, version)
    finally:
        end = getattr(dev, "end_read", None)
        if end is not None:
            try:
                end()
            except Exception:
                pass
        dev.close()

def open_ft601(libname, wait=False):
    """Open the FT601. The first attempt exits if it is absent.

    After a disconnect, wait until 0403:601f is back and open that device.
    A fresh open sends no traffic; the caller sends HELLO.
    """
    announced = False
    while True:
        try:
            dev = _Ft601(libname)
            print(f"opened FT601 via {libname}", flush=True)
            return dev
        except OSError as exc:
            if not announced:
                print(f"{libname} unavailable ({exc}); using libusb", flush=True)
                announced = True
        try:
            return _LibusbFt601()
        except Ft601Missing:
            if not wait:
                raise SystemExit("FT601 (0403:601f) not found")
            time.sleep(0.5)


def reload_gateware(lib="libftd3xx.so"):
    """Open FT601, send OP_RELOAD after aborting IN, and close.

    Returns True when the reload frame was accepted by EP_OUT.
    """
    dev = open_ft601(lib, wait=False)
    try:
        ok = _probe_write(dev, swap_words(pack_reload()))
        return ok
    finally:
        _probe_abort_read(dev)
        try:
            dev.close()
        except Exception:
            pass


def reset_ft601_usb():
    """Reset the FT601 USB device through libusb, then close the handle."""
    dev = _LibusbFt601()
    try:
        return dev.reset_device()
    finally:
        try:
            dev.close()
        except Exception:
            pass


def wait_for_ft601(lib="libftd3xx.so", timeout=5.0):
    """Poll until the FT601 can be opened again after a USB reset."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            dev = open_ft601(lib, wait=False)
            dev.close()
            return True
        except (SystemExit, OSError, Ft601Missing, Ft601Lost):
            time.sleep(0.25)
    return False


def send_reload(lib):
    """Fire-and-forget RELOAD frame.

    An IPROG reload kills the FPGA CPU, so no REPLY can ever arrive and
    none is waited for: open, write the swapped header, close.
    """
    return reload_gateware(lib)


_LIVE_SERVERS = set()


def _stop_live_servers():
    """Close every server still running when this process is leaving."""
    for server in list(_LIVE_SERVERS):
        try:
            server.stop()
        except Exception as exc:
            print(f"disk server stop failed: {exc}", flush=True)


atexit.register(_stop_live_servers)


def _close_image(image):
    """Close an image object, if it owns a descriptor (bytes have no close)."""
    close = getattr(image, "close", None)
    if close is not None:
        close()


class _ServeCall:
    """One call executed on the serve thread, which owns the FT601 device.

    DiskServer.run_in_serve() drops one of these for the serve loop to pick up
    at a safe idle point, so a caller (e.g. the debug-register dump) can use the
    live device without opening a second libusb handle.
    """

    __slots__ = ("fn", "result", "error", "done")

    def __init__(self, fn):
        self.fn = fn
        self.result = None
        self.error = None
        self.done = threading.Event()


class DiskServer:
    """Disk server on a background thread.

    start() serves until HELLO is accepted, then returns. The FT601 is
    opened on that thread, as in the standalone process. stop() tells that
    thread to leave, joins it, and releases the chip. Call it before the
    window goes away. This class does not install signal handlers: the
    application does that from its main thread, and calls stop() from the
    handler. The standalone main() installs SIGTERM itself. The thread is
    not a daemon: if it is not joined, the process stays up with no window.
    """

    def __init__(self, image=None, *, files=None, files_from=None,
                 size=None, label=None, load=False, lib="libftd3xx.so",
                 tunnel=None, udp6=None, udp8=None, udpraw=None, relay=None):
        has_files = files is not None or files_from is not None
        if load and has_files:
            raise ValueError("load cannot be used with files")
        if image is not None and has_files:
            raise ValueError("image and files are mutually exclusive")
        if not has_files:
            if size is not None:
                raise ValueError("size requires files or files_from")
            if label is not None:
                raise ValueError("label requires files or files_from")
            if image is None:
                raise ValueError("image or files is required")

        if files is None:
            file_paths = None
        elif isinstance(files, (str, bytes, os.PathLike)):
            file_paths = [os.fsdecode(os.fspath(files))]
        else:
            try:
                items = list(files)
            except TypeError:
                raise ValueError("files must be a path or iterable of paths")
            file_paths = []
            for item in items:
                if not isinstance(item, (str, bytes, os.PathLike)):
                    raise ValueError(f"invalid file path: {item!r}")
                file_paths.append(os.fsdecode(os.fspath(item)))

        if files_from is None:
            list_path = None
        elif isinstance(files_from, (str, bytes, os.PathLike)):
            list_path = os.fsdecode(os.fspath(files_from))
        else:
            raise ValueError("files_from must be a path")

        if size is None:
            size_bytes = None
        elif isinstance(size, bool) or not isinstance(size, (int, str)):
            raise ValueError(
                "size must be an integer byte count or a string like 8M")
        elif isinstance(size, int):
            if size <= 0:
                raise ValueError("size must be positive")
            size_bytes = size
        else:
            size_bytes = parse_size(size)

        if label is not None and not isinstance(label, str):
            raise ValueError("label must be a string")

        self._image_path = image
        self._files = file_paths
        self._files_from = list_path
        self._size = size_bytes
        self._label = label
        self._load = load
        self._lib = lib
        self._tunnel_addr = tunnel
        self._udp6 = udp6
        self._udp8 = udp8
        self._udpraw = udpraw
        self._relay = relay
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._reload = threading.Event()
        self._reload_armed = False
        self._lock = threading.Lock()
        self._thread = None
        self._dev = None
        self._image = None
        self._tunnel = None
        self._version = None
        self.error = None
        self._serve_call = None
        self._serve_call_lock = threading.Lock()

    @property
    def running(self):
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self, timeout=30):
        """Serve on one thread, and return once HELLO has been accepted."""
        with self._lock:
            if self.running:
                raise RuntimeError("disk server is already running")
            self._stop.clear()
            self._ready.clear()
            self._reload.clear()
            self._reload_armed = False
            self.error = None
            self._version = None
            image = None
            tunnel = None
            try:
                if self._files is not None or self._files_from is not None:
                    paths = list(self._files or [])
                    if self._files_from is not None:
                        paths += _read_files_from(self._files_from)
                    image = SyntheticExt4(
                        paths, size=self._size, label=self._label or "")
                else:
                    image = (load_image(self._image_path) if self._load
                             else open_image(self._image_path))
                if (self._tunnel_addr or self._udp6 or self._udp8
                        or self._udpraw or self._relay):
                    tunnel = TunnelHub(
                        self._tunnel_addr, self._udp6, self._udp8,
                        self._udpraw, self._relay)
            except BaseException:
                _close_image(image)
                if tunnel is not None:
                    tunnel.close()
                raise
            self._tunnel = tunnel
            self._image = image
            thread = threading.Thread(
                target=self._run, name="nvme-ft601", daemon=False)
            self._thread = thread
            try:
                _LIVE_SERVERS.add(self)
                thread.start()
            except BaseException:
                _LIVE_SERVERS.discard(self)
                self._thread = None
                self._release()
                raise
            ready = self._ready
        deadline = time.monotonic() + timeout
        while not ready.wait(0.05):
            if not thread.is_alive() or time.monotonic() >= deadline:
                self.stop()
                raise RuntimeError(
                    f"disk server did not accept HELLO: {self.error}")

    def stop(self, timeout=30):
        """Tell the server thread to leave, join it, and release the FT601.

        The thread finishes the USB call it is in, including a disk reply
        of up to about a megabyte, then aborts the IN session and closes
        the chip before this returns. Raises TimeoutError if that has not
        happened when `timeout` seconds have passed. The chip stays claimed
        in that case.

        If the server is not running, this returns without waiting. That
        covers a call before start() and a second call after a finished stop.
        """
        with self._lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                self._thread = None
                _LIVE_SERVERS.discard(self)
                self._release()
                return
            self._stop.set()
        if thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():
                raise TimeoutError("disk server did not stop")
        with self._lock:
            self._thread = None
            _LIVE_SERVERS.discard(self)
            self._release()

    def reload(self):
        """Ask the FPGA to IPROG-reload, then wait for it and keep serving.

        While running, this asks the serve loop to send the RELOAD frame
        (fire-and-forget; no reply is expected). The IPROG reset drops the
        FPGA off the USB bus; DiskServer then waits for re-enumeration
        (0403:601f) and resumes serving. The reconnect is reload-attributable
        only: any other device loss (cable pull) stops the server with
        `error` set, as before. While not running, the frame is sent inline
        (open -> send -> close on this thread); there is no serve loop to
        reconnect.
        """
        if self.running:
            self._reload_armed = True    # before the request, so the loss it
                                         # causes is never read as a plain one
            self._reload.set()          # serve loop owns the device; race-free
        else:
            send_reload(self._lib)      # inline open->send->close (user's pick)

    def probe(self, *, timeout=50):
        """Identify the gateware this server (or the chip) is serving.

        While running, answers from the version cached at startup without
        opening a second FT601. Otherwise opens, probes, and closes the chip.
        """
        return probe_gateware_info(self, timeout=timeout)

    def run_in_serve(self, fn, timeout=1.0):
        """Run ``fn(dev)`` on the serve thread, which owns the FT601 device.

        Lets a caller use the live device (e.g. to read the firmware debug
        registers) without opening a second libusb handle, which would fail
        with libusb_claim_interface -6 while this server holds interface 0.
        The serve loop services the call at a safe idle point, between disk
        bursts, so normal serving is not disturbed and reply words never mix
        into a pending burst.

        Returns ``fn``'s result. Raises TimeoutError if the serve loop does not
        service the call within ``timeout`` seconds (e.g. the server is
        stopping), and re-raises ``fn``'s own exceptions.
        """
        with self._serve_call_lock:
            if self._dev is None:
                raise RuntimeError("disk server is not running")
            call = _ServeCall(fn)
            self._serve_call = call
        if not call.done.wait(timeout):
            with self._serve_call_lock:
                if self._serve_call is call:
                    self._serve_call = None
            raise TimeoutError("serve-thread call was not serviced in time")
        if call.error is not None:
            raise call.error
        return call.result

    def _take_serve_call(self):
        """Pop the pending serve-thread call, or None (passed to serve())."""
        with self._serve_call_lock:
            call = self._serve_call
            self._serve_call = None
            return call

    def _close_dev(self, dev):
        """The cleanup _run() has always done for the device it owned."""
        if dev is None:
            return
        end = getattr(dev, "end_read", None)
        if end is not None:
            try:
                end()
            except Exception as exc:
                print(f"ft601 end on stop failed: {exc}", flush=True)
        dev.close()

    def _wait_for_device(self):
        """Poll for 0403:601f until it is back, or `_stop` is set.

        Returns the reopened device, or None if stopped while waiting.
        Never open_ft601(wait=True): that poll checks no stop flag and would
        wedge stop(). Absence raises SystemExit, a BaseException that
        `except Exception` does not catch.
        """
        while not self._stop.is_set():
            try:
                return open_ft601(self._lib, wait=False)
            except (SystemExit, OSError, Ft601Missing):
                self._stop.wait(0.5)
        return None

    def _run(self):
        try:
            self._dev = open_ft601(self._lib, wait=False)
            self._dev.stop_flag = self._stop
            # Cache the NVMe build version before serving so probe() can answer
            # while the serve loop owns the device. Opcode 11 works before HELLO
            # and old firmware just times it out, so a miss is not a fault.
            try:
                self._version = query_gateware_version(self._dev, timeout=0.1)
            except Exception:
                self._version = None
            while True:
                try:
                    serve(self._dev, self._image, self._tunnel, stop=self._stop,
                          ready=self._ready, reload=self._reload,
                          debug=self._take_serve_call)
                except Ft601Lost as exc:
                    if self._stop.is_set() or not self._reload_armed:
                        self.error = exc
                        break
                    # The reload dropped the FPGA off the bus: wait for it
                    # to re-enumerate and serve again, on this thread.
                    print(f"FT601 lost after reload (rc={exc}); waiting for "
                          f"0403:601f", flush=True)
                    dev, self._dev = self._dev, None
                    self._close_dev(dev)
                    dev = self._wait_for_device()
                    if dev is None:
                        break            # stopped while waiting: normal exit
                    self._dev = dev
                    dev.stop_flag = self._stop
                    # Keep armed if a reload is still pending (the serve loop
                    # has not serviced it yet), so the loss it causes
                    # reconnects too. Known, accepted race: a device loss
                    # landing between reload() and the serve loop's next poll
                    # (milliseconds) can be attributed to a non-reload loss if
                    # a prior reconnect already cleared the armed flag. The
                    # consequence is the stop-with-error behavior above, not
                    # a wedge.
                    if not self._reload.is_set():
                        self._reload_armed = False
                    continue
                except Exception as exc:
                    self.error = exc
                    traceback.print_exc()
                    break
                break
        except Exception as exc:
            self.error = exc
            traceback.print_exc()
        finally:
            dev, self._dev = self._dev, None
            self._close_dev(dev)

    def _release(self):
        tunnel, self._tunnel = self._tunnel, None
        image, self._image = self._image, None
        self._version = None
        if tunnel is not None:
            tunnel.close()
        _close_image(image)


def _size_arg(text):
    """argparse type for --size: parse_size, or an ArgumentTypeError."""
    try:
        return parse_size(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))


def _read_files_from(path):
    """Source paths from a UTF-8 list file: one per line, comments and blanks skipped."""
    paths = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            paths.append(line)
    return paths


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("image", nargs="?", help="Plain disk image file")
    parser.add_argument("--load", action="store_true",
                        help="Read the image into memory instead of mapping it")
    parser.add_argument("--files", nargs="+", metavar="PATH",
                        help="Serve a synthetic read-only ext4 volume built from these files")
    parser.add_argument("--files-from", metavar="LIST",
                        help="Read the file list (one path per line, # comments) from LIST")
    parser.add_argument("--size", type=_size_arg, metavar="BYTES",
                        help="Synthetic volume size, e.g. 8M (default: sized to fit the files)")
    parser.add_argument("--label", default=None,
                        help="Synthetic ext4 volume label (up to 16 bytes)")
    parser.add_argument("--lib", default="libftd3xx.so",
                        help="libftd3xx shared library (default: libftd3xx.so on the loader path)")
    parser.add_argument("--tunnel", metavar="ADDR:PORT",
                        help="TCP listener for opcode 6 and opcode 8, e.g. 127.0.0.1:7788")
    parser.add_argument("--udp6", metavar="PORT",
                        help="UDP port for opcode 6. Binds 0.0.0.0, or ADDR:PORT")
    parser.add_argument("--udp8", metavar="PORT",
                        help="UDP port for opcode 8. Binds 0.0.0.0, or ADDR:PORT")
    parser.add_argument("--udpraw", metavar="PORT",
                        help="UDP port for raw PCILeech register frames. Binds 0.0.0.0, or ADDR:PORT")
    parser.add_argument("--relay", metavar="PORT",
                        help="TCP port for raw FT601 relay, e.g. 28475. Binds 0.0.0.0, or ADDR:PORT")
    parser.add_argument("--probe", action="store_true",
                        help="Print pcileech or nvme for the loaded gateware, "
                             "plus the NVMe build version when the firmware "
                             "supports it, then exit")
    parser.add_argument("--reload", action="store_true",
                        help="send OP_RELOAD and exit")
    args = parser.parse_args()
    if args.probe:
        dev = open_ft601(args.lib, wait=False)
        try:
            kind = probe_gateware(dev)
            if kind == "nvme":
                version = query_gateware_version(dev)
                if version:
                    print(f"{kind} {version}", flush=True)
                    return
            print(kind, flush=True)
        finally:
            dev.close()
        return
    if args.reload:
        send_reload(args.lib)
        return

    if args.files or args.files_from:
        if args.image:
            parser.error("image and --files are mutually exclusive")
        if args.load:
            parser.error("--load cannot be used with --files")
        try:
            paths = list(args.files or [])
            if args.files_from:
                paths += _read_files_from(args.files_from)
            image = SyntheticExt4(paths, size=args.size, label=args.label or "")
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    else:
        if args.size is not None:
            parser.error("--size requires --files or --files-from")
        if args.label is not None:
            parser.error("--label requires --files or --files-from")
        if not args.image:
            parser.error("the following arguments are required: image")
        image = load_image(args.image) if args.load else open_image(args.image)
    tunnel = None
    if args.tunnel or args.udp6 or args.udp8 or args.udpraw or args.relay:
        tunnel = TunnelHub(args.tunnel, args.udp6, args.udp8, args.udpraw, args.relay)
    dev = None
    reconnect = False

    def _interrupt(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _interrupt)
    try:
        while True:
            try:
                dev = open_ft601(args.lib, wait=reconnect)
            except Ft601Lost as exc:
                print(f"FT601 disconnected (rc={exc}); waiting for 0403:601f",
                      flush=True)
                dev = None
                reconnect = True
                continue
            except KeyboardInterrupt:
                print("stopped", flush=True)
                break
            try:
                serve(dev, image, tunnel)
            except Ft601Lost as exc:
                print(f"FT601 disconnected (rc={exc}); waiting for 0403:601f",
                      flush=True)
                dev.close()
                dev = None
                reconnect = True
            except KeyboardInterrupt:
                print("stopped", flush=True)
                break
    finally:
        if dev is not None:
            dev.close()
        if tunnel is not None:
            tunnel.close()
        close = getattr(image, "close", None)
        if close is not None:
            close()


if __name__ == "__main__":
    main()
