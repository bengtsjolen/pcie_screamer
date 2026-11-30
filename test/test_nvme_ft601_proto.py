"""Framing for the FT601 disk server, without the USB device."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "software"))

from nvme_ft601_server import (BLOCK, HEADER, MAGIC, OP_DATA, OP_END, OP_ERROR,
                               OP_HELLO, OP_READ, _on_wire, load_image, open_image,
                               pack_data, pack_hello, pack_replies, parse_header,
                               swap_words, take_burst, wire_to_words)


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


if __name__ == "__main__":
    unittest.main()
