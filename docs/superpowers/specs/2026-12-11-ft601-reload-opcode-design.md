# FT601 reload opcode + console/profiling #ifdefs

Status: **approved in conversation** (2026-12-11). Small change.
Date: 2026-12-11

## Intent and why

Two related firmware/server changes, both driven by the space-critical build
(`bios.bin` is currently at the exact 8192-byte Block-RAM boundary, zero
headroom):

1. **A new FT601 protocol opcode to reload the gateware**, replacing the
   UART-only `fpga_reload()` path. Today the only way to IPROG-reload the FPGA
   is the UART `r` key (`uart_poll_reload()` → `fpga_reload()`); there is no
   way over the FT601/NVMe interface that the system actually uses. This opcode
   is also what a future PCILeech `devreload` would drive.
2. **#ifdef away the serial console and the profiling code** to reclaim flash,
   so the reload opcode (and future features) fit. The two are **separate**
   toggles so console can be enabled on its own for debugging.

## Goals

- `FT_OP_RELOAD = 10`: a 4-word header frame (magic, op, a=0, b=0), no payload,
  that makes the firmware run `fpga_reload()` (ICAP IPROG).
- Two server-side trigger paths, both fire-and-forget (no REPLY is expected —
  IPROG kills the CPU — and neither may wedge the serve loop):
  - **Standalone `--reload` CLI flag** (like `--probe`): one-shot. Opens the
    FT601 on the main thread, sends the frame, closes, exits. No serve thread,
    no image required.
  - **`DiskServer.reload()`** (the normal use case): while the serve thread
    runs (between `start()`/`stop()`) it sets a request flag the serve loop
    services — the loop owns the device, so this is race-free. Outside that
    window it sends **inline** (open → send → close on the calling thread);
    the user explicitly prefers inline over a `start()`/`stop()` cycle.
- `NVME_CONSOLE` and `NVME_PROFILING` as two independent `#ifdef` names, both
  **off by default** (space-critical build), each gating its own code.
- Keep the shipped bios ≤ 8192 bytes (measure, don't assume).

## Non-goals

- NOT wiring reload over the PCILeech relay/tunnel wire protocol yet (the user
  explicitly deferred that; it's a small add later).
- NOT adding a magic-word/auth guard on OP_RELOAD beyond the existing
  magic+opcode frame check (invocation is a controlled server call). Can add a
  magic word later.
- NOT changing `STREAM_FIFO`, gateware, or the robust-fix gap-timeout work.
- NOT flashing the board (build only, consistent with prior scope).

## Anti-goals (must not happen)

- The serve loop blocking on a REPLY that can never arrive (IPROG resets the
  CPU). This would wedge the server.
- The ICAP reload path being compiled out when console is off — the reload must
  survive with `NVME_CONSOLE` undefined; only its `uart_puts` and the UART `r`
  handler are console-gated.
- Touching the `build_prof_log` idbuf layout (a contract with
  `software/nvme_fpga_stat.py`) or the functional NVMe strings (NQN, serial
  `SQRL0001`, model, version).

## Constraints

- `bios.bin` must stay ≤ 8192 bytes (2048 words = 2 RAMB36). +1 byte over
  re-triggers the `DRC UTLZ-1` overflow. The console+profiling removal should
  free far more than the opcode costs, but this **must be measured**.
- No `-Werror` in the firmware build (`-Wall` only), so leftover unused-static
  warnings won't fail the build — but keep it clean anyway.
- The FT601 device is owned by the serve-loop thread; the reload frame must be
  sent without racing that owner.

## Approaches considered

- **Reload trigger mechanism.** While the serve thread runs it is the sole FT601
  device owner, so a direct `dev.write()` from another thread races its IN/OUT
  session management (rejected), and routing through `TunnelHub` conflates the
  reload with the deferred relay path (rejected). Chosen: **a request flag the
  serve loop services between transfers** while running (race-free, never blocks
  on a reply), plus **inline open→send→close on the calling thread** when the
  server is not running — the user's explicit pick over a `start()`/`stop()`
  cycle. The standalone `--reload` CLI reuses that same inline send from the
  main thread (like `--probe`).
- **Space strategy.** (a) #ifdef out console+profiling (chosen, reclaims the
  most); (b) shrink `STREAM_FIFO` (rejected earlier — keeps FIFO at 4096);
  (c) more string/code trims (already exhausted to the boundary). #ifdefs are
  the clean, reversible lever the user asked for.
- **#ifdef style.** Two distinct macro names with `#ifdef` guards, undefined by
  default (user asked for "#ifdef-names"). Profiling does **not** actually need
  console (`build_prof_log` writes `idbuf`, read over NVMe by the stat tool, not
  UART) — they are independent toggles. (This corrects the user's assumption.)

## The design

### Opcode (wire)

`FT_OP_RELOAD = 10`. Frame = 4-word header `HEADER.pack(MAGIC, OP_RELOAD, 0, 0)`,
byte-swapped per word on the wire like every other frame. No payload. Next free
opcode (server has `OP_REG = 9`; firmware mirrors `FT_OP_REG 9u`).

### Firmware (`software/soc_nvme/main.c`)

- Add `#define FT_OP_RELOAD 10u` next to the other `FT_OP_*` (~line 475).
- In `ft_poll()` dispatch (~line 630), add a branch
  `else if (op == FT_OP_RELOAD) { fpga_reload(); }`. The existing
  magic+opcode+frame checks are the only guard. `fpga_reload()` blocks on ICAP
  then IPROG resets, so it never returns — same as the UART path.
- `fpga_reload()` stays gated `#ifdef CSR_ICAP_BASE`; only its internal
  `uart_puts("\r\nreload\r\n")` becomes console-gated. The ICAP sequence itself
  is **not** console-gated.

### Server (`software/nvme_ft601_server.py`)

- Add `OP_RELOAD = 10` next to the other `OP_*` (~line 131) and a
  `pack_reload()` returning `HEADER.pack(MAGIC, OP_RELOAD, 0, 0)` (model on
  `pack_hello`).
- A module-level one-shot helper `send_reload(lib)`: `dev = open_ft601(lib,
  wait=False)` → `dev.write(swap_words(pack_reload()))` → `dev.close()` in a
  `finally`. Fire-and-forget; never waits for a REPLY.
- **Standalone CLI `--reload`**: a new `--reload` flag handled in `main()` right
  after `--probe` (before the `image` requirement, so no image is needed). Calls
  `send_reload(args.lib)` and returns. Runs on the main thread and starts no
  serve thread — exactly like `--probe`.
- **`DiskServer.reload()`** (the normal use case; user also calls it "reset"):
  - `__init__` adds `self._reload = threading.Event()`; `start()` clears it
    alongside `_stop`/`_ready` so a stale request can't fire on a later start.
  - `_run` passes it: `serve(self._dev, self._image, self._tunnel, stop=...,
    ready=..., reload=self._reload)`.
  - `serve()` gains an optional `reload=None` param; in its `while True` loop,
    right after the `_stopped(stop)` check: `if reload is not None and
    reload.is_set(): reload.clear(); dev.write(swap_words(pack_reload()))`. It
    never waits for a REPLY; the FPGA reset then surfaces as `Ft601Lost` on the
    next USB op (the existing device-loss path).
  - `reload()`: if `self.running`, `self._reload.set()` (the serve loop sends
    it, race-free); otherwise `send_reload(self._lib)` (inline — the user's
    explicit pick over a `start()`/`stop()` cycle).
- Recovery: IPROG drops the FPGA off the bus → the serve loop's next USB op
  raises `Ft601Lost`. The standalone CLI waits for re-enumeration (0403:601f)
  and re-serves (pre-existing). `DiskServer` now does the same, but only for
  a reload-attributable loss: `reload()` arms a flag, and `_run()` waits
  (stop-aware, never `open_ft601(wait=True)` — that poll checks no stop flag)
  for the device to come back, then re-serves on the same thread. Any other
  device loss (cable pull) still stops the server with `error` recorded.

### #ifdefs (`software/soc_nvme/main.c`)

Two independent macros at the top of the file, **both off by default**:

- `NVME_CONSOLE` gates: `uart_putc`/`uart_puts`/`put_hex` call sites, boot
  banner, heartbeat cc/cs/lk prints, ft601/nvme status prints, `fpga_reload`'s
  `uart_puts`, and `uart_poll_reload()` (the UART `r` handler) plus its call
  sites in `dma_wait`/heartbeat.
- `NVME_PROFILING` gates: `PROF_MAGIC`, `prof_*` helpers, `build_prof_log`,
  `fault_first` profiling writes, and all profiling call sites.

Enabling either is a one-line define at the top (or `-D` on the command line).
They compile independently; console-only is a valid debugging build.

## What's left to the builder (plan)

- Exact toggle style for the two macros (commented `#define` vs `#if MACRO`) and
  where to place them.
- Method naming: I picked `DiskServer.reload()` (matches `FT_OP_RELOAD` /
  `fpga_reload`); the user also said "reset" — trivial rename if preferred.
- Gating `fault_first` correctly (confirm it is profiling-only, not used by the
  fault-report path the stat tool reads).
- TDD: a failing test per half (firmware opcode dispatch; server reload request
  serviced by the loop without blocking; inline `send_reload` helper), then
  implement to green.

## Verification

1. `rm -f build/soc_nvme_tunnel/software/bios/{main.o,crt0.o,bios.elf,bios.bin}`
   then `export LITEX_ENV_VIVADO=/opt/Xilinx/Vivado/2021.2/ && venv/bin/python
   soc_nvme_tunnel.py --build`; confirm `stat -c%s
   build/soc_nvme_tunnel/software/bios/bios.bin` ≤ 8192 and 0 DRC errors.
2. Gateware suite `venv/bin/python test/test_ft601_tunnel.py` and proto suite
   `venv/bin/python test/test_nvme_ft601_proto.py` stay green.
3. Build once with `NVME_CONSOLE` + `NVME_PROFILING` enabled to confirm both
   still compile (the debugging path isn't bit-rotted).