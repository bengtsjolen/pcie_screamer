import os
import re
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MAIN_C = os.path.join(REPO, "software", "soc_nvme", "main.c")


class TestNvmeCapGuard(unittest.TestCase):
    def setUp(self):
        with open(MAIN_C, encoding="utf-8") as f:
            self.src = f.read()

    def _function(self, name):
        m = re.search(
            rf"(?:^|\n)(?:static\s+)?[A-Za-z_][A-Za-z0-9_ ]*\s+{name}\s*\([^)]*\)\s*\{{"
            r"(.*?)\n\}", self.src, re.S)
        self.assertIsNotNone(m, f"{name} not found in main.c")
        return m.group(1)

    def test_guard_restores_cap_and_vs(self):
        body = self._function("restore_nvme_id_regs")
        for reg in ("REG_CAP_LO", "REG_CAP_HI", "REG_VS"):
            self.assertRegex(
                body,
                rf"NVME_REG\s*\(\s*{reg}\s*\)\s*=\s*NVME_ID_",
                f"restore_nvme_id_regs does not restore {reg}")
        self.assertIn("cap_repair_count++", body)
        self.assertIn("cap_bad_lo", body)

    def test_main_loop_checks_guard_before_reading_cc(self):
        main_body = self._function("main")
        self.assertIn("restore_nvme_id_regs();", main_body)
        loop = main_body[main_body.index("for (;;)"):]
        call = loop.index("restore_nvme_id_regs();")
        cc = loop.index("NVME_REG(REG_CC)")
        self.assertLess(call, cc)


    def test_guard_probes_second_read_and_readback(self):
        body = self._function("restore_nvme_id_regs")
        self.assertIn("cap_bad_lo |= 0x80000000u", body)
        self.assertIn("cap_bad_lo |= 0x40000000u", body)
        # Second read happens before any repair write; readback after writes.
        first_write = body.index("NVME_REG(REG_CAP_LO) = NVME_ID_CAP_LO;")
        self.assertLess(body.index("0x80000000u"), first_write)
        self.assertLess(first_write, body.index("0x40000000u"))

    def test_debug_registers_expose_repair_count_and_bad_cap(self):
        body = self._function("reg_get")
        self.assertIn("if (word == 29)", body)
        self.assertIn("cap_repair_count", body)
        self.assertIn("if (word == 30)", body)
        self.assertIn("if (word == 31)", body)
        self.assertIn("cap_bad_lo", body)


if __name__ == "__main__":
    unittest.main()
