# FT601 reload opcode + console/profiling #ifdefs — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add `FT_OP_RELOAD = 10` so the host can IPROG-reload the gateware over FT601 (standalone `--reload` CLI and `DiskServer.reload()`), and `#ifdef` out the serial console + profiling to reclaim flash so the shipped bios stays ≤ 8192 bytes.

**Architecture:** The 4-word FT601 header (magic `0x314D564E`, opcode, a, b) gains opcode 10; firmware `ft_poll()` dispatches it to the existing `fpga_reload()` (ICAP IPROG). The server sends the frame fire-and-forget (no REPLY — IPROG kills the CPU): while the serve thread runs it sets an Event the device-owning serve loop services between transfers; otherwise it sends inline (open→write→close). Two independent firmware macros `NVME_CONSOLE` and `NVME_PROFILING`, both off by default, gate the UART console and the profiling code.

**Tech Stack:** Python 3 (server `software/nvme_ft601_server.py`, tests `test/test_nvme_ft601_proto.py`); C (firmware `software/soc_nvme/main.c`); LiteX/Vivado 2021.2 bitstream build; Amaranth gateware suite.

**Spec:** `docs/superpowers/specs/2026-12-11-ft601-reload-opcode-design.md` (approved 2026-12-11). Read it before each task.

## Global Constraints

- `bios.bin` must end ≤ **8192 bytes** (2048 words = 2 RAMB36). +1 byte re-triggers `DRC UTLZ-1`. **Only the final build (Task 6) checks size** — intermediate firmware compiles may temporarily exceed it (opcode lands before/after the reclaim); do not treat an intermediate `stat` >8192 as a failure.
- The serve loop must **never block on a REPLY** that can never arrive (IPROG resets the CPU).
- The **ICAP reload must survive with `NVME_CONSOLE` undefined** — only `fpga_reload`'s `uart_puts` and the UART `r` handler are console-gated; the ICAP sequence is not.
- Do **not** touch the `build_prof_log` idbuf layout (contract with `software/nvme_fpga_stat.py`) or functional NVMe strings (NQN `nqn.2016-06.io.pcie-screamer:nvme-rom`, serial `SQRL0001`, model, version `0.1`).
- Do **not** change `STREAM_FIFO`, gateware, or the robust-fix gap-timeout work. **Build only — never flash.**
- Firmware build has `-Wall` but **no `-Werror`**; leftover unused-static warnings won't fail it, but keep it clean.
- The working tree already has uncommitted, verified robust-fix + firmware-trim changes. Commit steps below are **file-scoped** (`git add <task files>` only) so they don't sweep in unrelated dirt.
- Build cmd: `export LITEX_ENV_VIVADO=/opt/Xilinx/Vivado/2021.2/ && venv/bin/python soc_nvme_tunnel.py --build` (or `--elaborate` for fast Verilog-only). Force bios recompile: `rm -f build/soc_nvme_tunnel/software/bios/{main.o,crt0.o,bios.elf,bios.bin}` (Make does not track CFLAGS/macro changes). Size: `stat -c%s build/soc_nvme_tunnel/software/bios/bios.bin`.
- Tests: proto `venv/bin/python test/test_nvme_ft601_proto.py` (fast); gateware `venv/bin/python test/test_ft601_tunnel.py` (~136 s).

## Review Focus

Failure modes the spec implies that no single task's happy-path test covers; each is pinned to the owning task:

1. **Reload requested while the serve loop is blocked in a USB read** → the frame must be sent when the loop next checks the flag (after the read returns/times out), not dropped. Pinned by Task 2 `test_serve_sends_reload_when_flag_set`.
2. **`NVME_CONSOLE` off must not compile out the ICAP reload** → reload survives console-off. Pinned by Task 4 build check that `fpga_reload`'s ICAP writes remain with console off.
3. **`send_reload` when the FT601 is absent** → raises `Ft601Missing` cleanly (a clear error, not a hang or confusing crash). Pinned by Task 1 `test_send_reload_missing_device_raises`.
4. **A stale reload request firing on a later `start()`** → `start()` clears the Event. Pinned by Task 2 `test_start_clears_stale_reload_request`.
5. **`NVME_PROFILING` off → `build_prof_log` absent** → bios still builds and the NVMe Identify path is unaffected (no PROF block is expected by the stat tool when profiling is off; that is intended). Pinned by Task 4 build check (compiles with profiling off).

---

### Task 1: Server wire primitive — `OP_RELOAD`, `pack_reload()`, `send_reload()`

**Files:**
- Modify: `software/nvme_ft601_server.py` — add `OP_RELOAD = 10` next to the other `OP_*` (~L131); add `pack_reload()` near `pack_hello` (~L267); add module-level `send_reload(lib)` near `open_ft601`.
- Test: `test/test_nvme_ft601_proto.py` — add to the `TestFt601Protocol` class (or a new `ReloadTests(unittest.TestCase)`).

**Interfaces:**
- Consumes: existing `MAGIC`, `OP_*`, `HEADER = struct.Struct("<IIII")`, `swap_words(blob)`, `open_ft601(lib, wait=...)`, `Ft601Missing`.
- Produces: `OP_RELOAD = 10`; `pack_reload() -> bytes` (returns `HEADER.pack(MAGIC, OP_RELOAD, 0, 0)`); `send_reload(lib) -> None` (opens, writes `swap_words(pack_reload())`, closes in `finally`; never waits for a REPLY). Task 2 and Task 3 rely on these exact names.

- [ ] **Step 1: Write the failing tests**

```python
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
```

Add a tiny recording device next to `_QuietDevice` (records writes + close):

```python
class _ReloadDevice:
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
```

Import `OP_RELOAD`, `pack_reload`, `send_reload` in the test's `from nvme_ft601_server import (...)` block.

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv/bin/python test/test_nvme_ft601_proto.py ReloadTests -v`
Expected: FAIL/ERROR — `cannot import name 'OP_RELOAD'` (or `pack_reload`/`send_reload` undefined).

- [ ] **Step 3: Implement in `software/nvme_ft601_server.py`**

- `OP_RELOAD = 10` immediately after `OP_REG = 9`.
- `def pack_reload(): return HEADER.pack(MAGIC, OP_RELOAD, 0, 0)` (model on `pack_hello`).
- `def send_reload(lib):` — `dev = open_ft601(lib, wait=False)`; `try: dev.write(swap_words(pack_reload()))` `finally: dev.close()`. Fire-and-forget; do **not** read a REPLY.

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python test/test_nvme_ft601_proto.py ReloadTests -v`
Expected: PASS (3 tests).

- [ ] **Step 5: Commit**

```bash
git add software/nvme_ft601_server.py test/test_nvme_ft601_proto.py
git commit -m "nvme-ft601: add OP_RELOAD wire frame and one-shot send_reload helper"
```

---

### Task 2: `serve()` reload param + `DiskServer.reload()` (flag while running, inline while not)

**Files:**
- Modify: `software/nvme_ft601_server.py` — `serve()` signature (~L2605) + its `while True` loop (reload check right after the `_stopped(stop)` check ~L2643); `DiskServer.__init__` (~L2889), `start()`, `_run()`, and a new `reload()` method.
- Test: `test/test_nvme_ft601_proto.py`.

**Interfaces:**
- Consumes: `OP_RELOAD`, `pack_reload()`, `send_reload(lib)` (Task 1); `DiskServer.running`, `_stop`, `_ready`, `_lock`, `_thread`, `_dev`, `_lib`.
- Produces: `serve(..., reload=None)`; `DiskServer.reload()` (no args). Task 3's CLI does **not** use these (it calls `send_reload` directly), but the method name `reload` is what the user will call.

- [ ] **Step 1: Write the failing tests**

```python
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
            while not any(OP_RELOAD_WORD in w for w in dev.written) and time.time() < deadline:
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
```

Helper for the running-path assertion (the serve loop may coalesce; just detect the frame):

```python
def _wire_reload():
    return swap_words(pack_reload())
```

(Use `_ReloadDevice`; `OP_RELOAD_WORD` can just be `_wire_reload()` — simplify the poll loop to search for that byte string.)

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv/bin/python test/test_nvme_ft601_proto.py ReloadTests -v`
Expected: FAIL — `DiskServer` has no `reload`, `serve()` has no `reload=` kwarg (TypeError), or the frame is never written.

- [ ] **Step 3: Implement in `software/nvme_ft601_server.py`**

- `serve(dev, image, tunnel=None, stop=None, ready=None, reload=None)`. In the `while True`, immediately after `if _stopped(stop): return`, add:
  `if reload is not None and reload.is_set(): reload.clear(); dev.write(swap_words(pack_reload()))`.
  Never read a REPLY. (The FPGA reset then surfaces as `Ft601Lost` on the next USB op — existing device-loss path.)
- `DiskServer.__init__`: add `self._reload = threading.Event()`.
- `DiskServer.start()`: clear `self._reload` alongside `_stop`/`_ready` (under `_lock`).
- `DiskServer._run()`: pass `reload=self._reload` into the `serve(...)` call.
- New method:
  ```python
  def reload(self):
      """Ask the FPGA to IPROG-reload. Fire-and-forget; no reply is expected."""
      if self.running:
          self._reload.set()          # serve loop owns the device; race-free
      else:
          send_reload(self._lib)      # inline open->send->close (user's pick)
  ```

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python test/test_nvme_ft601_proto.py ReloadTests -v`
Expected: PASS (all ReloadTests). Then run the whole proto suite to confirm no regression:
Run: `venv/bin/python test/test_nvme_ft601_proto.py`
Expected: all prior tests still pass.

- [ ] **Step 5: Commit**

```bash
git add software/nvme_ft601_server.py test/test_nvme_ft601_proto.py
git commit -m "nvme-ft601: DiskServer.reload() via serve-loop flag or inline send"
```

---

### Task 3: Standalone `--reload` CLI flag

**Files:**
- Modify: `software/nvme_ft601_server.py` — `main()` argparse: add `--reload` action and handle it right after the `--probe` block (~L3032), **before** the `if not args.image: parser.error(...)` check so no image is required.
- Test: `test/test_nvme_ft601_proto.py`.

**Interfaces:**
- Consumes: `send_reload(lib)` (Task 1), `args.lib`.
- Produces: `--reload` flag; `main()` calls `send_reload(args.lib)` and returns when set.

- [ ] **Step 1: Write the failing test**

```python
    def test_cli_reload_needs_no_image_and_sends(self):
        with mock.patch.object(sys, "argv", ["nvme_ft601_server.py", "--reload"]), \
                mock.patch("nvme_ft601_server.send_reload") as sr:
            main()                      # import main from nvme_ft601_server
        sr.assert_called_once()
```

(Import `main` in the test's import block. If `main()` also tries to parse/require an image, this test proves it does not.)

- [ ] **Step 2: Run test to verify it fails**

Run: `venv/bin/python test/test_nvme_ft601_proto.py ReloadTests.test_cli_reload_needs_no_image_and_sends -v`
Expected: FAIL — unrecognized `--reload` (SystemExit) or `send_reload` not called.

- [ ] **Step 3: Implement in `main()`**

Add `parser.add_argument("--reload", action="store_true", help="send OP_RELOAD and exit")`. Right after the `--probe` handling and before the image check:
```python
    if args.reload:
        send_reload(args.lib)
        return
```

- [ ] **Step 4: Run test to verify it passes**

Run: `venv/bin/python test/test_nvme_ft601_proto.py ReloadTests -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add software/nvme_ft601_server.py test/test_nvme_ft601_proto.py
git commit -m "nvme-ft601: standalone --reload CLI flag (one-shot, no image)"
```

---

### Task 4: Firmware `#ifdef`s — `NVME_CONSOLE` + `NVME_PROFILING` (shrink first)

**Files:**
- Modify: `software/soc_nvme/main.c` only.

**Interfaces:**
- Consumes: existing console + profiling code (locations below).
- Produces: two macros `NVME_CONSOLE` and `NVME_PROFILING`, **both undefined by default**, gating their code. Task 5 adds the opcode (independent). This task reclaims the flash headroom the opcode needs.

- [ ] **Step 1: Add the two macro toggles at the top of `main.c`**

Place near the top (after includes), both **commented out** (off by default) with a one-line comment each explaining they are independent:
```c
/* #define NVME_CONSOLE   1 */  /* UART console/debug prints (off: space-critical) */
/* #define NVME_PROFILING 1 */  /* profiling -> idbuf for nvme_fpga_stat.py (off) */
```
(Executor's call: commented `#define` vs `#if 0` guards; must be two distinct names, both off by default.)

- [ ] **Step 2: Gate the console code under `#ifdef NVME_CONSOLE`**

Gate every console call site (line refs are from recon; re-confirm before editing):
- `uart_putc` (L195), `uart_puts` (L207), `put_hex` (L241) **call sites** (the helpers can stay defined but become unused — or gate their bodies; prefer gating call sites).
- `fpga_reload`'s `uart_puts("\r\nreload\r\n")` (L219) — **only this line**; the ICAP sequence right after it is NOT gated (anti-goal).
- `uart_poll_reload()` (L228) definition **and** its call sites in `dma_wait` (~L305) and heartbeat (~L1707).
- ft601 status prints (L646–648), nvme on/off prints (L1617–1638), boot banner (L1659–1665), heartbeat cc/cs/lk prints (L1711–1714).

- [ ] **Step 3: Gate the profiling code under `#ifdef NVME_PROFILING`**

- `PROF_MAGIC` (L1097), `prof_cycles/prof_rounds/prof_cmds/prof_mark/prof_round_start/prof_round_words` (L1110–1112), `prof_start` (L1114), `prof_add` (L1156), `prof_round` (L1164), `build_prof_log` (L1171), and all profiling call sites (L1318, 1515, 1528, 1531, 1551, 1559, 1564, 1580, 1581).
- `fault_first` profiling writes (L1149–1153) — **confirm these are profiling-only** (not the fault-report path the stat tool reads); if shared, leave them ungated and note it.
- Do **not** change the idbuf layout or `build_prof_log`'s output format (it is simply compiled out when off).

- [ ] **Step 4: Build-verify with both OFF (default)**

Run:
```bash
rm -f build/soc_nvme_tunnel/software/bios/{main.o,crt0.o,bios.elf,bios.bin}
export LITEX_ENV_VIVADO=/opt/Xilinx/Vivado/2021.2/
venv/bin/python soc_nvme_tunnel.py --elaborate 2>&1 | tail -5
stat -c%s build/soc_nvme_tunnel/software/bios/bios.bin
```
Expected: bios compiles with no errors; `bios.bin` is **smaller than 8192** (console+profiling removed). Record the size.

- [ ] **Step 5: Build-verify with BOTH ON (debug path not bit-rotted)**

Temporarily uncomment both `#define`s (or pass `-DNVME_CONSOLE -DNVME_PROFILING`), rebuild, confirm it compiles, then **revert to both-off** and rebuild once more so the tree ships off.
Expected: compiles clean with both on; final tree state = both off.

- [ ] **Step 6: Commit**

```bash
git add software/soc_nvme/main.c
git commit -m "soc: gate console (NVME_CONSOLE) and profiling (NVME_PROFILING) behind off-by-default ifdefs"
```

---

### Task 5: Firmware `FT_OP_RELOAD` opcode + `ft_poll()` dispatch

**Files:**
- Modify: `software/soc_nvme/main.c` — add `#define FT_OP_RELOAD 10u` next to the other `FT_OP_*` (~L475); add a dispatch branch in `ft_poll()` (~L630).

**Interfaces:**
- Consumes: `fpga_reload()` (exists, gated `#ifdef CSR_ICAP_BASE`; its `uart_puts` already console-gated by Task 4); `FT_MAGIC`, `ft_recv_word`, `ft_drain`.
- Produces: firmware recognizes opcode 10 and calls `fpga_reload()`.

- [ ] **Step 1: Add the opcode define**

`#define FT_OP_RELOAD 10u` immediately after `FT_OP_REG 9u` (~L475).

- [ ] **Step 2: Add the dispatch branch in `ft_poll()`**

In the `if/else if` opcode chain (~L630), add before the final `else { ft_drain(); }`:
```c
} else if (op == FT_OP_RELOAD) {
    fpga_reload();
}
```
The existing magic+opcode+frame checks are the only guard. `fpga_reload()` blocks on ICAP then IPROG resets, so it never returns — same as the UART path. Do **not** add a REPLY.

- [ ] **Step 3: Build-verify it compiles**

Run:
```bash
rm -f build/soc_nvme_tunnel/software/bios/{main.o,crt0.o,bios.elf,bios.bin}
export LITEX_ENV_VIVADO=/opt/Xilinx/Vivado/2021.2/
venv/bin/python soc_nvme_tunnel.py --elaborate 2>&1 | tail -5
stat -c%s build/soc_nvme_tunnel/software/bios/bios.bin
```
Expected: compiles with no errors; `bios.bin` still ≤ 8192 (headroom from Task 4 absorbs the opcode). Record the size.

- [ ] **Step 4: Commit**

```bash
git add software/soc_nvme/main.c
git commit -m "soc: FT_OP_RELOAD (10) dispatches ft_poll to fpga_reload over FT601"
```

---

### Task 6: Final build + full verification

**Files:** none (verification only).

**Interfaces:** Consumes everything from Tasks 1–5.

- [ ] **Step 1: Full bitstream build**

```bash
rm -f build/soc_nvme_tunnel/software/bios/{main.o,crt0.o,bios.elf,bios.bin}
export LITEX_ENV_VIVADO=/opt/Xilinx/Vivado/2021.2/
venv/bin/python soc_nvme_tunnel.py --build 2>&1 | tee /tmp/opencode/build-reload.log | tail -5
```
Expected: `place_design`/`write_bitstream` complete with **0 DRC errors**; `build/soc_nvme_tunnel/gateware/soc_nvme_tunnel.{bit,bin}` emitted.

- [ ] **Step 2: Confirm bios size and BRAM fit**

```bash
stat -c%s build/soc_nvme_tunnel/software/bios/bios.bin   # must be <= 8192
grep -iE 'UTLZ|DRC.*Error|ERROR' /tmp/opencode/build-reload.log | head   # expect none
```
Expected: size ≤ 8192; no `UTLZ-1`/DRC errors.

- [ ] **Step 3: Re-run both test suites**

```bash
venv/bin/python test/test_nvme_ft601_proto.py        # expect all pass (was 41, now +ReloadTests)
venv/bin/python test/test_ft601_tunnel.py           # expect 17/17 (~136 s)
```
Expected: green.

- [ ] **Step 4: Report**

Summarize for the user: new bios size + headroom, opcode wired, `--reload` and `DiskServer.reload()` available, test counts, artifact paths. **Do not flash.**