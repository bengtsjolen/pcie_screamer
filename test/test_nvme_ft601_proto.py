"""Framing for the FT601 disk server, without the USB device."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "software"))

from nvme_ft601_server import (BLOCK, HEADER, MAGIC, OP_DATA, OP_END, OP_ERROR,
                               OP_HELLO, OP_READ, _on_wire, pack_data,
                               pack_hello, pack_replies, parse_header,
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

    def test_pre_swapped_image_matches_a_per_batch_swap(self):
        raw = bytes([i & 0xff for i in range(BLOCK * 4)])
        image = swap_words(raw)
        payload = pack_data(image, 1, 2)
        sent = swap_words(payload[:16]) + payload[16:]
        self.assertEqual(sent, _on_wire(pack_data(raw, 1, 2)))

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
        image = swap_words(raw)
        reads = [(0, 4), (4, 4), (9, 1)]
        out = bytearray(BLOCK * 32)
        n = pack_replies(out, 0, memoryview(image), reads)
        want = b"".join(_on_wire(pack_data(raw, lba, count)) for lba, count in reads)
        self.assertEqual(bytes(out[:n]), want)

    def test_rejected_read_gets_an_error_header(self):
        image = bytes(BLOCK * 2)
        out = bytearray(BLOCK * 4)
        n = pack_replies(out, 0, memoryview(image), [(1, 2)])
        self.assertEqual(n, HEADER.size)
        self.assertEqual(parse_header(swap_words(bytes(out[:n]))), (OP_ERROR, 1, 1))


if __name__ == "__main__":
    unittest.main()
