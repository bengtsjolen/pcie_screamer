import hashlib
import json
import tempfile
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from software.bitstream_metadata import (  # noqa: E402
    parse_build_version,
    write_bitstream_metadata,
    write_build_metadata,
)


class TestBitstreamMetadata(unittest.TestCase):
    def test_parse_build_version(self):
        self.assertEqual(
            parse_build_version("2026-12-21-4c34d87"),
            ("2026-12-21", "4c34d87", False),
        )
        self.assertEqual(
            parse_build_version("2026-12-21-4c34d87*"),
            ("2026-12-21", "4c34d87", True),
        )
        self.assertEqual(parse_build_version("unknown"), ("", "unknown", False))

    def test_write_metadata_next_to_bin(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_path = Path(tmp) / "soc_nvme_tunnel.bin"
            payload = b"bitstream payload\n"
            bin_path.write_bytes(payload)
            data = write_bitstream_metadata(
                str(bin_path),
                "2026-12-21-4c34d87",
                built_at="2026-12-21T14:59:00Z",
            )
            meta_path = Path(tmp) / "soc_nvme_tunnel.json"
            self.assertTrue(meta_path.exists())
            written = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(written, data)
            self.assertEqual(written["schema"], 1)
            self.assertEqual(written["version"], "2026-12-21-4c34d87")
            self.assertEqual(written["date"], "2026-12-21")
            self.assertEqual(written["commit"], "4c34d87")
            self.assertIs(written["dirty"], False)
            self.assertEqual(written["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(written["built_at"], "2026-12-21T14:59:00Z")

    def test_write_build_metadata_reads_bios_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "software" / "bios").mkdir(parents=True)
            (root / "software" / "bios" / "bios.version").write_text(
                "2026-12-21-4c34d87*\n", encoding="utf-8"
            )
            gateware = root / "gateware"
            gateware.mkdir()
            bin_path = gateware / "soc_nvme_tunnel.bin"
            bin_path.write_bytes(b"abc")
            data = write_build_metadata(
                str(root), str(gateware), "soc_nvme_tunnel",
                built_at="2026-12-21T15:00:00Z",
            )
            self.assertEqual(data["version"], "2026-12-21-4c34d87*")
            self.assertEqual(data["dirty"], True)
            self.assertEqual(data["sha256"], hashlib.sha256(b"abc").hexdigest())
            self.assertTrue((gateware / "soc_nvme_tunnel.json").exists())

    def test_makefile_writes_bios_version_and_cleans_it(self):
        text = (ROOT / "software" / "soc_nvme" / "Makefile").read_text(encoding="utf-8")
        self.assertIn("bios.version", text)
        self.assertIn("$(BUILD_VERSION)", text)
        self.assertRegex(text, r"all:\s*bios\.bin\s+bios\.version")

    def test_tunnel_build_writes_metadata_after_build(self):
        text = (ROOT / "soc_nvme_tunnel.py").read_text(encoding="utf-8")
        self.assertIn("write_build_metadata", text)
        self.assertIn("bios.version", text)


if __name__ == "__main__":
    unittest.main()
