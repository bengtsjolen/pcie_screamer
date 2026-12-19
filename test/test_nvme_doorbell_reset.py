import os
import re
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MAIN_C = os.path.join(REPO, "software", "soc_nvme", "main.c")


class TestFirmwareDoorbellReset(unittest.TestCase):
    def test_controller_enable_clears_doorbells_before_ready(self):
        with open(MAIN_C, encoding="utf-8") as f:
            src = f.read()
        m = re.search(
            r"static\s+void\s+controller_enable\s*\([^)]*\)\s*\{"
            r"(.*?)\n\}", src, re.S)
        self.assertIsNotNone(m, "controller_enable not found in main.c")
        body = m.group(1)
        ready = re.search(r"NVME_REG\s*\(\s*REG_CSTS\s*\)\s*=", body)
        self.assertIsNotNone(ready, "CSTS.RDY write not found")
        for reg in ("REG_SQ0TDBL", "REG_CQ0HDBL",
                    "REG_SQ1TDBL", "REG_CQ1HDBL"):
            m_reg = re.search(
                rf"NVME_REG\s*\(\s*{reg}\s*\)\s*=\s*0\s*;", body)
            self.assertIsNotNone(
                m_reg, f"controller_enable does not clear {reg}")
            self.assertLess(
                m_reg.start(), ready.start(),
                f"{reg} must be cleared before CSTS.RDY")


if __name__ == "__main__":
    unittest.main()
