#
# CPU-driven host-memory DMA for the NVMe-endpoint SoC.
#
# This is a deliberately simple, correctness-first engine: it moves data
# between host memory and an internal staging buffer one DWORD per TLP, exactly
# the way `litepcie.frontend.wishbone.LitePCIeWishboneSlave` issues its single
# transfers.  Mirroring that proven field handling keeps us out of the
# multi-DWORD / byte-enable / qword-alignment corner cases that are hard to get
# right without real hardware.
#
# 64-bit host addressing works for free: the LitePCIe packetizer picks
# MRd32/MWr32 when `adr[32:] == 0` and MRd64/MWr64 otherwise, as long as the
# `LitePCIeEndpoint` is built with `address_width=64`.
#
# Performance note: one TLP per DWORD is slow (a 4 KiB block is 1024 TLPs).
# That is fine for Phase-1 NVMe bring-up; a burst engine can replace this later
# behind the same CSR/buffer interface.
#
# Reads have a second mode for the small fetches on the NVMe fast path (a
# submission entry, a few PRP list entries). With ``burst`` set the whole
# read is one MRd, and its completions arrive as 64-bit beats of
# {dword[2i+1], dword[2i]}. That is the same layout LitePCIeDMAReader
# consumes. The engine only takes the case where no beat is half full: a
# qword-aligned address and an even dword count, so that a completion split
# at a 64-byte boundary is still a whole number of beats.
#
# License: BSD-2-Clause (matches LitePCIe, whose idioms this mirrors)

from migen import *

from litex.soc.interconnect.csr import *


class PCIeHostDMA(Module, AutoCSR):
    """Single-DWORD host-memory DMA over a LitePCIe crossbar master port.

    CSR interface (all DWORD-granular):

      * ``addr_lo`` / ``addr_hi`` : 64-bit host byte address (DWORD aligned).
      * ``length``                : DWORD count, 1..``depth``.
      * ``we``                    : 1 = buffer -> host (write), 0 = host -> buffer (read).
      * ``burst``                 : read with one request. Qword-aligned address, even
                                    ``length`` of at most ``max_burst``; anything else fails.
      * ``start``                 : write strobe; ignored while busy.
      * ``status``                : busy / done / error / timeout bits.
      * ``buf_index``             : staging-buffer DWORD index.
      * ``buf_wdata``             : write ``buf_index`` with this DWORD; index auto-increments.
      * ``buf_rdata``             : registered read of the staging buffer at ``buf_index``.

    Typical use for an NVMe read command:
      1. CPU fills the staging buffer with the block data (buf_wdata, auto-inc).
      2. CPU programs addr/length, sets ``we=1`` and strobes ``start``.
      3. Engine streams the block to host memory; CPU polls ``status.done``.
    Fetching a submission-queue entry or a PRP list is the reverse (``we=0``).
    """
    def __init__(self, endpoint, depth=1024, timeout_cycles=1_000_000, max_burst=32):
        self.port = port = endpoint.crossbar.get_master_port()
        adr_width = len(port.source.adr)

        # CSRs -----------------------------------------------------------------------------------
        self.addr_lo   = CSRStorage(32)
        self.addr_hi   = CSRStorage(32)
        self.length    = CSRStorage(bits_for(depth))
        self.we        = CSRStorage(1)
        self.burst     = CSRStorage(1)
        self.start     = CSRStorage(1)
        # Abandon the transfer and return to idle. Used when the host clears
        # CC.EN or requests shutdown: the CPU must not stay blocked in the
        # status poll, or the driver never sees CSTS.RDY fall.
        self.cancel    = CSRStorage(1)
        # Level pulse for LitePCIeTLPController.ctrl_rst. The controller built
        # into the Squirrel image (litepcie aceef74) only retires a read when
        # the completion says `end`. An Unsupported Request, or a completion
        # the hard IP drops, never sets `end`, so the tag stays at the head of
        # the reorder queue and every later read waits forever. That controller
        # does a full tag-queue reset on ctrl_rst, which is the recovery.
        self.ctrl_rst  = Signal()
        self.status    = CSRStatus(fields=[
            CSRField("busy",    size=1, description="Transfer in progress."),
            CSRField("done",    size=1, description="Last transfer completed OK."),
            CSRField("error",   size=1, description="Last transfer failed."),
            CSRField("timeout", size=1, description="Last failure was a completion timeout."),
        ])
        self.buf_index = CSRStorage(bits_for(depth - 1))
        self.buf_wdata = CSRStorage(32)
        self.buf_rdata = CSRStatus(32)

        # Identity driven by the SoC (requester id = PCIe device id).
        self.requester_id = Signal(16)

        # # #

        # Staging buffer: one sync write port + one async (combinational) read port.
        # Async read keeps `port.source.dat` aligned to the current `index` with no
        # pipeline latency on the WRITE path.  A 1024x32 buffer in distributed RAM
        # costs ~0.5k LUTs, which is comfortable on the XC7A35T.
        mem = Memory(32, depth)
        wr  = mem.get_port(write_capable=True)
        rd  = mem.get_port(async_read=True)
        self.specials += mem, wr, rd

        busy      = Signal()
        done      = Signal()
        error     = Signal()
        timeout_f = Signal()
        we_r      = Signal()
        addr      = Signal(64)
        count     = Signal(bits_for(depth))
        index     = Signal(max=depth)
        timeout   = Signal(max=timeout_cycles)
        abort_cnt = Signal(4)
        rd_reg    = Signal(32)
        dma_store = Signal()  # set by READ-WAIT to latch a completion DWORD into the buffer.
        burst_r   = Signal()
        store_hi  = Signal()  # second half of a burst beat, written the cycle after the first.
        hi_r      = Signal(32)
        fin_r     = Signal()  # the beat being stored closed the request (last & end).

        self.comb += [
            self.status.fields.busy.eq(busy),
            self.status.fields.done.eq(done),
            self.status.fields.error.eq(error),
            self.status.fields.timeout.eq(timeout_f),
            self.buf_rdata.status.eq(rd_reg),
        ]

        # Buffer port muxing: while the DMA is busy it owns the ports; otherwise the CPU does.
        cpu_wr = Signal()
        self.comb += cpu_wr.eq(self.buf_wdata.re & ~busy)
        self.comb += [
            rd.adr.eq(Mux(busy, index, self.buf_index.storage)),
            If(busy,
                wr.adr.eq(index),
                wr.dat_w.eq(Mux(store_hi, hi_r, port.sink.dat[:32])),
                wr.we.eq(dma_store | store_hi),
            ).Else(
                wr.adr.eq(self.buf_index.storage),
                wr.dat_w.eq(self.buf_wdata.storage),
                wr.we.eq(cpu_wr),
            ),
        ]
        self.sync += rd_reg.eq(rd.dat_r)

        # Auto-increment the buffer index on CPU writes (eases block fills in firmware).
        self.sync += If(cpu_wr, self.buf_index.storage.eq(self.buf_index.storage + 1))

        # Request field defaults (byte-enables/len policy handled by the packetizer). ------------
        self.comb += [
            port.source.channel.eq(port.channel),
            port.source.first.eq(1),
            port.source.last.eq(1),
            port.source.len.eq(Mux(burst_r, count, 1)),
            port.source.adr.eq(addr[:adr_width]),
            port.source.req_id.eq(self.requester_id),
            port.source.tag.eq(0),
            port.source.dat.eq(rd.dat_r),
        ]

        cancel = Signal()
        self.comb += cancel.eq(self.cancel.re & self.cancel.storage)

        # A burst the engine cannot deliver whole is refused before anything
        # is sent. Firmware falls back to single dwords for those.
        burst_bad = Signal()
        self.comb += burst_bad.eq(
            self.length.storage[0] |
            (self.length.storage > max_burst) |
            (self.addr_lo.storage[:3] != 0))

        self.submodules.fsm = fsm = FSM(reset_state="IDLE")

        # Drop a completion that arrives while no read is outstanding. Leaving
        # it sitting on the port blocks the crossbar, and the next read then
        # waits forever for a completion that can never be delivered.
        fsm.act("IDLE",
            port.sink.ready.eq(1),
            # Cancel while idle still resets the TLP tag pool. A transfer that
            # already returned can have left a tag behind.
            If(cancel,
                NextValue(abort_cnt, 0),
                NextState("ABORT"),
            ).Elif(self.start.re & self.start.storage & ~busy,
                NextValue(done, 0),
                NextValue(timeout, 0),
                If((self.length.storage == 0) | (self.length.storage > depth) |
                   (~self.we.storage & self.burst.storage & burst_bad),
                    NextValue(error, 1),
                    NextValue(timeout_f, 0),
                ).Else(
                    NextValue(error, 0),
                    NextValue(timeout_f, 0),
                    NextValue(busy, 1),
                    NextValue(we_r, self.we.storage),
                    NextValue(burst_r, ~self.we.storage & self.burst.storage),
                    NextValue(addr, Cat(self.addr_lo.storage, self.addr_hi.storage) & ~0b11),
                    NextValue(count, self.length.storage),
                    NextValue(index, 0),
                    If(self.we.storage,
                        NextState("WRITE"),
                    ).Elif(self.burst.storage,
                        NextState("BURST-ISSUE"),
                    ).Else(
                        NextState("READ-ISSUE"),
                    ),
                ),
            )
        )

        # WRITE: push buffer[index] to host as a single-DWORD posted MWr. -------------------------
        fsm.act("WRITE",
            port.source.valid.eq(1),
            port.source.we.eq(1),
            port.sink.ready.eq(1),
            If(cancel | (timeout == timeout_cycles - 1),
                NextValue(abort_cnt, 0),
                NextState("ABORT"),
            ).Elif(port.source.ready,
                NextValue(timeout, 0),
                NextValue(addr,  addr + 4),
                NextValue(index, index + 1),
                If(count == 1,
                    NextValue(busy, 0),
                    NextValue(done, 1),
                    NextState("IDLE"),
                ).Else(
                    NextValue(count, count - 1),
                ),
            ).Else(
                NextValue(timeout, timeout + 1),
            ),
        )

        # READ: issue a single-DWORD MRd, then capture its completion. ---------------------------
        # The crossbar retires a read only after its completion (or its own
        # error beat) is accepted here. Timing out of READ-WAIT without
        # accepting that beat leaks the tag and the next read never completes.
        fsm.act("READ-ISSUE",
            port.source.valid.eq(1),
            port.source.we.eq(0),
            If(cancel | (timeout == timeout_cycles - 1),
                NextValue(abort_cnt, 0),
                NextState("ABORT"),
            ).Elif(port.source.ready,
                NextValue(timeout, 0),
                NextState("READ-WAIT"),
            ).Else(
                NextValue(timeout, timeout + 1),
            ),
        )
        fsm.act("READ-WAIT",
            port.sink.ready.eq(1),
            # No local give-up here used to mean "wait for the controller".
            # The controller in the flashed image never synthesizes an error
            # beat, so a dropped completion waited until the host gave up.
            If(cancel | (timeout == timeout_cycles - 1),
                NextValue(abort_cnt, 0),
                NextState("ABORT"),
            ).Elif(port.sink.valid,
                NextValue(timeout, 0),
                If(port.sink.err,
                    # `err` without `end` does not retire the tag. Reset it.
                    NextValue(abort_cnt, 0),
                    NextState("ABORT"),
                ).Else(
                    dma_store.eq(1),  # latch port.sink.dat[:32] into buffer[index]
                    NextValue(addr,  addr + 4),
                    NextValue(index, index + 1),
                    If(count == 1,
                        NextValue(busy, 0),
                        NextValue(done, 1),
                        NextState("IDLE"),
                    ).Else(
                        NextValue(count, count - 1),
                        NextState("READ-ISSUE"),
                    ),
                ),
            ).Else(
                NextValue(timeout, timeout + 1),
            ),
        )
        # BURST: one MRd for `count` dwords, then two dwords per completion beat. -----------------
        fsm.act("BURST-ISSUE",
            port.source.valid.eq(1),
            port.source.we.eq(0),
            If(cancel | (timeout == timeout_cycles - 1),
                NextValue(abort_cnt, 0),
                NextState("ABORT"),
            ).Elif(port.source.ready,
                NextValue(timeout, 0),
                NextState("BURST-WAIT"),
            ).Else(
                NextValue(timeout, timeout + 1),
            ),
        )
        fsm.act("BURST-WAIT",
            port.sink.ready.eq(1),
            If(cancel | (timeout == timeout_cycles - 1),
                NextValue(abort_cnt, 0),
                NextState("ABORT"),
            ).Elif(port.sink.valid,
                NextValue(timeout, 0),
                # A completion with an odd dword count ends in a half beat,
                # and the one after it would land a dword off. The alignment
                # asked for at start rules that out, so it is an error here.
                If(port.sink.err | port.sink.len[0],
                    NextValue(abort_cnt, 0),
                    NextState("ABORT"),
                ).Else(
                    dma_store.eq(1),  # low dword into buffer[index]
                    NextValue(hi_r, port.sink.dat[32:64]),
                    NextValue(fin_r, port.sink.last & port.sink.end),
                    NextValue(index, index + 1),
                    NextState("BURST-HI"),
                ),
            ).Else(
                NextValue(timeout, timeout + 1),
            ),
        )
        # The buffer has one write port, so the high dword goes in a cycle
        # later and the next beat waits for it.
        fsm.act("BURST-HI",
            store_hi.eq(1),
            NextValue(addr,  addr + 8),
            NextValue(index, index + 1),
            NextValue(count, count - 2),
            If(cancel,
                NextValue(abort_cnt, 0),
                NextState("ABORT"),
            ).Elif(count == 2,
                If(fin_r,
                    NextValue(busy, 0),
                    NextValue(done, 1),
                    NextState("IDLE"),
                ).Else(
                    # Everything asked for is here and the host says more is
                    # coming. The tag is still out, so reset the pool.
                    NextValue(abort_cnt, 0),
                    NextState("ABORT"),
                ),
            ).Elif(fin_r,
                # The host closed the request short of what was asked for.
                NextValue(abort_cnt, 0),
                NextState("ABORT"),
            ).Else(
                NextState("BURST-WAIT"),
            ),
        )
        # Hold ctrl_rst for a few cycles (tag queues clear), then release it
        # so the controller can refill the tag pool before the CPU starts
        # another transfer.
        fsm.act("ABORT",
            port.sink.ready.eq(1),
            self.ctrl_rst.eq(abort_cnt < 4),
            If(abort_cnt == 15,
                NextValue(busy, 0),
                NextValue(error, 1),
                NextValue(timeout_f, 1),
                NextValue(abort_cnt, 0),
                NextState("IDLE"),
            ).Else(
                NextValue(abort_cnt, abort_cnt + 1),
            ),
        )
