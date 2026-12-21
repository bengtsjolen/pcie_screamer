"""Framing for the FT601 disk server, without the USB device."""

import contextlib
import io
import os
import signal
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "software"))

from array import array

from nvme_ft601_server import (BLOCK, HEADER, MAGIC, OP_DATA, OP_END, OP_ERROR,
                               only_filler,
                               OP_HELLO, OP_READ, OP_REG, OP_REPLY, OP_VERSION,
                               ST_OK, _on_wire,
                               ft601_config_reply, ft601_memory_reply, load_image,
                               logical_to_wire, memory_request, _bswap32,
                               _is_inactivity_arm,
                               open_image, pack_data, _put_payload,
                               relay_memory_ops, relay_payload, relay_trace_lines,
                               pack_hello, pack_reg, pack_replies, pack_tunnel,
                               pack_version, parse_header, pcileech_beats, pop_reply,
                               query_gateware_version, register_frames, serve,
                               swap_words, take_burst,
                               tlp_mrd, tlp_mwr, tunnel_read_dwords, _tlp_fields,
                               wire_to_words, DiskServer, RelayCollision, TunnelHub,
                               _offer_hello,
                               RELAY_IDLE, probe_gateware, probe_gateware_info,
                               GatewareInfo, relay_end, main,
                               Ft601Lost, Ft601Missing, OP_RELOAD, pack_reload,
                               send_reload)

from synthetic_ext4 import SyntheticExt4


def _leechcore_mrd(addr, nwords, tag):
    """Wire bytes of one LeechCore memory read, headers endian-swapped."""
    if addr >= 1 << 32:
        native = [(0x20 << 24) | (nwords & 0x3FF),
                  (0x1600 << 16) | ((tag & 0xFF) << 8) | 0xFF,
                  (addr >> 32) & 0xFFFFFFFF, addr & 0xFFFFFFFF]
    else:
        native = [(0x00 << 24) | (nwords & 0x3FF),
                  (0x1600 << 16) | ((tag & 0xFF) << 8) | 0xFF,
                  addr & 0xFFFFFFFF]
    raw = b""
    last = len(native) - 1
    for i, word in enumerate(native):
        flags = 0x77040000 if i == last else 0x77000000
        raw += struct.pack("<II", _bswap32(word), flags)
    return raw


def _swapped_header(tlp):
    """Type, length, tag, lower address and byte count after LeechCore's swap."""
    dwords = [struct.unpack(">I", tlp[i:i + 4])[0] for i in range(0, 12, 4)]
    return {
        "type": (dwords[0] >> 24) & 0xFF,
        "length": dwords[0] & 0x3FF,
        "status": (dwords[1] >> 13) & 7,
        "bytecount": dwords[1] & 0xFFF,
        "tag": (dwords[2] >> 8) & 0xFF,
        "lower": dwords[2] & 0x7F,
    }


def _leechcore_tlps(blob):
    """TLPs a version-4.13 reader would take out of an FT_ReadPipe buffer."""
    tlps = []
    current = bytearray()
    started = False
    i = 0
    while i + 32 <= len(blob):
        if struct.unpack_from("<I", blob, i)[0] == 0x55556666:
            i += 4
            continue
        status = struct.unpack_from("<I", blob, i)[0]
        if (status & 0xF0000000) != 0xE0000000:
            i += 4
            continue
        for j in range(7):
            nibble = status & 0x0F
            word = blob[i + 4 + j * 4:i + 8 + j * 4]
            status >>= 4
            if nibble & 0x03:
                continue
            if nibble & 0x08:
                current = bytearray()
                started = True
            elif not started:
                continue
            current += word
            if nibble & 0x04:
                tlps.append(bytes(current))
                current = bytearray()
                started = False
        i += 32
    return tlps


def _page_accepts(tlps, tag, addr, size=0x1000):
    """True when these completions fill one page the way the scatter callback does."""
    received = 0
    for tlp in tlps:
        if len(tlp) < 12:
            return False
        header = _swapped_header(tlp)
        if header["type"] != 0x4A or header["status"] != 0:
            return False
        if (header["tag"] >> 7) != (tag >> 7) or (header["tag"] & 0x7F) != (tag & 0x7F):
            return False
        if len(tlp) != (header["length"] << 2) + 12:
            return False
        bytecount = header["bytecount"] or 0x1000
        if bytecount > size:
            return False
        offset = size - bytecount
        count = header["length"] << 2
        if offset != received or not count or count > bytecount:
            return False
        if header["lower"] != ((addr + offset) & 0x7F):
            return False
        received += count
    return received == size


def _leechcore_config_bytes(blob, base, count, flags):
    """The bytes DeviceFPGA_Session_ParseConfigReply would keep."""
    staged = [None] * count
    i = 0
    while i + 32 <= len(blob):
        while i + 4 <= len(blob) and struct.unpack_from("<I", blob, i)[0] == 0x55556666:
            i += 4
        if i + 32 > len(blob):
            break
        status = struct.unpack_from("<I", blob, i)[0]
        if (status & 0xF0000000) == 0xE0000000:
            for j in range(7):
                match = (status & 0x0F) == (flags & 0x03)
                data = struct.unpack_from("<I", blob, i + 4 + j * 4)[0]
                status >>= 4
                if not match:
                    continue
                addr = struct.unpack("<H", struct.pack(">H", data & 0xFFFF))[0]
                addr = (addr - ((flags & 0xC000) + base)) & 0xFFFF
                if addr == 0xFFFF:
                    staged[0] = (data >> 24) & 0xFF
                    continue
                if addr >= count:
                    continue
                staged[addr] = (data >> 16) & 0xFF
                if addr < count - 1:
                    staged[addr + 1] = (data >> 24) & 0xFF
        i += 32
    if any(b is None for b in staged):
        raise AssertionError(staged)
    return bytes(staged)


class TestFt601Protocol(unittest.TestCase):
    def test_hello_roundtrip(self):
        blob = pack_hello(128)
        op, blocks, bsize = parse_header(blob)
        self.assertEqual(op, OP_HELLO)
        self.assertEqual(blocks, 128)
        self.assertEqual(bsize, BLOCK)
        self.assertEqual(blob[:4], MAGIC.to_bytes(4, "little"))

    def test_read_reply_is_the_requested_slice(self):
        image = bytes([i & 0xff for i in range(BLOCK * 4)])
        blob = pack_data(image, 1, 2)
        op, lba, n = parse_header(blob)
        self.assertEqual((op, lba, n), (OP_DATA, 1, 2))
        self.assertEqual(blob[16:], image[BLOCK:3 * BLOCK])

    def test_reply_header_is_swapped_and_the_payload_is_the_file(self):
        raw = bytes([i & 0xff for i in range(BLOCK * 4)])
        out = bytearray(BLOCK * 4)
        n = pack_replies(out, 0, raw, [(1, 2)])
        logical = pack_data(raw, 1, 2)
        self.assertEqual(bytes(out[:n]), _on_wire(logical[:16]) + logical[16:])

    def test_read_past_the_end_is_rejected(self):
        image = bytes(BLOCK * 2)
        self.assertIsNone(pack_data(image, 1, 2))
        self.assertIsNone(pack_data(image, 0, 0))
        self.assertIsNone(pack_data(image, 0, 9))

    def test_request_header_parses(self):
        import struct
        blob = struct.pack("<IIII", MAGIC, OP_READ, 3, 1)
        self.assertEqual(parse_header(blob), (OP_READ, 3, 1))

    def test_in_transfer_becomes_words_without_filler(self):
        logical = HEADER.pack(MAGIC, OP_READ, 7, 4)
        filler = bytes.fromhex("55556666")
        raw = filler + _on_wire(logical) + filler * 3
        self.assertEqual(wire_to_words(raw), [MAGIC, OP_READ, 7, 4])
        self.assertEqual(wire_to_words(filler * 5), [])
        # Tunnel replies are already the dword: the FPGA swap and the link
        # swap cancel. Filler is still dropped.
        copied = struct.pack("<I", 0x0032A067)
        self.assertEqual(list(wire_to_words(copied, link_swapped=False)),
                         [0x0032A067])
        self.assertEqual(wire_to_words(filler + copied, link_swapped=False),
                         [0x0032A067])

    def test_bytes_after_a_tunnel_reply_are_put_back_in_link_order(self):
        hub = TunnelHub()
        hub.reply_to = ("tcp", None)
        hub.stream = {"cookie": 7, "count": 1, "got": 0, "first": 0,
                      "keep": array("I"), "t0": time.perf_counter(),
                      "reply_to": ("tcp", None)}
        # One copied completion dword, the trailer, then a disk word as the
        # link left it. The disk word has to come out logical.
        disk = 0x11111111
        words = [0x0032A067, MAGIC, OP_REPLY, 7, 0, _bswap32(disk)]
        hub.absorb(words)
        self.assertIsNone(hub.stream)
        self.assertEqual(list(words), [disk])

        hub.stream = {"cookie": 7, "count": 1, "got": 0, "first": 0,
                      "keep": None, "t0": 0, "reply_to": ("tcp", None)}
        partial = [0x0032A067, MAGIC, OP_REPLY]
        hub.absorb(partial)
        self.assertEqual(partial, [MAGIC, OP_REPLY])

    def test_burst_is_taken_only_once_end_has_arrived(self):
        words = [MAGIC, OP_READ, 8, 4, MAGIC, OP_READ, 12, 4]
        self.assertIsNone(take_burst(words))
        self.assertEqual(len(words), 8)
        words += [MAGIC, OP_END, 2, 0, MAGIC, OP_READ, 16, 4]
        self.assertEqual(take_burst(words), [(8, 4), (12, 4)])
        # The start of the next burst stays queued.
        self.assertEqual(words, [MAGIC, OP_READ, 16, 4])
        self.assertIsNone(take_burst(words))

    def test_words_outside_a_header_are_skipped(self):
        words = [0x1234, 0x5678, MAGIC, OP_READ, 3, 1, MAGIC, OP_END, 1, 0]
        self.assertEqual(take_burst(words), [(3, 1)])
        self.assertEqual(words, [])
        junk = [1, 2, 3, 4, 5, 6, 7]
        self.assertIsNone(take_burst(junk))
        self.assertLess(len(junk), 4)

    def test_a_burst_that_does_not_add_up_is_reported(self):
        good = [MAGIC, OP_READ, 3, 1, MAGIC, OP_END, 1, 0]
        odd = []
        self.assertEqual(take_burst(list(good), odd), [(3, 1)])
        self.assertEqual(odd, [])

        # END without its last word swallows the next header's magic. That
        # read is never answered, and the count in its END shows it.
        words = [MAGIC, OP_READ, 3, 1, MAGIC, OP_END, 1,
                 MAGIC, OP_READ, 30, 1, MAGIC, OP_READ, 31, 2, MAGIC, OP_END, 2, 0]
        self.assertEqual(take_burst(words, odd), [(3, 1)])
        self.assertEqual(odd, [("burst", [MAGIC, OP_READ, 3, 1, MAGIC, OP_END, 1, MAGIC])])
        del odd[:]
        self.assertEqual(take_burst(words, odd), [(31, 2)])
        self.assertEqual(odd, [("burst", [OP_READ, 30, 1, MAGIC, OP_READ, 31, 2,
                                          MAGIC, OP_END, 2, 0])])

        # A magic that arrives twice hides its read the same way.
        del odd[:]
        words = [MAGIC, MAGIC, OP_READ, 50, 1, MAGIC, OP_READ, 51, 1, MAGIC, OP_END, 2, 0]
        self.assertEqual(take_burst(words, odd), [(51, 1)])
        self.assertEqual(len(odd), 1)

        # Words that belong to no header are reported when they are dropped.
        del odd[:]
        junk = [1, 2, 3, 4, 5, 6, 7]
        self.assertIsNone(take_burst(junk, odd))
        self.assertEqual(odd, [("stray", [1, 2, 3, 4])])

    def test_packed_replies_match_the_per_read_swap(self):
        raw = bytes([(i * 7) & 0xff for i in range(BLOCK * 16)])
        reads = [(0, 4), (4, 4), (9, 1)]
        out = bytearray(BLOCK * 32)
        n = pack_replies(out, 0, raw, reads)
        want = b"".join(_on_wire(pack_data(raw, lba, count)[:16]) + pack_data(raw, lba, count)[16:]
                        for lba, count in reads)
        self.assertEqual(bytes(out[:n]), want)

    def test_back_to_back_replies_do_not_keep_the_previous_sector(self):
        first = bytes([0x01, 0x02, 0x03, 0x04]) * (BLOCK // 4)
        second = bytes([0xAA, 0xBB, 0xCC, 0xDD]) * (BLOCK // 4)
        out = bytearray(BLOCK * 4)
        pack_replies(out, 0, first, [(0, 1)])
        n = pack_replies(out, 0, second, [(0, 1)])
        logical = pack_data(second, 0, 1)
        self.assertEqual(bytes(out[:n]), _on_wire(logical[:16]) + logical[16:])

    def test_mapped_image_matches_bytes_and_pads_a_short_tail(self):
        import tempfile
        raw = bytes(range(256)) * 2 + bytes([0x11, 0x22, 0x33, 0x44, 0x55])
        padded = raw + bytes(BLOCK * 2 - len(raw))
        fd, path = tempfile.mkstemp()
        try:
            os.write(fd, raw)
            os.close(fd)
            image = open_image(path)
            try:
                self.assertEqual(image.file_size, len(raw))
                self.assertEqual(len(image), BLOCK * 2)
                out_m = bytearray(BLOCK * 8)
                out_b = bytearray(BLOCK * 8)
                reads = [(0, 1), (1, 1)]
                n1 = pack_replies(out_m, 0, image, reads)
                n2 = pack_replies(out_b, 0, padded, reads)
                self.assertEqual(n1, n2)
                self.assertEqual(bytes(out_m[:n1]), bytes(out_b[:n2]))
                # Second block on disk is 11 22 33 44 55 then zeros, and that
                # is what goes on the wire. The FPGA swaps the words.
                payload = bytes(out_m[HEADER.size + BLOCK + HEADER.size:
                                       HEADER.size + BLOCK + HEADER.size + 8])
                self.assertEqual(payload, bytes([0x11, 0x22, 0x33, 0x44,
                                                  0x55, 0x00, 0x00, 0x00]))
            finally:
                image.close()
        finally:
            os.unlink(path)

    def test_an_empty_image_is_refused(self):
        import tempfile
        fd, path = tempfile.mkstemp()
        os.close(fd)
        try:
            with self.assertRaises(SystemExit):
                open_image(path)
            with self.assertRaises(SystemExit):
                load_image(path)
        finally:
            os.unlink(path)

    def test_a_loaded_image_matches_the_mapped_one(self):
        import tempfile
        raw = bytes(range(256)) * 2 + bytes([0x11, 0x22, 0x33, 0x44, 0x55])
        fd, path = tempfile.mkstemp()
        try:
            os.write(fd, raw)
            os.close(fd)
            loaded = load_image(path)
            mapped = open_image(path)
            try:
                self.assertEqual(len(loaded), len(mapped))
                self.assertTrue(loaded.endswith(bytes(BLOCK - 5)))
                out_l = bytearray(BLOCK * 8)
                out_m = bytearray(BLOCK * 8)
                reads = [(0, 1), (1, 1)]
                n1 = pack_replies(out_l, 0, loaded, reads)
                n2 = pack_replies(out_m, 0, mapped, reads)
                self.assertEqual(bytes(out_l[:n1]), bytes(out_m[:n2]))
            finally:
                mapped.close()
        finally:
            os.unlink(path)

    def test_rejected_read_gets_an_error_header(self):
        image = bytes(BLOCK * 2)
        out = bytearray(BLOCK * 4)
        n = pack_replies(out, 0, memoryview(image), [(1, 2)])
        self.assertEqual(n, HEADER.size)
        self.assertEqual(parse_header(swap_words(bytes(out[:n]))), (OP_ERROR, 1, 1))

    def test_tunnel_message_and_reply_roundtrip(self):
        beats = pcileech_beats(tlp_mrd(0x1000, 1))
        blob = pack_tunnel(0x11, beats)
        op, cookie, nwords = parse_header(blob)
        self.assertEqual((op, cookie, nwords), (6, 0x11, len(beats)))
        # Last beat carries the last flag. Earlier beats do not.
        self.assertEqual(beats[1], 0x77000000)
        self.assertEqual(beats[-1], 0x77040000)
        reply = [MAGIC, OP_REPLY, 0x11, (ST_OK << 24) | 1, 0xA1B2C3D4]
        words = [0x1111] + reply + [MAGIC, OP_READ, 4, 1]
        self.assertEqual(pop_reply(words), (0x11, ST_OK, [0xA1B2C3D4]))
        self.assertEqual(words, [MAGIC, OP_READ, 4, 1])

    def test_burst_parser_steps_over_a_reply(self):
        reply = [MAGIC, OP_REPLY, 7, 2, 0x10, 0x20]
        words = [MAGIC, OP_READ, 3, 1] + reply + [MAGIC, OP_END, 1, 0]
        found = []
        self.assertEqual(take_burst(words, replies=found), [(3, 1)])
        self.assertEqual(found, [(7, 0, [0x10, 0x20])])
        self.assertEqual(words, [])

    def test_raw_register_datagram_becomes_opcode_9(self):
        # Pads, then a core read of address 0. Wire bytes, FT601 order.
        raw = bytes([0x66, 0x66, 0x55, 0x55,
                     0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x13, 0x77])
        frames = register_frames(raw)
        self.assertEqual(frames, [(0x00000000, 0x00001377)])
        blob = pack_reg(0x42, frames)
        op, cookie, nwords = parse_header(blob)
        self.assertEqual((op, cookie, nwords), (OP_REG, 0x42, 2))
        # The reply word firmware sends for that read, back on the raw pipe.
        self.assertEqual(logical_to_wire([0x0000AB89]), bytes([0x00, 0x00, 0xAB, 0x89]))
        self.assertIsNone(register_frames(bytes(8)))

    def test_register_reply_is_the_record_leechcore_parses(self):
        # Identity read: version at byte 0x08 and device id at byte 0x0A.
        blob = ft601_config_reply([0x0008040E, 0x000A0500], [3, 3])
        self.assertEqual(struct.unpack_from("<I", blob)[0], 0xE0000033)
        self.assertEqual(struct.unpack_from("<II", blob, 32), (0xEFFFFFF3, 0xDECEFFFF))
        got = _leechcore_config_bytes(blob, 0x0008, 3, 0x0003)
        self.assertEqual(list(got), [0x04, 0x0E, 0x05])
        # PCIe requester id at byte 0x08. Type nibble 1, value bytes swapped.
        bdf = ft601_config_reply([0x00081600], [1])
        self.assertEqual(struct.unpack_from("<I", bdf)[0], 0xE0000001)
        self.assertEqual(list(_leechcore_config_bytes(bdf, 0x0008, 2, 0x0001)), [0x16, 0x00])
        # A write still produces a datagram. An empty one aborts FT_ReadPipe.
        self.assertEqual(len(ft601_config_reply([], [])), 32)

    def test_memory_read_comes_back_as_a_completion_tlp(self):
        # LeechCore's own bytes for one dword at 0x1000, tag 0x11.
        raw = _leechcore_mrd(0x1000, 1, tag=0x11)
        beats, reads = memory_request(raw)
        self.assertEqual(reads, [(0x11, 0x00, 1, 4)])
        self.assertGreaterEqual(len(beats), 6)
        # One TLP of 40 dwords. The FPGA splits it; the reply is still two
        # completions, so the byte count steps down.
        wide = _leechcore_mrd(0x2000, 40, tag=0x02)
        wide_beats, pieces = memory_request(wide)
        self.assertEqual(pieces, [(0x02, 0x00, 32, 160), (0x02, 0x00, 8, 32)])
        self.assertEqual(_tlp_fields(wide_beats[0]), (0x00, 40))
        self.assertEqual(tunnel_read_dwords(wide_beats), 40)
        one = array("I", pcileech_beats(tlp_mrd(0x2000, 32)))
        self.assertEqual(tunnel_read_dwords(one), 40)
        blob = ft601_memory_reply(reads, [0x0032A067])
        tlps = _leechcore_tlps(blob)
        self.assertEqual(len(tlps), 1)
        header = _swapped_header(tlps[0])
        self.assertEqual(header["type"], 0x4A)
        self.assertEqual(header["length"], 1)
        self.assertEqual(header["tag"], 0x11)
        self.assertEqual(header["lower"], 0x00)
        self.assertEqual(header["bytecount"], 4)
        self.assertEqual(tlps[0][12:16], struct.pack("<I", 0x0032A067))
        # Register frames are not memory TLPs, and a bare dword is neither.
        self.assertIsNone(memory_request(bytes.fromhex("0000000000001377")))
        self.assertEqual(memory_request(struct.pack("<II", 0xFFEEDDCC, 0x77020000)), ([], []))

    def test_a_page_of_completions_satisfies_the_scatter_callback(self):
        # Length 0 is how LeechCore encodes a 4 KiB read. The first
        # completion's byte count is 4096, which the 12-bit field stores
        # as 0. Tag 0x80 is the first batch's ECC bit.
        raw = _leechcore_mrd(0x100000000, 1024, tag=0x80)
        raw += struct.pack("<II", 0xFFEEDDCC, 0x77020000)
        beats, reads = memory_request(raw)
        # The page TLP is forwarded with length 0. The tunnel reads that as
        # 1024 dwords. The reply is still 32 completions.
        self.assertEqual(_tlp_fields(beats[0]), (0x20, 0))
        self.assertEqual(len(beats), 8)
        self.assertEqual(tunnel_read_dwords(beats), 1280)
        self.assertEqual(len(reads), 32)
        self.assertEqual(reads[0], (0x80, 0x00, 32, 4096))
        self.assertEqual(reads[1][3], 3968)
        blob = ft601_memory_reply(reads, [0x0032A067] + [0] * 1023)
        groups = {}
        for tlp in _leechcore_tlps(blob):
            groups.setdefault(_swapped_header(tlp)["tag"], []).append(tlp)
        self.assertTrue(_page_accepts(groups[0x80], 0x80, 0x100000000))
        # A second page in the same datagram keeps its own tag.
        two = b"".join(_leechcore_mrd(0x2000 + i * 0x1000, 1024, tag=0x80 + i)
                       for i in range(2))
        _beats, reads = memory_request(two)
        blob = ft601_memory_reply(reads, [0] * 2048)
        groups = {}
        for tlp in _leechcore_tlps(blob):
            groups.setdefault(_swapped_header(tlp)["tag"], []).append(tlp)
        self.assertTrue(_page_accepts(groups[0x80], 0x80, 0x2000))
        self.assertTrue(_page_accepts(groups[0x81], 0x81, 0x3000))

    def test_the_inactivity_arm_is_not_a_register_reply(self):
        arm = bytes.fromhex("0100010080022377")
        self.assertTrue(_is_inactivity_arm(arm))
        self.assertTrue(_is_inactivity_arm(struct.pack("<I", 0x55556666) + arm))
        self.assertFalse(_is_inactivity_arm(_leechcore_mrd(0x1000, 1, tag=1)))

    def test_memory_write_tlp_carries_the_dwords(self):
        dwords = tlp_mwr(0x2000, [0x11223344])
        self.assertEqual(dwords[0] & 0xFF, 0x40)
        self.assertEqual(dwords[-1], 0x11223344)
        wide = tlp_mrd(0x1_0000_1000, 1)
        self.assertEqual(wide[0] & 0xFF, 0x20)
        self.assertEqual(len(wide), 4)


class _QuietDevice:
    TIMEOUT_MS = 20
    closed = False

    def write(self, data, n=None):
        return True

    def read_words(self, timeout, link_swapped=True):
        time.sleep(0.01)
        return []

    def close(self):
        self.closed = True


class _ReloadDevice:
    TIMEOUT_MS = 20

    def __init__(self):
        self.written = []
        self.closed = False

    def write(self, data, n=None):
        self.written.append(bytes(data[:n] if n is not None else data))
        return True

    def read_words(self, timeout, link_swapped=True):
        return []

    def close(self):
        self.closed = True


class _QuietImage:
    closed = False

    def __len__(self):
        return 4096

    def close(self):
        self.closed = True


class _SyntheticLike:
    kind = "synthetic"
    file_count = 1
    data_bytes = 4096

    def __init__(self):
        self.data = bytes(range(256)) * 16
        self.closed = False

    def __len__(self):
        return 4096

    def read_into(self, out, n, start, nbytes):
        out[n:n + nbytes] = self.data[start:start + nbytes]

    def close(self):
        self.closed = True


class SyntheticServerTests(unittest.TestCase):
    def test_disk_image_kind_is_mapped(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "disk.img")
            with open(p, "wb") as f:
                f.write(bytes(4096))
            image = open_image(p)
            self.addCleanup(image.close)
            self.assertEqual(image.kind, "mapped")

    def test_serve_banner_is_mapped_for_a_real_image(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "disk.img")
            with open(p, "wb") as f:
                f.write(bytes(4096))
            image = open_image(p)
            stop = threading.Event(); stop.set()
            out = io.StringIO()
            with mock.patch("nvme_ft601_server._offer_hello", return_value=True), \
                    contextlib.redirect_stdout(out):
                serve(_QuietDevice(), image, stop=stop)
            image.close()
        self.assertIn("(4096 bytes, mapped)", out.getvalue())

    def test_serve_banner_reports_synthetic_counts(self):
        image = _SyntheticLike()
        stop = threading.Event(); stop.set()
        out = io.StringIO()
        with mock.patch("nvme_ft601_server._offer_hello", return_value=True), \
                contextlib.redirect_stdout(out):
            serve(_QuietDevice(), image, stop=stop)
        self.assertIn("(4096 bytes, synthetic: 1 files, 4096 bytes)",
                      out.getvalue())

    def test_put_payload_uses_read_into(self):
        image = _SyntheticLike()
        out = bytearray(4096)
        _put_payload(out, 0, image, 0, 4096)
        self.assertEqual(bytes(out), image.data)

    def test_hello_reports_the_synthetic_block_count(self):
        image = _SyntheticLike()
        dev = _ReloadDevice()
        stop = threading.Event(); stop.set()
        hellos = []

        def record_hello(dev, hello, *args, **kwargs):
            hellos.append(hello)
            return True

        with mock.patch("nvme_ft601_server._offer_hello",
                        side_effect=record_hello), \
                contextlib.redirect_stdout(io.StringIO()):
            serve(dev, image, stop=stop)
        header = struct.unpack_from("<IIII", swap_words(hellos[0]))
        self.assertEqual(header, (MAGIC, OP_HELLO, 8, BLOCK))

    def test_pack_replies_synthetic_matches_bytes(self):
        image = _SyntheticLike()
        out = bytearray(HEADER.size + 512)
        n = pack_replies(out, 0, image, [(0, 1)])
        self.assertEqual(bytes(out[:n]),
                         _on_wire(HEADER.pack(MAGIC, OP_DATA, 0, 1)) + image.data[:512])


class StopTests(unittest.TestCase):
    def test_stop_ends_the_server_thread_and_closes_the_chip(self):
        dev = _QuietDevice()
        image = _QuietImage()
        with mock.patch("nvme_ft601_server.open_ft601", return_value=dev), \
                mock.patch("nvme_ft601_server.open_image", return_value=image), \
                mock.patch("nvme_ft601_server._offer_hello", return_value=True):
            server = DiskServer("disk.img")
            server.start()
            self.assertTrue(server.running)
            server.stop()
            server.stop()
        self.assertFalse(server.running)
        self.assertTrue(dev.closed)
        self.assertTrue(image.closed)
        self.assertIsNone(server.error)

    def test_starting_twice_is_refused(self):
        dev = _QuietDevice()
        image = _QuietImage()
        with mock.patch("nvme_ft601_server.open_ft601", return_value=dev), \
                mock.patch("nvme_ft601_server.open_image", return_value=image), \
                mock.patch("nvme_ft601_server._offer_hello", return_value=True):
            server = DiskServer("disk.img")
            server.start()
            try:
                with self.assertRaises(RuntimeError):
                    server.start()
            finally:
                server.stop()

    def test_stop_before_start_is_idle(self):
        server = DiskServer("disk.img")
        server.stop()
        server.stop()
        self.assertFalse(server.running)
        self.assertFalse(server._stop.is_set())

    def test_start_does_not_install_a_signal_handler(self):
        dev = _QuietDevice()
        image = _QuietImage()
        previous = signal.getsignal(signal.SIGTERM)
        caught = []

        def run():
            try:
                server.start()
            except Exception as exc:
                caught.append(exc)

        with mock.patch("nvme_ft601_server.open_ft601", return_value=dev), \
                mock.patch("nvme_ft601_server.open_image", return_value=image), \
                mock.patch("nvme_ft601_server._offer_hello", return_value=True):
            server = DiskServer("disk.img")
            server.start()
            self.assertIs(signal.getsignal(signal.SIGTERM), previous)
            server.stop()
            worker = threading.Thread(target=run)
            worker.start()
            worker.join()
            self.assertEqual(caught, [])
            self.assertIs(signal.getsignal(signal.SIGTERM), previous)
            server.stop()


class DiskServerSyntheticTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.a = os.path.join(self.root, "alpha.bin")
        self.b = os.path.join(self.root, "beta.bin")
        with open(self.a, "wb") as f:
            f.write(b"a" * 5000)
        with open(self.b, "wb") as f:
            f.write(b"b" * 7000)
        self.listing = os.path.join(self.root, "files.txt")
        with open(self.listing, "w", encoding="utf-8") as f:
            f.write(f"# installer set\n\n{self.b}\n")

    def _started(self, **kwargs):
        dev = _QuietDevice()
        with mock.patch("nvme_ft601_server.open_ft601", return_value=dev), \
                mock.patch("nvme_ft601_server._offer_hello", return_value=True), \
                contextlib.redirect_stdout(io.StringIO()):
            server = DiskServer(**kwargs)
            server.start()
        return server, dev

    def test_files_build_a_synthetic_image_and_stop_closes_it(self):
        with mock.patch("nvme_ft601_server.open_image") as open_image:
            server, dev = self._started(files=[self.a, self.b])
            image = server._image
            try:
                self.assertTrue(server.running)
                self.assertEqual(image.kind, "synthetic")
                self.assertEqual(image.file_count, 2)
                self.assertEqual(image.data_bytes, 12000)
                self.assertTrue(all(s.fd is not None for s in image._sources))
            finally:
                server.stop()
        open_image.assert_not_called()
        self.assertFalse(server.running)
        self.assertTrue(dev.closed)
        self.assertIsNone(server.error)
        self.assertTrue(all(s.fd is None for s in image._sources))

    def test_single_path_is_accepted(self):
        server, dev = self._started(files=self.a)
        try:
            self.assertEqual(server._image.file_count, 1)
            self.assertEqual(server._image.data_bytes, 5000)
        finally:
            server.stop()
        self.assertTrue(dev.closed)

    def test_files_from_combines_with_files_in_order(self):
        server, dev = self._started(files=[self.a], files_from=self.listing)
        try:
            names = [s.name for s in server._image._sources]
            self.assertEqual(names, ["alpha.bin", "beta.bin"])
        finally:
            server.stop()
        self.assertTrue(dev.closed)

    def test_size_and_label_are_passed_through(self):
        for size, expected in (("8M", 8 << 20), (4 << 20, 4 << 20)):
            with self.subTest(size=size):
                server, dev = self._started(
                    files=[self.a], size=size, label="INSTALLER")
                try:
                    self.assertEqual(len(server._image), expected)
                    self.assertEqual(server._image._label, "INSTALLER")
                finally:
                    server.stop()
                self.assertTrue(dev.closed)

    def test_invalid_configuration_is_rejected(self):
        cases = [
            ({}, "image or files is required"),
            ({"image": "disk.img", "files": [self.a]}, "mutually exclusive"),
            ({"image": "disk.img", "files_from": self.listing}, "mutually exclusive"),
            ({"image": "disk.img", "load": True, "files": [self.a]},
             "load cannot be used with files"),
            ({"image": "disk.img", "files_from": self.listing, "load": True},
             "load cannot be used with files"),
            ({"image": "disk.img", "size": "8M"}, "size requires"),
            ({"image": "disk.img", "label": "X"}, "label requires"),
            ({"image": "disk.img", "label": ""}, "label requires"),
            ({"files": 123}, "files must be"),
            ({"files": [123]}, "invalid file path"),
            ({"files_from": 123}, "files_from must be"),
            ({"files": [self.a], "size": True}, "size must be"),
            ({"files": [self.a], "size": object()}, "size must be"),
            ({"files": [self.a], "size": 0}, "size must be positive"),
            ({"files": [self.a], "label": 123}, "label must be"),
        ]
        for kwargs, message in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, message):
                    DiskServer(**kwargs)
        with self.assertRaises(ValueError):
            DiskServer(files=[self.a], size="0")

    def test_missing_source_fails_before_device_and_can_retry(self):
        missing = os.path.join(self.root, "late.bin")
        dev = _QuietDevice()
        with mock.patch("nvme_ft601_server.open_ft601", return_value=dev) as open_ft601, \
                mock.patch("nvme_ft601_server._offer_hello", return_value=True), \
                contextlib.redirect_stdout(io.StringIO()):
            server = DiskServer(files=[missing])
            with self.assertRaises(OSError):
                server.start()
            open_ft601.assert_not_called()
            self.assertFalse(server.running)
            self.assertIsNone(server._image)
            with open(missing, "wb") as f:
                f.write(b"late")
            server.start()
            try:
                self.assertEqual(server._image.file_count, 1)
            finally:
                server.stop()
        self.assertTrue(dev.closed)

    def test_missing_files_from_fails_before_device(self):
        missing = os.path.join(self.root, "missing.txt")
        with mock.patch("nvme_ft601_server.open_ft601") as open_ft601:
            server = DiskServer(files=[self.a], files_from=missing)
            with self.assertRaises(OSError):
                server.start()
        open_ft601.assert_not_called()
        self.assertFalse(server.running)
        self.assertIsNone(server._image)

    def test_start_failure_closes_the_synthetic_image(self):
        with mock.patch("nvme_ft601_server.TunnelHub",
                        side_effect=OSError("port busy")), \
                mock.patch("nvme_ft601_server.open_ft601") as open_ft601, \
                mock.patch.object(SyntheticExt4, "close",
                                  autospec=True,
                                  wraps=SyntheticExt4.close) as close:
            server = DiskServer(files=[self.a], relay=28475)
            with self.assertRaises(OSError):
                server.start()
        open_ft601.assert_not_called()
        self.assertIsNone(server._image)
        self.assertIsNone(server._tunnel)
        self.assertFalse(server.running)
        close.assert_called_once()

    def test_stop_handles_loaded_bytes_image(self):
        dev = _QuietDevice()
        with mock.patch("nvme_ft601_server.open_ft601", return_value=dev), \
                mock.patch("nvme_ft601_server.load_image",
                           return_value=b"x" * 4096), \
                mock.patch("nvme_ft601_server._offer_hello", return_value=True), \
                contextlib.redirect_stdout(io.StringIO()):
            server = DiskServer("disk.img", load=True)
            server.start()
            server.stop()
        self.assertFalse(server.running)
        self.assertTrue(dev.closed)
        self.assertIsNone(server.error)


def _wire_reload():
    return swap_words(pack_reload())


class _LosingDevice:
    """A device that loses the FT601 on the first read after a RELOAD frame.

    Before the frame it behaves like a quiet pipe, so a test can start the
    server, ask for a reload, and watch the loss land right after the frame.
    """

    TIMEOUT_MS = 20

    def __init__(self):
        self.written = []
        self.closed = False

    def write(self, data, n=None):
        self.written.append(bytes(data[:n] if n is not None else data))
        return True

    def read_words(self, timeout, link_swapped=True):
        if any(_wire_reload() in w for w in self.written):
            raise Ft601Lost(1)      # the IPROG reset lands on the next USB op
        time.sleep(0.01)
        return []

    def close(self):
        self.closed = True


class _LostDevice:
    """A device that loses the FT601 on the first read, reload or no reload."""

    TIMEOUT_MS = 20

    def __init__(self):
        self.closed = False

    def write(self, data, n=None):
        return True

    def read_words(self, timeout, link_swapped=True):
        raise Ft601Lost(1)

    def close(self):
        self.closed = True


class ReloadTests(unittest.TestCase):
    def test_pack_reload_is_a_four_word_header_with_opcode_ten(self):
        magic, op, a, b = HEADER.unpack(pack_reload())
        self.assertEqual(magic, MAGIC)
        self.assertEqual(op, 10)
        self.assertEqual((a, b), (0, 0))
        self.assertEqual(len(pack_reload()), HEADER.size)  # 16, no payload

    def test_send_reload_writes_the_swapped_frame_and_closes(self):
        dev = _ReloadDevice()
        with mock.patch("nvme_ft601_server.open_ft601", return_value=dev):
            send_reload("lib.dummy")
        self.assertEqual(dev.written, [swap_words(pack_reload())])
        self.assertTrue(dev.closed)

    def test_send_reload_missing_device_raises(self):
        with mock.patch("nvme_ft601_server.open_ft601",
                        side_effect=Ft601Missing("0403:601f not on bus")):
            with self.assertRaises(Ft601Missing):
                send_reload("lib.dummy")

    def test_serve_sends_reload_when_flag_set(self):
        dev = _ReloadDevice()
        image = _QuietImage()
        with mock.patch("nvme_ft601_server.open_ft601", return_value=dev), \
                mock.patch("nvme_ft601_server.open_image", return_value=image), \
                mock.patch("nvme_ft601_server._offer_hello", return_value=True):
            server = DiskServer("disk.img")
            server.start()
            server.reload()                 # serve thread is running -> Event path
            deadline = time.time() + 2.0
            while not any(_wire_reload() in w for w in dev.written) and time.time() < deadline:
                time.sleep(0.01)
            server.stop()
        self.assertTrue(any(_wire_reload() in w for w in dev.written),
                        "serve loop never sent the reload frame")

    def test_reload_while_not_running_sends_inline(self):
        dev = _ReloadDevice()
        with mock.patch("nvme_ft601_server.open_ft601", return_value=dev):
            server = DiskServer("disk.img")   # never started
            server.reload()
        self.assertEqual(dev.written, [swap_words(pack_reload())])
        self.assertTrue(dev.closed)

    def test_start_clears_stale_reload_request(self):
        dev = _QuietDevice(); image = _QuietImage()
        with mock.patch("nvme_ft601_server.open_ft601", return_value=dev), \
                mock.patch("nvme_ft601_server.open_image", return_value=image), \
                mock.patch("nvme_ft601_server._offer_hello", return_value=True):
            server = DiskServer("disk.img")
            server._reload.set()               # simulate a stale request
            server.start()
            self.assertFalse(server._reload.is_set())
            server.stop()

    def test_cli_reload_needs_no_image_and_sends(self):
        with mock.patch.object(sys, "argv", ["nvme_ft601_server.py", "--reload"]), \
                mock.patch("nvme_ft601_server.send_reload") as sr:
            main()
        sr.assert_called_once()

    def test_reload_device_loss_reconnects_and_serves_again(self):
        fake1 = _LosingDevice()
        fake2 = _QuietDevice()
        calls = []
        hellos = []

        def fake_open(libname, wait=False):
            calls.append(wait)
            return fake1 if len(calls) == 1 else fake2

        def fake_hello(*args, **kwargs):
            hellos.append(args)
            return True

        with mock.patch("nvme_ft601_server.open_ft601", side_effect=fake_open), \
                mock.patch("nvme_ft601_server.open_image",
                           return_value=_QuietImage()), \
                mock.patch("nvme_ft601_server._offer_hello",
                           side_effect=fake_hello):
            server = DiskServer("disk.img")
            server.start()
            server.reload()
            deadline = time.time() + 2.0
            while len(hellos) < 2 and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(hellos), 2,
                             "server did not re-serve after the reload loss")
            self.assertTrue(server.running)
            self.assertTrue(fake1.closed)
            self.assertFalse(fake2.closed)
            self.assertIsNone(server.error)
            # The reconnect poll must never use wait=True: it has no stop
            # flag check and would wedge stop().
            self.assertEqual(calls, [False, False])
            server.stop()
        self.assertTrue(fake2.closed)

    def test_device_loss_without_reload_stops_the_server(self):
        dev = _LostDevice()
        image = _QuietImage()
        calls = []

        def fake_open(libname, wait=False):
            calls.append(wait)
            return dev

        with mock.patch("nvme_ft601_server.open_ft601", side_effect=fake_open), \
                mock.patch("nvme_ft601_server.open_image", return_value=image), \
                mock.patch("nvme_ft601_server._offer_hello", return_value=True):
            server = DiskServer("disk.img")
            server.start()
            deadline = time.time() + 2.0
            while server.running and time.time() < deadline:
                time.sleep(0.01)
            self.assertFalse(server.running)
            self.assertIsInstance(server.error, Ft601Lost)
            self.assertTrue(dev.closed)
            server.stop()
        self.assertEqual(calls, [False],
                         "no reconnect attempt without a reload")

    def test_stop_while_waiting_for_reenumeration_exits_cleanly(self):
        dev = _LosingDevice()
        image = _QuietImage()
        calls = []

        def fake_open(libname, wait=False):
            calls.append(wait)
            if len(calls) == 1:
                return dev
            # The FPGA has not come back yet: absence, as open_ft601
            # raises it (SystemExit, a BaseException).
            raise SystemExit("FT601 (0403:601f) not found")

        with mock.patch("nvme_ft601_server.open_ft601", side_effect=fake_open), \
                mock.patch("nvme_ft601_server.open_image", return_value=image), \
                mock.patch("nvme_ft601_server._offer_hello", return_value=True):
            server = DiskServer("disk.img")
            server.start()
            server.reload()
            deadline = time.time() + 2.0
            while len(calls) < 2 and time.time() < deadline:
                time.sleep(0.01)
            self.assertGreaterEqual(
                len(calls), 2, "thread never waited for re-enumeration")
            server.stop()          # no TimeoutError: the wait is stop-aware
            self.assertFalse(server.running)
            self.assertIsNone(server.error)
            self.assertTrue(dev.closed)


class _ProbeDevice:
    def __init__(self, reads):
        self.reads = list(reads)
        self.written = []
        self.ended = 0

    def write(self, data, n=None):
        self.written.append(bytes(data[:n] if n is not None else data))
        return True

    def read_words(self, timeout, link_swapped=True):
        if not self.reads:
            return []
        return self.reads.pop(0)

    def end_read(self):
        self.ended += 1


class ProbeTests(unittest.TestCase):
    def test_core_magic_is_pcileech_and_the_session_is_closed(self):
        dev = _ProbeDevice([[], [0x0000AB89]])
        self.assertEqual(probe_gateware(dev), "pcileech")
        self.assertEqual(dev.written, [bytes((0x00, 0x00, 0x00, 0x00,
                                               0x00, 0x00, 0x13, 0x77))])
        self.assertGreaterEqual(dev.ended, 2)

    def test_pads_and_silence_are_the_nvme_image(self):
        dev = _ProbeDevice([[], [], []])
        self.assertEqual(probe_gateware(dev), "nvme")
        self.assertEqual(len(dev.written), 1)
        self.assertGreaterEqual(dev.ended, 2)

    def test_a_byte_swapped_magic_still_names_pcileech(self):
        dev = _ProbeDevice([[], [0x89AB0000]])
        self.assertEqual(probe_gateware(dev), "pcileech")


def _pack_ascii_words(text):
    """Big-endian ASCII groups of four, short final group left-shifted."""
    raw = text.encode("ascii")
    return [int.from_bytes(raw[i:i + 4].ljust(4, b"\x00"), "big")
            for i in range(0, len(raw), 4)]


class _VersionDevice:
    """One IN transfer of pre-built reply words, then silence."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.written = []

    def write(self, data, n=None):
        self.written.append(bytes(data[:n] if n is not None else data))
        return True

    def read_words(self, timeout, link_swapped=True):
        if not self.replies:
            return []
        return self.replies.pop(0)


class VersionTests(unittest.TestCase):
    def test_pack_version_header_fields(self):
        magic, op, a, b = HEADER.unpack(pack_version(0x42))
        self.assertEqual((magic, op, a, b), (MAGIC, OP_VERSION, 0x42, 0))
        self.assertEqual(len(pack_version()), HEADER.size)

    def test_query_gateware_version_decodes_the_reply(self):
        version = "2026-12-15-a1497ff*"
        payload = _pack_ascii_words(version)
        reply = [MAGIC, OP_REPLY, 0x56455253, (ST_OK << 24) | len(payload)] + payload
        dev = _VersionDevice([reply])
        self.assertEqual(query_gateware_version(dev), version)
        self.assertEqual(dev.written, [swap_words(pack_version(0x56455253))])

    def test_query_gateware_version_returns_none_on_timeout(self):
        dev = _VersionDevice([])
        self.assertIsNone(query_gateware_version(dev, timeout=0.02))
        self.assertEqual(dev.written, [swap_words(pack_version(0x56455253))])

    def test_query_gateware_version_returns_none_on_bad_status(self):
        dev = _VersionDevice([[MAGIC, OP_REPLY, 0x56455253, 1 << 24]])
        self.assertIsNone(query_gateware_version(dev))

    def test_query_gateware_version_ignores_other_cookies(self):
        version = "2026-12-15-a1497ff*"
        payload = _pack_ascii_words(version)
        good = [MAGIC, OP_REPLY, 0x56455253, (ST_OK << 24) | len(payload)] + payload
        dev = _VersionDevice([[MAGIC, OP_REPLY, 0xBADC0DE, 0], good])
        self.assertEqual(query_gateware_version(dev), version)

    def test_query_gateware_version_stops_at_the_first_nul(self):
        payload = _pack_ascii_words("abcd") + [0x00000000] + _pack_ascii_words("junk")
        dev = _VersionDevice([[MAGIC, OP_REPLY, 0x56455253,
                               (ST_OK << 24) | len(payload)] + payload])
        self.assertEqual(query_gateware_version(dev), "abcd")


class VersionProbeCliTests(unittest.TestCase):
    def _run_probe(self, kind, version):
        dev = _QuietDevice()
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["nvme_ft601_server.py", "--probe"]), \
                mock.patch("nvme_ft601_server.open_ft601", return_value=dev), \
                mock.patch("nvme_ft601_server.probe_gateware", return_value=kind), \
                mock.patch("nvme_ft601_server.query_gateware_version",
                           return_value=version) as query, \
                contextlib.redirect_stdout(out):
            main()
        return dev, query, out.getvalue()

    def test_probe_prints_nvme_with_version(self):
        version = "2026-12-15-a1497ff*"
        dev, query, text = self._run_probe("nvme", version)
        self.assertEqual(text.strip(), f"nvme {version}")
        query.assert_called_once()
        self.assertTrue(dev.closed)

    def test_probe_prints_nvme_without_version(self):
        dev, query, text = self._run_probe("nvme", None)
        self.assertEqual(text.strip(), "nvme")
        query.assert_called_once()
        self.assertTrue(dev.closed)

    def test_probe_prints_pcileech_and_does_not_query_version(self):
        dev, query, text = self._run_probe("pcileech", None)
        self.assertEqual(text.strip(), "pcileech")
        query.assert_not_called()
        self.assertTrue(dev.closed)


class GatewareInfoTests(unittest.TestCase):
    def _probe(self, kind, version, **kwargs):
        dev = _QuietDevice()
        with mock.patch("nvme_ft601_server.open_ft601",
                        return_value=dev) as open_ft601, \
                mock.patch("nvme_ft601_server.probe_gateware",
                           return_value=kind), \
                mock.patch("nvme_ft601_server.query_gateware_version",
                           return_value=version) as query:
            info = probe_gateware_info(**kwargs)
        return info, dev, open_ft601, query

    def test_info_reports_nvme_with_version(self):
        version = "2026-12-15-a1497ff*"
        info, dev, open_ft601, query = self._probe("nvme", version)
        self.assertEqual(info, GatewareInfo("nvme", version))
        open_ft601.assert_called_once_with("libftd3xx.so", wait=False)
        query.assert_called_once()
        self.assertTrue(dev.closed)

    def test_info_reports_pcileech_without_querying_version(self):
        info, dev, open_ft601, query = self._probe("pcileech", None)
        self.assertEqual(info, GatewareInfo("pcileech", None))
        open_ft601.assert_called_once_with("libftd3xx.so", wait=False)
        query.assert_not_called()
        self.assertTrue(dev.closed)

    def test_info_reports_nvme_without_version(self):
        info, dev, open_ft601, query = self._probe("nvme", None)
        self.assertEqual(info, GatewareInfo("nvme", None))
        query.assert_called_once()
        self.assertTrue(dev.closed)

    def test_info_uses_the_explicit_library(self):
        dev = _QuietDevice()
        with mock.patch("nvme_ft601_server.open_ft601",
                        return_value=dev) as open_ft601, \
                mock.patch("nvme_ft601_server.probe_gateware",
                           return_value="nvme"), \
                mock.patch("nvme_ft601_server.query_gateware_version",
                           return_value="v"):
            info = probe_gateware_info(lib="custom.so")
        self.assertEqual(info, GatewareInfo("nvme", "v"))
        open_ft601.assert_called_once_with("custom.so", wait=False)
        self.assertTrue(dev.closed)

    def test_info_uses_a_stopped_servers_library(self):
        dev = _QuietDevice()
        server = DiskServer("disk.img", lib="custom.so")
        with mock.patch("nvme_ft601_server.open_ft601",
                        return_value=dev) as open_ft601, \
                mock.patch("nvme_ft601_server.probe_gateware",
                           return_value="nvme"), \
                mock.patch("nvme_ft601_server.query_gateware_version",
                           return_value=None):
            info = probe_gateware_info(server)
        self.assertEqual(info, GatewareInfo("nvme", None))
        open_ft601.assert_called_once_with("custom.so", wait=False)
        self.assertTrue(dev.closed)

    def test_info_from_a_running_server_uses_the_cached_version(self):
        version = "2026-12-15-a1497ff*"
        dev = _QuietDevice()
        image = _QuietImage()
        with mock.patch("nvme_ft601_server.open_ft601",
                        return_value=dev) as open_ft601, \
                mock.patch("nvme_ft601_server.open_image",
                           return_value=image), \
                mock.patch("nvme_ft601_server._offer_hello",
                           return_value=True), \
                mock.patch("nvme_ft601_server.query_gateware_version",
                           return_value=version) as query:
            server = DiskServer("disk.img")
            server.start()
            try:
                self.assertEqual(probe_gateware_info(server),
                                 GatewareInfo("nvme", version))
                self.assertEqual(server.probe(), GatewareInfo("nvme", version))
            finally:
                server.stop()
        open_ft601.assert_called_once_with("libftd3xx.so", wait=False)
        query.assert_called_once()
        self.assertFalse(server.running)
        self.assertIsNone(server.error)
        self.assertTrue(dev.closed)
        self.assertTrue(image.closed)


class RelayTests(unittest.TestCase):
    def test_the_trailer_ends_the_relay_buffer(self):
        prefix = struct.pack("<I", 0x11223344)
        pad = struct.pack("<I", 0x66665555)
        trailer = struct.pack("<IIII", MAGIC, OP_REPLY, 7, 0)
        blob = prefix + pad + trailer + b"xxxx"
        self.assertEqual(relay_end(blob), len(prefix) + len(pad) + len(trailer))
        self.assertIsNone(relay_end(prefix + pad + trailer[:12]))

    def test_a_disk_opcode_is_not_part_of_the_relay(self):
        blob = struct.pack("<IIII", MAGIC, OP_READ, 0, 1)
        with self.assertRaises(RelayCollision):
            relay_end(blob)

    def test_a_relay_frame_is_written_and_answered_unchanged(self):
        hub = TunnelHub(relay="127.0.0.1:0")
        try:
            host, port = hub.relay_listen.getsockname()[:2]
            trailer = struct.pack("<IIII", MAGIC, OP_REPLY, 1, 0)
            seen = {}

            class Dev:
                def relay(self, wire, emit):
                    seen["wire"] = wire
                    emit(b"\x11\x22\x33\x44" + trailer)
                    return True

            payload = b"\x00" * 32
            expect = b"\x11\x22\x33\x44" + trailer
            sock = socket.create_connection((host, port))
            try:
                sock.sendall(struct.pack("<I", len(payload)) + payload)
                for _ in range(50):
                    hub.poll()
                    if hub.relay_wire is not None:
                        break
                    time.sleep(0.01)
                hub.serve_relay(Dev(), [])
                sock.settimeout(2)
                body = b""
                while len(body) < len(expect):
                    body += sock.recv(len(expect) - len(body))
            finally:
                sock.close()
        finally:
            hub.close()
        self.assertEqual(seen["wire"], payload)
        self.assertEqual(body, expect)

    def test_a_relay_trace_names_each_read_and_its_reply(self):
        addr = 0x12200000
        beats = pcileech_beats(tlp_mrd(addr, 1024))
        beats += pcileech_beats(tlp_mrd(addr + 0x1000, 256))
        wire = swap_words(pack_tunnel(1, beats))
        ops = relay_memory_ops(wire)
        self.assertEqual(ops, [
            ("read", addr, 1024, 1280),
            ("read", addr + 0x1000, 256, 320),
        ])
        payload = array("I", range(1280 + 320))
        trailer = struct.pack("<IIII", MAGIC, OP_REPLY, 9, 0)
        pad = struct.pack("<I", 0x66665555)
        blob = payload.tobytes() + pad + trailer
        status, words = relay_payload(blob)
        self.assertEqual(status, 0)
        self.assertEqual(list(words), list(payload))
        lines = relay_trace_lines(wire, blob, "trailer")
        self.assertEqual(len(lines), 2)
        self.assertIn(f"addr=0x{addr:x} dwords=1024 words=1280/1280", lines[0])
        self.assertIn("status=0", lines[0])
        self.assertIn(f"addr=0x{addr + 0x1000:x} dwords=256 words=320/320", lines[1])
        short = relay_trace_lines(wire, payload.tobytes()[:64] + trailer, "trailer")
        self.assertTrue(short[0].startswith("relay result"))
        self.assertIn("words=16/1600", short[0])
        self.assertEqual(len(short), 3)

    def test_hello_is_sent_again_until_the_cpu_answers(self):
        class Dev:
            def __init__(self):
                self.writes = []
                self.ended = 0

            def end_read(self):
                self.ended += 1

            def write(self, data, n=None):
                self.writes.append(bytes(data))
                return True

            def read_words(self, timeout, link_swapped=True):
                # Two writes per try: HELLO, then the register check.
                if len(self.writes) >= 4:
                    return [MAGIC, OP_REPLY, 0xC0FFEE01, 1, 0xAB89]
                return []

        dev = Dev()
        self.assertTrue(_offer_hello(
            dev, b"hello", "relay closed", pause=0, reply_s=0.02))
        self.assertGreaterEqual(len(dev.writes), 4)
        self.assertGreaterEqual(dev.ended, 2)

    def test_hello_is_not_accepted_without_a_reply(self):
        class Dev:
            def end_read(self):
                pass

            def write(self, data, n=None):
                return True

            def read_words(self, timeout, link_swapped=True):
                return []

        self.assertFalse(_offer_hello(
            Dev(), b"hello", "startup", tries=1, pause=0, reply_s=0.01))

    def test_hello_stops_without_writing(self):
        class Stop:
            def is_set(self):
                return True

        class Dev:
            def end_read(self):
                pass

            def write(self, data, n=None):
                raise AssertionError("wrote after stop")

        self.assertFalse(_offer_hello(
            Dev(), b"hello", "startup", stop=Stop(), pause=0))

    def test_filler_is_filler_in_either_byte_order(self):
        pad = (0x66665555).to_bytes(4, "little") * 4
        swapped = array("I", [0x66665555, 0x55556666])
        swapped.byteswap()
        self.assertTrue(only_filler(pad))
        self.assertTrue(only_filler(swapped.tobytes()))
        self.assertFalse(only_filler(pad + b"\x01\x00\x00\x00"))

    def test_a_quiet_relay_client_is_dropped(self):
        hub = TunnelHub(relay="127.0.0.1:0")
        try:
            host, port = hub.relay_listen.getsockname()[:2]
            sock = socket.create_connection((host, port))
            try:
                hub.poll()
                self.assertIsNotNone(hub.relay_client)
                hub.relay_active = time.monotonic() - RELAY_IDLE - 0.1
                hub.poll()
                self.assertIsNone(hub.relay_client)
                self.assertTrue(hub.resume_disk)
            finally:
                sock.close()
        finally:
            hub.close()

    def test_a_failed_relay_write_resyncs_the_tunnel(self):
        # A relay write that truncates leaves the FT601 tunnel engine waiting
        # for the rest of the frame, and the next HELLO would be eaten as its
        # payload. A failed write must raise resume_disk the same way a
        # dropped client does, so the serve loop HELLOes again promptly instead
        # of sitting through the 20 s HELLO period. A successful write must not.
        hub = TunnelHub(relay="127.0.0.1:0")
        try:
            class OkDev:
                def relay(self, wire, emit):
                    return True

            class FailDev:
                def relay(self, wire, emit):
                    return False

            hub.relay_wire = b"\x00" * 32
            hub.serve_relay(OkDev(), [])
            self.assertFalse(hub.resume_disk)

            hub.relay_wire = b"\x00" * 32
            hub.serve_relay(FailDev(), [])
            self.assertTrue(hub.resume_disk)
        finally:
            hub.close()


class SyntheticCliTests(unittest.TestCase):
    def _run_main(self, argv, serve_side_effect=KeyboardInterrupt):
        with mock.patch.object(sys, "argv", argv), \
                mock.patch("nvme_ft601_server.open_ft601",
                           return_value=_QuietDevice()), \
                mock.patch("nvme_ft601_server.serve",
                           side_effect=serve_side_effect) as serve:
            main()
        return serve

    def test_files_build_a_synthetic_image_and_close_it(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.bin")
            with open(p, "wb") as f:
                f.write(b"a" * 10)
            closed = []
            original = SyntheticExt4.close
            def close(self):
                closed.append(self); original(self)
            with mock.patch.object(SyntheticExt4, "close", close):
                serve = self._run_main(["nvme_ft601_server.py", "--files", p])
        image = serve.call_args.args[1]
        self.assertEqual(image.kind, "synthetic")
        self.assertEqual(image.file_count, 1)
        self.assertEqual(len(closed), 1)

    def test_files_from_combines_comments_and_blank_lines(self):
        with tempfile.TemporaryDirectory() as d:
            a = os.path.join(d, "a.bin")
            with open(a, "wb") as f:
                f.write(b"a")
            b = os.path.join(d, "b.bin")
            with open(b, "wb") as f:
                f.write(b"b")
            listing = os.path.join(d, "files.txt")
            with open(listing, "w") as f:
                f.write(f"# install set\n\n{a}\n{b}\n")
            serve = self._run_main(
                ["nvme_ft601_server.py", "--files-from", listing])
        self.assertEqual(serve.call_args.args[1].file_count, 2)

    def test_positional_image_still_works(self):
        image = _QuietImage()
        with mock.patch("nvme_ft601_server.open_image", return_value=image) as oi:
            serve = self._run_main(["nvme_ft601_server.py", "disk.img"])
        oi.assert_called_once_with("disk.img")
        self.assertEqual(serve.call_args.args[1], image)

    def test_load_and_files_are_rejected(self):
        with self.assertRaises(SystemExit):
            self._run_main(["nvme_ft601_server.py", "--load", "--files", "x"])

    def test_image_and_files_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit):
            self._run_main(["nvme_ft601_server.py", "disk.img", "--files", "x"])

    def test_no_image_and_no_files_is_an_error(self):
        with self.assertRaises(SystemExit):
            self._run_main(["nvme_ft601_server.py"])

    def test_missing_file_fails_before_opening_the_device(self):
        with mock.patch.object(sys, "argv",
                               ["nvme_ft601_server.py", "--files", "/no/such"]), \
                mock.patch("nvme_ft601_server.open_ft601") as of:
            with self.assertRaises(SystemExit):
                main()
        of.assert_not_called()

    def test_size_and_label_are_passed_through(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.bin")
            with open(p, "wb") as f:
                f.write(b"a")
            serve = self._run_main(
                ["nvme_ft601_server.py", "--files", p,
                 "--size", "8M", "--label", "INSTALLER"])
        self.assertEqual(len(serve.call_args.args[1]), 8 << 20)
        self.assertEqual(serve.call_args.args[1]._label, "INSTALLER")

    def test_empty_label_without_files_is_rejected(self):
        with self.assertRaises(SystemExit):
            self._run_main(["nvme_ft601_server.py", "--label", ""])


if __name__ == "__main__":
    unittest.main()
