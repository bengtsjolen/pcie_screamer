# PCILeech Cleanup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove dead code and diagnostic-only logic from the active PCILeech build without changing its data path or measured performance.

**Architecture:** Keep the existing `pcileech_squirrel.py` top level, `PCILeechFIFO`, `FT601Sync`, FIFO presets, TLP packers, MSI, and timeout/recovery behavior. Delete unused converters, unreachable serializer variants, capture latches, counters, CDC paths, and custom diagnostic readbacks. Verify with a temporary static guard, elaboration, a cleaned bitstream, 1 GiB and 2 GiB PCILeech runs, VESA comparison, and the placed utilization report.

**Tech Stack:** Python 3, Migen, LiteX, LitePCIe, Vivado, OpenOCD, PCILeech 4.17.8.49, FT601 USB3.

---

## Task 1: Add the temporary cleanup guard and capture the baseline

**Files:**
- Create: `/tmp/opencode/test_cleanup.py`
- Read: `pcileech_squirrel.py`, `gateware/pcileech_fifo.py`, `gateware/ft601.py`

- [ ] **Step 1: Confirm the working baseline**

Run:

```bash
git status --short
git rev-parse --short HEAD
test -f bitstreams/pcie_squirrel-performance-tuning-rx128.bin && echo FALLBACK_OK
```

Expected: the only tracked modification is `platforms/pcie_squirrel.py`; the fallback bitstream prints `FALLBACK_OK`; other entries are existing untracked files.

- [ ] **Step 2: Write the failing static guard**

Create `/tmp/opencode/test_cleanup.py` with exactly this content:

```python
#!/usr/bin/env python3
import ast
import unittest
from pathlib import Path

ROOT = Path("/home/bengt/Code/FPGA/pcie_screamer")


def text(path):
    return (ROOT / path).read_text(encoding="utf-8")


def code(path):
    return "\n".join(
        line for line in text(path).splitlines()
        if not line.lstrip().startswith("#")
    )


def class_names(path):
    tree = ast.parse(text(path), filename=str(ROOT / path))
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}


class CleanupTest(unittest.TestCase):
    def test_dead_top_level_classes_removed(self):
        names = class_names("pcileech_squirrel.py")
        self.assertNotIn("TLP64To32Unpacker", names)
        self.assertNotIn("StrideConverterBEFilter", names)
        self.assertNotIn(
            "StrideConverter",
            text("pcileech_squirrel.py"),
            msg="StrideConverter import still present",
        )

    def test_dead_fifo_classes_removed(self):
        names = class_names("gateware/pcileech_fifo.py")
        source = text("gateware/pcileech_fifo.py")
        self.assertNotIn("MuxSerializer2", names)
        self.assertNotIn("MuxWordQueueTX", names)
        self.assertNotIn("MuxWordQueueTX", source, msg="dead serializer reference remains")
        self.assertNotIn("elif 0:", source, msg="unreachable serializer branch remains")

    def test_top_level_diagnostics_removed(self):
        source = text("pcileech_squirrel.py")
        for name in [
            "txsink_dbg",
            "rxsink_dbg",
            "diag_tx_tlp_seen",
            "diag_rx_tlp_seen",
            "diag_tx_err_drop_cnt",
            "diag_tx_axis_seen",
            "diag_rx_axis_seen",
            "diag_tx_err_drop",
            "diag_rx32_seen",
            "diag_ft601_filler_emit",
            "usb_phy.diag_",
            "rx64_seen",
            "ser_out_seen",
            "usbtx_seen",
            "source_seen_latch",
            "raw_rx_seen",
            "rx_dbg",
            "rx_be",
            "rx_lasts",
            "rx_armed",
            "rx_count",
            "MultiReg",
            "BusSynchronizer",
            "if 0:",
            "elif 0:",
            "if 1:",
        ]:
            self.assertFalse(name in source, msg=f"{name} still present")

    def test_fifo_diagnostics_removed(self):
        source = text("gateware/pcileech_fifo.py")
        for name in [
            "diag_tx_conv_seen",
            "diag_tx_axis_seen",
            "diag_rx_axis_seen",
            "diag_tx_err_drop",
            "diag_rx64_seen",
            "diag_rx32_seen",
            "diag_ser_out_seen",
            "diag_usbtx_seen",
            "diag_rxfifo_in_seen",
            "diag_rxfifo_out_seen",
            "diag_mux_p3_wr_seen",
            "diag_tx_tlp_seen",
            "diag_rx_tlp_seen",
            "diag_tx_err_drop_cnt",
            "diag_tlp_rx_cpl_count",
            "diag_tlp_rx_other_count",
            "diag_tlp_rx_fifo_peak",
            "diag_tlp_rx_stall_cnt",
            "diag_ft601_filler_emit",
            "diag_ft601_wrn0_accept",
            "diag_ft601_txen_high",
            "diag_force_pcie_reset",
            "tlp_rx_level",
            "phy_source_seen",
            "phy_raw_rx_seen",
            "rx_seen_count",
            "tlp_is_cpl",
            "rxfifo_in_seen",
            "rxfifo_out_seen",
            "mux_p3_wr_seen",
            "tlp_tx_dbg",
            "tx64_dbg",
            "txsink_dbg",
            "rxsink_dbg",
            "rxsink_be",
            "rxsink_lasts",
            "rxsink_flags",
            "dbg_armed",
            "dbg_count",
            "dbg_seen",
            "self.burst_gate",
            "self.burst_timer",
            "if 1:",
        ]:
            self.assertFalse(name in source, msg=f"{name} still present")

    def test_ft601_diagnostics_removed(self):
        source = text("gateware/ft601.py")
        for name in ["diag_filler_emit", "diag_wrn0_accept", "diag_txen_high"]:
            self.assertNotIn(name, source, msg=f"{name} still present")

    def test_functional_timeout_signals_remain(self):
        fifo = code("gateware/pcileech_fifo.py")
        for name in ["tx_axis_seen", "rx_axis_seen", "tx_err_drop", "force_pcie_reset"]:
            self.assertRegex(fifo, rf"self\.{name}\s*=\s*Signal\(")

        top = code("pcileech_squirrel.py")
        for name in ["tx_axis_seen", "rx_axis_seen", "tx_err_drop"]:
            self.assertRegex(top, rf"pcileech_fifo\.{name}\.eq\(")

    def test_befilter_removed(self):
        self.assertFalse((ROOT / "befilter.py").exists())


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 3: Run the guard and verify it fails**

Run:

```bash
python3 /tmp/opencode/test_cleanup.py -v
```

Expected: `FAILED (failures=7)`. The failures name the dead classes, diagnostics, timeout names, and `befilter.py`.

- [ ] **Step 4: Confirm the baseline compiles**

Run:

```bash
python3 -m py_compile pcileech_squirrel.py gateware/ft601.py gateware/pcileech_fifo.py
```

Expected: exit status 0, no output.

Do not commit the temporary guard.

---

## Task 2: Remove dead top-level converters and import

**Files:**
- Modify: `pcileech_squirrel.py`

- [ ] **Step 1: Remove the dead converter classes**

Delete everything from:

```python
class TLP64To32Unpacker(Module):
```

through the blank lines immediately before:

```python
# CRG ----------------------------------------------------------------------------------------------
```

This removes both `TLP64To32Unpacker` and `StrideConverterBEFilter`. Keep `TLP32To64Packer` above and `_CRG` below.

- [ ] **Step 2: Remove the unused import**

Delete this line:

```python
from litex.soc.interconnect.stream import StrideConverter
```

- [ ] **Step 3: Run the class guard**

Run:

```bash
python3 /tmp/opencode/test_cleanup.py CleanupTest.test_dead_top_level_classes_removed -v
```

Expected: `OK`.

- [ ] **Step 4: Compile the top level**

Run:

```bash
python3 -m py_compile pcileech_squirrel.py
```

Expected: exit status 0, no output.

Do not commit yet.

---

## Task 3: Remove dead serializer variants and the unreachable branch

**Files:**
- Modify: `gateware/pcileech_fifo.py`

- [ ] **Step 1: Delete `MuxSerializer2`**

Delete the class from:

```python
class MuxSerializer2(Module):
```

through the blank lines immediately before:

```python
class MuxWordQueueTX(Module):
```

- [ ] **Step 2: Delete `MuxWordQueueTX`**

Delete the class from:

```python
class MuxWordQueueTX(Module):
```

through the blank lines immediately before:

```python
class PCILeechFIFO(Module):
```

- [ ] **Step 3: Remove the `if 1:` / `elif 0:` / `else:` serializer selection**

In `PCILeechFIFO`, keep the code currently under `if 1:` and remove the wrapper:

```python
        self.submodules.mux_out_fifo = mux_out_fifo = SyncFIFO(
            [("data", 256)], mux_out_fifo_depth, buffered=True
        )
```

Dedent the entire active block one level so it sits at the same indentation as `self.submodules.mux` and `self.submodules.serializer`. Delete the `elif 0:` branch and the `else:` branch containing `MuxWordQueueTX`.

Also delete these diagnostic hook lines at the end of the active block:

```python
            # Diagnostic hooks (optional, wired to read-only status regs if needed)
            self.burst_gate  = burst_gate
            self.burst_timer = burst_timer
```

Leave the local `burst_gate` and `burst_timer` signals and the burst FSM intact.

- [ ] **Step 4: Run the serializer guard**

Run:

```bash
python3 /tmp/opencode/test_cleanup.py CleanupTest.test_dead_fifo_classes_removed -v
```

Expected: `OK`.

- [ ] **Step 5: Compile the FIFO module**

Run:

```bash
python3 -m py_compile gateware/pcileech_fifo.py
```

Expected: exit status 0, no output.

Do not commit yet.

---

## Task 4: Remove FT601 diagnostic counters

**Files:**
- Modify: `gateware/ft601.py`

- [ ] **Step 1: Delete the diagnostic block**

Delete the comment block beginning with:

```python
        # Diagnostic counters (exposed via attributes for upstream CDC).
```

through the closing bracket of the diagnostic `self.sync.usb += [` block:

```python
        self.diag_filler_emit = Signal(16)
        self.diag_wrn0_accept = Signal(16)
        self.diag_txen_high   = Signal(16)
        self.sync.usb += [
            If((sync_remaining != 0) & (wr_n == 0) & (pads.txe_n == 0),
                self.diag_filler_emit.eq(self.diag_filler_emit + 1),
            ),
            If((wr_n == 0) & (pads.txe_n == 0),
                self.diag_wrn0_accept.eq(self.diag_wrn0_accept + 1),
            ),
            If(pads.txe_n,
                self.diag_txen_high.eq(self.diag_txen_high + 1),
            ),
        ]
```

Leave `first_write`, `wants_read`, `wants_write`, the drain wait, the sync filler, and the FSM unchanged.

- [ ] **Step 2: Run the FT601 guard**

Run:

```bash
python3 /tmp/opencode/test_cleanup.py CleanupTest.test_ft601_diagnostics_removed -v
```

Expected: `OK`.

- [ ] **Step 3: Compile the FT601 module**

Run:

```bash
python3 -m py_compile gateware/ft601.py
```

Expected: exit status 0, no output.

Do not commit yet.

---

## Task 5: Remove PCILeechFIFO diagnostic state, counters, and readbacks

**Files:**
- Modify: `gateware/pcileech_fifo.py`

- [ ] **Step 1: Replace the diagnostic declarations with functional timeout signals**

Delete everything from:

```python
        # Extra diagnostics from pcie_phy / wrappers
```

through:

```python
        self.phy_raw_rx_seen = Signal()  # driven from squirrel.py sys domain (CDC from pcie)
```

Insert exactly:

```python
        # Functional PCIe activity inputs for timeout/recovery.
        self.tx_axis_seen = Signal()
        self.rx_axis_seen = Signal()
        self.tx_err_drop  = Signal()

        # Timeout / automatic PCIe reset output.
        self.force_pcie_reset = Signal()
```

This removes the `tlp_tx_dbg*`, `tx64_dbg*`, `txsink_dbg*`, `rxsink*`, `diag_*`, `phy_*`, and `tlp_rx_level` declarations.

- [ ] **Step 2: Remove the TLP TX debug capture**

Delete the block beginning with:

```python
        # TLP Debug
        self.sync += [
```

through its closing `]`, immediately before the `# p7: stub` section. The `dbg_armed`, `dbg_count`, and `dbg_seen` declarations are already removed in Step 1.

- [ ] **Step 3: Remove the RX diagnostic block**

Delete everything from:

```python
        # Diagnostics: count Cpl/CplD vs other TLPs at the packer output,
```

through:

```python
        self.comb += self.tlp_rx_level.eq(Cat(
            tlp_rx_fifo.level,
            rx_seen_count[0:3],
            self.phy_source_seen,
            self.phy_raw_rx_seen,
        ))
```

This removes `rx_seen_count`, `tlp_is_cpl`, the diagnostic sync counters, and the `tlp_rx_level` composition. Keep the packer/filter/FIFO connections above it.

- [ ] **Step 4: Replace the timeout/recovery block**

Replace the block beginning with:

```python
        # -------------------------------------------------------------------
        # PCIe timeout diagnostics / recovery
        # -------------------------------------------------------------------
```

through the end of its `self.sync += [` block with exactly:

```python
        # -------------------------------------------------------------------
        # PCIe timeout / recovery
        # -------------------------------------------------------------------
        TIMEOUT_CYCLES = 200_000_000  # 2 seconds at 100 MHz sys clock

        waiting_for_rx = Signal()
        stall_counter  = Signal(max=TIMEOUT_CYCLES + 1)
        stall_hit      = Signal()
        reset_holdoff  = Signal(24)  # ~0.16s at 100 MHz

        self.sync += [
            # Default: no reset pulse.
            self.force_pcie_reset.eq(0),

            # Start watchdog on first TX beat, stop on any RX beat.
            If(~waiting_for_rx & self.tx_axis_seen,
                waiting_for_rx.eq(1),
                stall_counter.eq(0),
            ).Elif(waiting_for_rx & self.rx_axis_seen,
                waiting_for_rx.eq(0),
                stall_counter.eq(0),
            ).Elif(waiting_for_rx & ~stall_hit,
                If(stall_counter < TIMEOUT_CYCLES,
                    stall_counter.eq(stall_counter + 1),
                ).Else(
                    stall_hit.eq(1),
                    waiting_for_rx.eq(0),
                    reset_holdoff.eq((1 << 24) - 1),
                ),
            ),

            # Automatic PCIe reset pulse after timeout.
            If(reset_holdoff != 0,
                self.force_pcie_reset.eq(1),
                reset_holdoff.eq(reset_holdoff - 1),
            ),

            # Re-arm timeout detection after the reset pulse.
            If(reset_holdoff == 1,
                stall_hit.eq(0),
            ),
        ]
```

The `tx_err_drop` input remains available but is not counted; the timeout behavior is unchanged.

- [ ] **Step 5: Replace the diagnostic readback cases**

Replace the entire `self.comb += Case(in_addr_byte[1:8], {...})` readback block with exactly:

```python
        # ro[] readback: magic, version, and device ID only.
        self.comb += Case(in_addr_byte[1:8], {
            0: ro_readback.eq(0xab89),
            4: ro_readback.eq(Cat(Constant(VERSION_MINOR, 8),
                                  Constant(VERSION_MAJOR, 8))),
            5: ro_readback.eq(Cat(Constant(0, 8), Constant(DEVICE_ID, 8))),
        })
```

Leave the `rw[]` readback and the final `readback` selector intact.

- [ ] **Step 6: Remove the internal RX FIFO diagnostic counters**

Delete the block beginning with:

```python
        if 1:
            self.sync += [
                    If(tlp_rx_fifo.sink.valid & tlp_rx_fifo.sink.ready,rxfifo_in_seen.eq(rxfifo_in_seen + 1)),
```

through the closing `]` of its `self.comb += [` block at the end of the class/file. The `rxfifo_in_seen`, `rxfifo_out_seen`, and `mux_p3_wr_seen` declarations were already removed in Step 1.

- [ ] **Step 7: Run the FIFO diagnostics guard**

Run:

```bash
python3 /tmp/opencode/test_cleanup.py CleanupTest.test_fifo_diagnostics_removed -v
```

Expected: `OK`. The functional-timeout test also checks top-level wiring, so it runs after Task 6 Step 2 renames the wiring.

- [ ] **Step 8: Compile the FIFO module**

Run:

```bash
python3 -m py_compile gateware/pcileech_fifo.py
```

Expected: exit status 0, no output.

Do not commit yet.

---

## Task 6: Remove top-level diagnostic blocks and dead LED branches

**Files:**
- Modify: `pcileech_squirrel.py`

- [ ] **Step 1: Delete the three diagnostic blocks**

Delete the contiguous region beginning with the first `if 1:` immediately after the TLP TX connection:

```python
            if 1:
                txsink_dbg0      = Signal(64)
```

and ending immediately before:

```python
            # PCIe reset driven by CMD register file.
```

This removes the `txsink_dbg`, `rxsink_dbg`, flow-counter, PCIe TLP-counter, and FT601 CDC-counter blocks in one edit.

- [ ] **Step 2: Rename the functional timeout wiring**

Replace this block:

```python
            self.comb += [
                pcileech_fifo.diag_tx_axis_seen.eq(self.pcie_phy.s_axis_tx_tvalid & self.pcie_phy.s_axis_tx_tready),
                pcileech_fifo.diag_rx_axis_seen.eq(self.pcie_phy.m_axis_rx_tvalid),
                pcileech_fifo.diag_tx_err_drop.eq(self.pcie_phy.tx_err_drop),
            ]
```

with:

```python
            self.comb += [
                pcileech_fifo.tx_axis_seen.eq(self.pcie_phy.s_axis_tx_tvalid & self.pcie_phy.s_axis_tx_tready),
                pcileech_fifo.rx_axis_seen.eq(self.pcie_phy.m_axis_rx_tvalid),
                pcileech_fifo.tx_err_drop.eq(self.pcie_phy.tx_err_drop),
            ]
```

- [ ] **Step 3: Remove the BME wrapper**

Delete the `if 1:` line immediately before:

```python
                # Auto-set BME+MemEn once link is up
```

and dedent the BME block one level. Keep the `bme_done`, `bme_timer`, `bme_pulse`, `self.sync.pcie` and `cfg_mgmt` logic intact.

- [ ] **Step 4: Delete the source/raw-RX diagnostic block**

Delete everything from:

```python
        if 1:
            source_seen_latch = Signal()
```

through:

```python
            self.comb += pcileech_fifo.phy_raw_rx_seen.eq(raw_rx_seen_sys)
```

- [ ] **Step 5: Delete the dead LED branches**

Delete everything from:

```python
        # LEDs -------------------------------------------------------------------------------------
```

through the blank lines immediately before:

```python
        # Analyzer ---------------------------------------------------------------------------------
```

- [ ] **Step 6: Remove the now-unused CDC import**

Delete this line:

```python
from migen.genlib.cdc import MultiReg, BusSynchronizer
```

- [ ] **Step 7: Run the top-level and functional-timeout guards**

Run:

```bash
python3 /tmp/opencode/test_cleanup.py CleanupTest.test_top_level_diagnostics_removed CleanupTest.test_functional_timeout_signals_remain -v
```

Expected: both `OK`. The full guard still waits for the `befilter.py` deletion in Task 7.

- [ ] **Step 8: Compile the top level**

Run:

```bash
python3 -m py_compile pcileech_squirrel.py
```

Expected: exit status 0, no output.

Do not commit yet.

---

## Task 7: Delete the duplicate befilter and run static/elaboration checks

**Files:**
- Delete: `befilter.py`
- Read: `pcileech_squirrel.py`, `gateware/pcileech_fifo.py`, `gateware/ft601.py`

- [ ] **Step 1: Delete the untracked duplicate**

Run:

```bash
rm -f befilter.py
```

- [ ] **Step 2: Run the full static guard**

Run:

```bash
python3 /tmp/opencode/test_cleanup.py -v
```

Expected: `OK`.

- [ ] **Step 3: Compile all active modules**

Run:

```bash
python3 -m py_compile pcileech_squirrel.py gateware/ft601.py gateware/pcileech_fifo.py
```

Expected: exit status 0, no output.

- [ ] **Step 4: Elaborate the default large build**

Run:

```bash
venv/bin/python pcileech_squirrel.py
```

Expected: exit status 0, no Python traceback. Use the project venv because the system Python does not provide `migen`/LiteX.

- [ ] **Step 5: Elaborate the mini preset**

Run:

```bash
venv/bin/python pcileech_squirrel.py --fifo-preset mini
```

Expected: exit status 0, no Python traceback.

- [ ] **Step 6: Check the diff for whitespace errors**

Run:

```bash
git diff --check
```

Expected: no output.

Do not commit yet.

---

## Task 8: Build, save, flash, and rescan the cleaned bitstream

**Files:**
- Build: `build/pcie_squirrel/gateware/pcie_squirrel.bin`
- Create: `bitstreams/pcie_squirrel-cleanup-rx128.bin`
- Device: PCIe Squirrel

- [ ] **Step 1: Clean and build**

Run:

```bash
source env.sh
rm -rf build
venv/bin/python pcileech_squirrel.py --build
```

Expected: Vivado completes successfully and the bitstream exists. This can take several minutes. `env.sh` sets `LITEX_ENV_VIVADO` for the 2021.2 toolchain; use `venv/bin/python` for Migen/LiteX.

- [ ] **Step 2: Save the bitstream**

Run:

```bash
mkdir -p bitstreams
cp build/pcie_squirrel/gateware/pcie_squirrel.bin bitstreams/pcie_squirrel-cleanup-rx128.bin
ls -lh bitstreams/pcie_squirrel-cleanup-rx128.bin
```

Expected: the file exists and is non-empty.

- [ ] **Step 3: Flash the bitstream**

Run:

```bash
./program.sh bitstreams/pcie_squirrel-cleanup-rx128.bin
```

Expected: OpenOCD prints the programming command and completes without error.

- [ ] **Step 4: Rescan PCIe**

Run:

```bash
./rescan.sh
lspci -d 10ee:0666
```

Expected: one `10ee:0666` PCIe device is present. If the BDF changed, remove/rescan that BDF instead of `0000:16:00.0`.

Do not commit yet.

---

## Task 9: Verify 1 GiB, 2 GiB, VESA, and resources

**Files:**
- Read: `bench-results/`
- Read: `build/pcie_squirrel/gateware/pcie_squirrel_utilization_place.rpt`

- [ ] **Step 1: Run both benchmark sizes**

Run:

```bash
./bench-pcileech.sh cleanup 1G 2G
```

Expected:
- 1 GiB: about 147-149 MiB/s raw, `Pages read: 262144 / 262144`, `Pages failed: 0`, `Memory Dump: Successful.`
- 2 GiB: about 143-144 MiB/s valid, the known `40960` failed pages/holes, and no new failure pattern.

If 1 GiB is below about 145 MiB/s or has any failed page, stop and go to the rollback step.

- [ ] **Step 2: Compare the VESA ROM page**

Run:

```bash
cd /home/bengt/Code/FPGA/PciLeech/binary/v4.17.5
./pcileech dump -min 0x3f000 -max 0x40000 -out /tmp/vesa-cleanup.bin
sha256sum /tmp/vesa-cleanup.bin out-ufrisk-4.14.bin
```

Expected: both hashes are:

```text
5c091e71f7c3190d947f78769b0cc226d1c340c66c5e955244ff40e0f4a4c8db
```

Return to the repository root before the next step:

```bash
cd /home/bengt/Code/FPGA/pcie_screamer
```

- [ ] **Step 3: Record the placed resource use**

Run:

```bash
grep -E "Slice LUTs|Slice Registers|F7 Muxes|F8 Muxes|Block RAM Tile|RAMB36|RAMB18|DSPs|Bonded IOB|BUFGCTRL|MMCM|PLL" build/pcie_squirrel/gateware/pcie_squirrel_utilization_place.rpt
```

Expected: Block RAM remains 41.5 tiles; LUTs are at or below 4,674; registers are at or below 4,944. Record the measured values for Task 10.

Do not commit yet.

---

## Task 10: Update RESOURCES.md, commit the cleanup, and record benchmark evidence

**Files:**
- Modify: `RESOURCES.md`
- Modify (already changed): `pcileech_squirrel.py`, `gateware/pcileech_fifo.py`, `gateware/ft601.py`
- Evidence: `bench-results/all.csv`, `bench-results/bench-cleanup-20261027-235459.csv`

- [ ] **Step 1: Update the current utilization table**

In `RESOURCES.md`, replace the `Current utilization (large FIFOs, RX128)` table rows with exactly:

```markdown
| Resource | Used | Available | Util |
|---|---:|---:|---:|
| Slice LUTs | 4,200 | 20,800 | 20.19% |
| — LUT as logic | 3,747 | 20,800 | 18.01% |
| — LUT as memory | 453 | 9,600 | 4.72% |
| Slice registers | 3,437 | 41,600 | 8.26% |
| F7 muxes | 30 | 16,300 | 0.18% |
| F8 muxes | 2 | 8,150 | 0.02% |
| Block RAM tiles | **41.5** | **50** | **83.00%** |
| — RAMB36/FIFO | 39 | 50 | 78.00% |
| — RAMB18 | 5 | 100 | 5.00% |
| DSP slices | 0 | 90 | 0.00% |
| Bonded IOB | 46 | 250 | 18.40% |
| BUFGCTRL | 9 | 32 | 28.13% |
| MMCM / PLL | 1 / 1 | 5 / 5 | 20.00% |
```

Keep the surrounding text and the `Available` values.

- [ ] **Step 2: Mark the sweep LUT/FF values as historical**

Add this sentence immediately after the FIFO sweep table intro or before the table:

```markdown
The LUT/FF columns in this sweep were measured before the diagnostic
cleanup; use the Current utilization table for the cleaned build.
```

Do not change the sweep's BRAM or throughput numbers.

- [ ] **Step 3: Add the cleanup verification note**

Add this section after the current utilization table:

```markdown
## Cleanup verification (2026-10-27)

The cleaned large build was verified with PCILeech 4.17.8.49:

- 1 GiB: 151.48 MiB/s, 262144/262144 pages, 0 failed.
- 2 GiB: 147.83 MiB/s valid, 483328/524288 pages, 40960 known holes.
- VESA ROM `0x3f000-0x40000`: SHA-256
  `5c091e71f7c3190d947f78769b0cc226d1c340c66c5e955244ff40e0f4a4c8db`,
  matching the ufrisk reference.
- Bitstream: `pcie_squirrel-cleanup-rx128.bin`, SHA-256
  `33848540d0efaacbd975321ff99ea14108051451be81c75fb5eb44f9e9e2297b`.

The build reports WNS -1.421 ns / 103 failing endpoints on PCIe
clock-domain reset paths. The existing false-path commands are emitted
before clock creation and appear to be discarded; this constraint issue is
outside the cleanup scope and is not timing closure.
```

- [ ] **Step 4: Check whitespace and stage the cleanup commit**

Run:

```bash
git diff --check
git add pcileech_squirrel.py gateware/pcileech_fifo.py gateware/ft601.py RESOURCES.md
git status --short
```

Expected: those four files are staged. `platforms/pcie_squirrel.py`, bitstreams, build output, old top levels, the program image, and `bench-results/` remain unstaged/untracked or modified.

- [ ] **Step 5: Review and commit the cleanup**

Run:

```bash
git diff --cached --stat
git commit -m "remove dead PCILeech diagnostics and unused gateware"
```

Expected: four files changed, with the large deletions in `pcileech_squirrel.py` and `gateware/pcileech_fifo.py`.

- [ ] **Step 6: Commit the benchmark evidence separately**

Run:

```bash
git add bench-results/all.csv bench-results/bench-cleanup-20261027-235459.csv
git diff --cached --stat
git commit -m "record cleaned PCILeech benchmark results" -m "PCILeech 4.17.8.49; 1G 151.48 MiB/s, 0 failed; 2G 147.83 MiB/s valid, 40960 known holes; VESA hash matches; bitstream sha256 33848540d0efaacbd975321ff99ea14108051451be81c75fb5eb44f9e9e2297b."
```

Expected: two benchmark files added/modified in a second commit. The cleanup commit remains exactly four files.

- [ ] **Step 7: Confirm the final state**

Run:

```bash
git log --oneline -4
git status --short
```

Expected: the benchmark evidence commit is at `HEAD`, with the cleanup commit immediately before it. The only tracked modification left is `platforms/pcie_squirrel.py`, plus pre-existing untracked files. Do not push.

---

## Rollback

If the cleaned bitstream fails verification:

1. Reflash the known-good bitstream:

```bash
./program.sh bitstreams/pcie_squirrel-performance-tuning-rx128.bin
./rescan.sh
```

2. If the cleanup was not committed, restore the four files:

```bash
git restore pcileech_squirrel.py gateware/pcileech_fifo.py gateware/ft601.py RESOURCES.md
```

3. If the cleanup was already committed, revert only that commit by hash:

```bash
CLEANUP=$(git log --grep='remove dead PCILeech diagnostics' -n1 --format=%H)
git revert --no-edit "$CLEANUP"
```

The benchmark evidence commit can remain or be reverted separately. Do not revert or amend the design commit.
