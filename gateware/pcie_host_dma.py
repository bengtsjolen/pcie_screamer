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
# License: BSD-2-Clause (matches LitePCIe, whose idioms this mirrors)

from migen import *

from litex.soc.interconnect.csr import *


class PCIeHostDMA(Module, AutoCSR):
    """Single-DWORD host-memory DMA over a LitePCIe crossbar master port.

    CSR interface (all DWORD-granular):

      * ``addr_lo`` / ``addr_hi`` : 64-bit host byte address (DWORD aligned).
      * ``length``                : DWORD count, 1..``depth``.
      * ``we``                    : 1 = buffer -> host (write), 0 = host -> buffer (read).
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
    def __init__(self, endpoint, depth=1024, timeout_cycles=1_000_000):
        self.port = port = endpoint.crossbar.get_master_port()
        adr_width = len(port.source.adr)

        # CSRs -----------------------------------------------------------------------------------
        self.addr_lo   = CSRStorage(32)
        self.addr_hi   = CSRStorage(32)
        self.length    = CSRStorage(bits_for(depth))
        self.we        = CSRStorage(1)
        self.start     = CSRStorage(1)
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
        rd_reg    = Signal(32)
        dma_store = Signal()  # set by READ-WAIT to latch a completion DWORD into the buffer.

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
                wr.dat_w.eq(port.sink.dat[:32]),
                wr.we.eq(dma_store),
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
            port.source.len.eq(1),
            port.source.adr.eq(addr[:adr_width]),
            port.source.req_id.eq(self.requester_id),
            port.source.tag.eq(0),
            port.source.dat.eq(rd.dat_r),
        ]

        self.submodules.fsm = fsm = FSM(reset_state="IDLE")

        fsm.act("IDLE",
            If(self.start.re & self.start.storage & ~busy,
                NextValue(done, 0),
                If((self.length.storage == 0) | (self.length.storage > depth),
                    NextValue(error, 1),
                    NextValue(timeout_f, 0),
                ).Else(
                    NextValue(error, 0),
                    NextValue(timeout_f, 0),
                    NextValue(busy, 1),
                    NextValue(we_r, self.we.storage),
                    NextValue(addr, Cat(self.addr_lo.storage, self.addr_hi.storage) & ~0b11),
                    NextValue(count, self.length.storage),
                    NextValue(index, 0),
                    If(self.we.storage,
                        NextState("WRITE"),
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
            If(port.source.ready,
                NextValue(addr,  addr + 4),
                NextValue(index, index + 1),
                If(count == 1,
                    NextValue(busy, 0),
                    NextValue(done, 1),
                    NextState("IDLE"),
                ).Else(
                    NextValue(count, count - 1),
                ),
            ),
        )

        # READ: issue a single-DWORD MRd, then capture its completion. ---------------------------
        fsm.act("READ-ISSUE",
            port.source.valid.eq(1),
            port.source.we.eq(0),
            If(port.source.ready,
                NextValue(timeout, 0),
                NextState("READ-WAIT"),
            ),
        )
        fsm.act("READ-WAIT",
            port.sink.ready.eq(1),
            If(port.sink.valid,
                If(port.sink.err,
                    NextValue(busy, 0),
                    NextValue(error, 1),
                    NextState("IDLE"),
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
            ).Elif(timeout == timeout_cycles - 1,
                NextValue(busy, 0),
                NextValue(error, 1),
                NextValue(timeout_f, 1),
                NextState("IDLE"),
            ).Else(
                NextValue(timeout, timeout + 1),
            ),
        )
