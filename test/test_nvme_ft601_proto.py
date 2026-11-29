"""Framing for the FT601 disk server, without the USB device."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "software"))

from nvme_ft601_server import (BLOCK, MAGIC, OP_DATA, OP_HELLO, OP_READ,
                               pack_data, pack_hello, parse_header)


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

    def test_read_past_the_end_is_rejected(self):
        image = bytes(BLOCK * 2)
        self.assertIsNone(pack_data(image, 1, 2))
        self.assertIsNone(pack_data(image, 0, 0))
        self.assertIsNone(pack_data(image, 0, 9))

    def test_request_header_parses(self):
        import struct
        blob = struct.pack("<IIII", MAGIC, OP_READ, 3, 1)
        self.assertEqual(parse_header(blob), (OP_READ, 3, 1))


if __name__ == "__main__":
    unittest.main()
