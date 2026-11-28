#
# Self-check for gateware/disk_image.py: build a FAT12 image and parse it back.
# This substitutes for a loop-mount when verifying the on-chip disk layout.

import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gateware.disk_image import build_fat12_image, read_fat12_file, image_to_words


class TestDiskImage(unittest.TestCase):
    def test_boot_signature_and_bpb(self):
        img = build_fat12_image(64 * 1024)
        self.assertEqual(len(img), 64 * 1024)
        self.assertEqual(img[0x1FE], 0x55)
        self.assertEqual(img[0x1FF], 0xAA)
        self.assertEqual(struct.unpack_from("<H", img, 0x0B)[0], 512)   # bytes/sector
        self.assertEqual(struct.unpack_from("<H", img, 0x13)[0], 128)   # total sectors
        self.assertEqual(bytes(img[0x36:0x3E]), b"FAT12   ")

    def test_default_readme_roundtrip(self):
        img = build_fat12_image(64 * 1024)
        data = read_fat12_file(img, "README.TXT")
        self.assertIn(b"FPGA NVMe controller", data)

    def test_multi_sector_file_roundtrip(self):
        payload = bytes((i * 7) & 0xFF for i in range(4000))  # spans several clusters
        img = build_fat12_image(64 * 1024, files=[("DATA.BIN", payload)])
        self.assertEqual(read_fat12_file(img, "DATA.BIN"), payload)

    def test_words_length(self):
        img = build_fat12_image(32 * 1024)
        words = image_to_words(img)
        self.assertEqual(len(words), (32 * 1024) // 4)


if __name__ == "__main__":
    unittest.main()
