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

One NVMe command is a burst of READ headers followed by END. The server
reads that whole burst, then writes every DATA reply in one transfer so
the payload pipe does not turn around between chunks. If a second burst
has already arrived, its replies go out in the same transfer. HELLO is
sent at start and again after 20 s of silence, so a reboot of the
bitstream is picked up without restarting this process. It is not resent
on every idle poll: the FPGA only drains the OUT fifo from its main loop,
and the firmware prints a line on the UART for every HELLO it sees.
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
"""

import argparse
import array
import collections
import ctypes
import mmap
import signal
import struct
import sys
import time

MAGIC = 0x314D564E
OP_HELLO = 1
OP_READ = 2
OP_DATA = 3
OP_ERROR = 4
OP_END = 5
BLOCK = 512
MAX_BLOCKS = 8
HEADER = struct.Struct("<IIII")
# The same four words in the byte order the FT601 OUT pipe wants.
WIRE_HEADER = struct.Struct(">IIII")
# The gateware pads an idle IN stream with this word. It is inserted on the
# pins, after the CPU-link byte swap, so either order can show up.
_PAD_A = 0x66665555
_PAD_B = 0x55556666
# One burst is at most 32 READs of 8 blocks. The reply buffer holds eight,
# which is how many commands the firmware stages in one round.
BURST_BYTES = 32 * (HEADER.size + MAX_BLOCKS * BLOCK)
OUT_BYTES = 8 * BURST_BYTES
HELLO_PERIOD = 20.0      # seconds of silence before HELLO is repeated
STALE_BURST = 1.0        # seconds before a burst with no END is given up
STATS_IDLE = 0.5         # seconds of silence that end a run of writes
STATS_MIN_WRITES = 16    # shorter runs are not worth a log line
RECENT_WRITES = 8192     # reply transfers remembered for SIGUSR1, a few seconds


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

    The FPGA byte-swaps these words. A short tail is zero-padded; the file
    is not modified.
    """
    if isinstance(image, DiskImage):
        src, limit = image.view, image.file_size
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


def wire_to_words(raw):
    """Logical words of an IN transfer, with the idle filler removed."""
    words = array.array("I")
    words.frombytes(raw)
    words.byteswap()
    return [w for w in words if w != _PAD_A and w != _PAD_B]


def take_burst(words, odd=None):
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
    size = len(image)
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
        if n is None:
            n = len(data)
        buf = ctypes.create_string_buffer(bytes(data[:n]), n)
        sent = self._xfer("FT_WritePipe", PIPE_OUT, buf)
        if sent != n:
            print(f"FT_WritePipe wrote {sent} of {n}", flush=True)
            return False
        return True

    def read_words(self, timeout):
        """One IN transfer as logical words. Empty if the pipe is quiet."""
        buf = ctypes.create_string_buffer(16384)
        got = self._xfer("FT_ReadPipe", PIPE_IN, buf)
        return wire_to_words(got[:len(got) - (len(got) % 4)])

    def close(self):
        self.lib.FT_Close.argtypes = [ctypes.c_void_p]
        self.lib.FT_Close.restype = ctypes.c_ulong
        self.lib.FT_Close(self.handle)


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
        lib.libusb_bulk_transfer.argtypes = [
            ctypes.c_void_p, ctypes.c_uint8, ctypes.c_void_p,
            ctypes.c_int, ctypes.POINTER(ctypes.c_int), ctypes.c_uint,
        ]
        lib.libusb_bulk_transfer.restype = ctypes.c_int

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

    def read_words(self, timeout):
        """One IN transfer as logical words. Empty on timeout or filler only.

        The session has to be armed again for every transfer: the chip ends
        it on the first short packet.
        """
        if not self._arm_in():
            return []
        rc, got = self._bulk(self.EP_IN, self._in, len(self._in), timeout)
        if rc == self.ERROR_TIMEOUT or got < 4:
            return []
        return wire_to_words(ctypes.string_at(self._in, got - (got % 4)))

    def _discard_stale(self):
        """Drop READ requests left in the chip from a previous server."""
        while self.read_words(50):
            pass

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


def serve(dev, image):
    nblocks = len(image) // BLOCK
    hello = swap_words(pack_hello(nblocks))
    while not dev.write(hello):
        time.sleep(0.2)
    where = "mapped" if isinstance(image, DiskImage) else "resident"
    note = ""
    if isinstance(image, DiskImage) and image.file_size != len(image):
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
    if hasattr(signal, "SIGUSR1"):
        signal.signal(signal.SIGUSR1, lambda signum, frame: asked.__setitem__(0, True))
    while True:
        # Every burst that has fully arrived is answered in one transfer.
        n = 0
        answered = []
        while n + BURST_BYTES <= len(out):
            reads = take_burst(words, odd)
            if reads is None:
                break
            n = pack_replies(out, n, image, reads)
            answered.append(reads)
        k = len(answered)
        if odd:
            # A header word went missing or came twice on the way here.
            for kind, raw in odd:
                print(f"odd {kind}, {len(raw)} words: "
                      + " ".join(f"{w:x}" for w in raw[:96]), flush=True)
            del odd[:]
        if n == 0:
            new = dev.read_words(dev.TIMEOUT_MS)
            now = time.monotonic()
            if asked[0]:
                asked[0] = False
                dump_recent(recent, words, time.perf_counter())
            if new:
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
            print(f"data write failed, {k} bursts", flush=True)
            last_write = None
            continue
        t1 = time.perf_counter()
        recent.append((t0, t1 - t0, n, answered))
        if last_write is not None:
            gap_s += t0 - last_write
        last_write = t1
        write_s += t1 - t0
        writes += 1
        bursts += k
        sent += n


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


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("image", help="Plain disk image file")
    parser.add_argument("--load", action="store_true",
                        help="Read the image into memory instead of mapping it")
    parser.add_argument("--lib", default="libftd3xx.so",
                        help="libftd3xx shared library (default: libftd3xx.so on the loader path)")
    args = parser.parse_args()
    image = load_image(args.image) if args.load else open_image(args.image)
    dev = None
    reconnect = False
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
                serve(dev, image)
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
        if isinstance(image, DiskImage):
            image.close()


if __name__ == "__main__":
    main()
