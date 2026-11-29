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

One READ is outstanding at a time. HELLO is sent at start and again after a
long quiet stretch, so a reboot of the bitstream is picked up without
restarting this process. It is not resent on every idle poll: the FPGA only
drains the OUT fifo from its main loop, and a HELLO per second fills that
fifo while an admin command is in progress. A failed USB write is retried;
it does not kill the process, or the probe sits out the admin timeout.

libftd3xx is used when it loads. Otherwise the server talks to the FT601
directly with libusb: interface 1, bulk OUT 0x02 and bulk IN 0x82.

Usage:
    software/nvme_ft601_server.py disk.img
"""

import argparse
import ctypes
import struct
import sys
import time

MAGIC = 0x314D564E
OP_HELLO = 1
OP_READ = 2
OP_DATA = 3
OP_ERROR = 4
BLOCK = 512
MAX_BLOCKS = 8
HEADER = struct.Struct("<IIII")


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


def load_image(path):
    """Read a disk image and pad it up to a whole number of 512-byte blocks."""
    with open(path, "rb") as f:
        data = f.read()
    if len(data) % BLOCK:
        data += bytes(BLOCK - (len(data) % BLOCK))
    if not data:
        raise SystemExit(f"{path} is empty")
    return data


def pack_hello(nblocks):
    return HEADER.pack(MAGIC, OP_HELLO, nblocks, BLOCK)


def pack_error(lba, code):
    return HEADER.pack(MAGIC, OP_ERROR, lba, code)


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

    def write(self, data):
        data = _on_wire(data)
        buf = ctypes.create_string_buffer(len(data))
        ctypes.memmove(buf, data, len(data))
        n = self._xfer("FT_WritePipe", PIPE_OUT, buf)
        if n != len(data):
            print(f"FT_WritePipe wrote {n} of {len(data)}", flush=True)
            return False
        return True

    def read(self, n):
        buf = ctypes.create_string_buffer(n)
        got = self._xfer("FT_ReadPipe", PIPE_IN, buf)
        if len(got) % 4:
            return b""
        return _on_wire(got)

    def close(self):
        self.lib.FT_Close.argtypes = [ctypes.c_void_p]
        self.lib.FT_Close.restype = ctypes.c_ulong
        self.lib.FT_Close(self.handle)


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
    SESSION_LEN = 1024 * 128
    # The FT601 gateware pads an idle IN stream with this word. It is inserted
    # on the pins, after the CPU-link byte swap, so it shows up as 0x55556666
    # once the data pipe has been swapped back to logical order.
    _PAD = {0x66665555, 0x55556666}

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
            raise SystemExit("FT601 (0403:601f) not found")
        self._idx = 0
        self._pending = b""
        for iface in (self.IFACE_CMD, self.IFACE_DATA):
            if self.lib.libusb_kernel_driver_active(self.handle, iface) == 1:
                self.lib.libusb_detach_kernel_driver(self.handle, iface)
            rc = self.lib.libusb_claim_interface(self.handle, iface)
            if rc:
                self.lib.libusb_close(self.handle)
                self.lib.libusb_exit(self.ctx)
                raise SystemExit(f"libusb_claim_interface({iface}) failed: {rc}")
        self._discard_stale()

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
        return rc, got.value

    def _session(self, cmd, length):
        """Session command on endpoint 0x01. cmd 1 arms IN, cmd 0 aborts it."""
        self._idx = (self._idx + 1) & 0xFFFFFFFF
        blob = struct.pack("<IBBBBIII", self._idx, self.EP_IN, cmd, 0, 0,
                           length, 0, 0)
        buf = ctypes.create_string_buffer(len(blob))
        ctypes.memmove(buf, blob, len(blob))
        rc, n = self._bulk(self.EP_CMD, buf, len(blob))
        if rc or n != len(blob):
            print(f"ft601 session cmd={cmd} failed rc={rc} n={n}", flush=True)
            return False
        return True

    def _arm_in(self):
        """Tell the FT601 a read is coming, or it never presents FIFO data."""
        return self._session(1, self.SESSION_LEN)

    def _abort_in(self):
        """Drop an IN session so a following OUT is not stuck behind it."""
        self._session(0, 0)

    def _fill(self, timeout):
        if not self._arm_in():
            return False
        buf = ctypes.create_string_buffer(16384)
        rc, got = self._bulk(self.EP_IN, buf, len(buf), timeout)
        if rc == self.ERROR_TIMEOUT or got < 4:
            return False
        data = _on_wire(buf.raw[:got - (got % 4)])
        kept = bytearray()
        for i in range(0, len(data), 4):
            word = int.from_bytes(data[i:i + 4], "little")
            if word not in self._PAD:
                kept += data[i:i + 4]
        self._pending += bytes(kept)
        return bool(kept)

    def _discard_stale(self):
        """Drop READ requests left in the chip from a previous server."""
        self._pending = b""
        while self._fill(50):
            self._pending = b""

    def write(self, data):
        """Write the whole buffer. Retry a timeout; do not exit the process.

        The FPGA drains OUT only between commands. A single timed-out write
        used to kill the server and leave that command waiting out the
        kernel's admin timeout.
        """
        data = _on_wire(data)
        buf = ctypes.create_string_buffer(len(data))
        ctypes.memmove(buf, data, len(data))
        for attempt in range(4):
            rc, n = self._bulk(self.EP_OUT, buf, len(data), 5000)
            if not rc and n == len(data):
                return True
            print(f"usb write rc={rc} n={n}/{len(data)} attempt={attempt}",
                  flush=True)
            self._abort_in()
        return False

    def read(self, n):
        while len(self._pending) < n:
            if not self._fill(self.TIMEOUT_MS):
                return b""
        out = self._pending[:n]
        self._pending = self._pending[n:]
        return out

    def close(self):
        for iface in (self.IFACE_DATA, self.IFACE_CMD):
            self.lib.libusb_release_interface(self.handle, iface)
        self.lib.libusb_close(self.handle)
        self.lib.libusb_exit(self.ctx)


def _read_exact(dev, n):
    blob = b""
    while len(blob) < n:
        chunk = dev.read(n - len(blob))
        if not chunk:
            return None
        blob += chunk
    return blob


def _word(dev):
    blob = _read_exact(dev, 4)
    if blob is None:
        return None
    return int.from_bytes(blob, "little")


def serve(dev, image):
    nblocks = len(image) // BLOCK
    while not dev.write(pack_hello(nblocks)):
        time.sleep(0.2)
    print(f"serving {nblocks} blocks ({len(image)} bytes)", flush=True)
    # The FPGA may send up to four READ headers before any reply. Answer
    # them in the order they arrive; the engine matches DATA to that order.
    # A dropped word used to shift every later header (the opcode showed up
    # where the magic should be) and the rest of the read failed. Scan for
    # the magic instead of assuming each 16-byte chunk is aligned.
    # _word waits TIMEOUT_MS, so `idle` reaches 20 after about 20 s of silence.
    idle = 0
    skipped = 0
    while True:
        word = _word(dev)
        if word is None:
            idle += 1
            if idle >= 20:
                dev.write(pack_hello(nblocks))
                idle = 0
            continue
        idle = 0
        if word != MAGIC:
            skipped += 1
            continue
        op = _word(dev)
        lba = _word(dev)
        count = _word(dev)
        if None in (op, lba, count):
            continue
        if skipped:
            print(f"resynced after {skipped} non-magic words", flush=True)
            skipped = 0
        if op != OP_READ:
            print(f"ignoring opcode {op}", flush=True)
            continue
        payload = pack_data(image, lba, count)
        if payload is None:
            if not dev.write(pack_error(lba, 1)):
                print(f"error reply failed lba={lba} n={count}", flush=True)
            else:
                print(f"read rejected lba={lba} n={count}", flush=True)
            continue
        if not dev.write(payload):
            print(f"data write failed lba={lba} n={count}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("image", help="Disk image file (padded up to 512-byte blocks)")
    parser.add_argument("--lib", default="libftd3xx.so",
                        help="libftd3xx shared library (default: libftd3xx.so on the loader path)")
    args = parser.parse_args()
    image = load_image(args.image)
    try:
        dev = _Ft601(args.lib)
        print(f"opened FT601 via {args.lib}", flush=True)
    except OSError as exc:
        print(f"{args.lib} unavailable ({exc}); using libusb", flush=True)
        dev = _LibusbFt601()
    try:
        serve(dev, image)
    except KeyboardInterrupt:
        print("stopped", flush=True)
    finally:
        dev.close()


if __name__ == "__main__":
    main()
