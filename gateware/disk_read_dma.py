#
# Disk read path for the FT601-backed NVMe endpoint.
#
# Firmware queues every chunk of one NVMe command, then flushes. The engine
# sends a READ header per chunk and one END header, and only then accepts
# the payloads. One turnaround per command instead of one per chunk.
# Payload is not staged in a second BRAM: a small FIFO crosses from the
# USB receive FSM to the PCIe writer.
#
# PCIe writes are 128-byte TLPs (32 dwords), split so a TLP never crosses
# a 4 KiB boundary and so the dword count is even, except a one-dword tail.
# The 64-bit packetizer on the Squirrel (litepcie aceef74) consumes an even
# write as beats of {dword[2i+1], dword[2i]} with first/last around them.
# A one-dword write is a single beat in dat[31:0], which is the path the
# existing host DMA already uses.
#
# Header words are logical little-endian. FT601CpuLink swaps every word on
# the wire, and the server swaps headers to match. Payload bytes are the
# disk file unchanged, so after the link's swap each payload word is
# byte-reversed. PAY swaps it back and the PCIe write is the file's own bytes.
#
# The receive parser stays aligned by ignoring every word that is not the
# header of the oldest outstanding request. A leftover payload, a pad word,
# or a DATA header for a different LBA is skipped. The next command therefore
# finds its own reply instead of treating the leftover as a fatal mismatch.

from migen import *

from litex.soc.interconnect import stream
from litex.soc.interconnect.csr import *


FT_MAGIC = 0x314D564E
FT_OP_READ = 2
FT_OP_DATA = 3
FT_OP_END = 5
# Filler inserted on the IN pins, after the link's byte swap.
FT_PAD = 0x55556666
# One 32 KiB command is eight 4 KiB chunks, or nine when the first page is
# short. The queue holds eight commands so all of their headers can leave
# before any payload comes back.
SLOTS = 64
MAX_BLOCKS = 8
WORDS_PER_BLOCK = 128
MAX_TLP_DWORDS = 32


class DiskReadDMA(Module, AutoCSR):
    """Queue NVMe read chunks and move them FT601 → host memory.

    CSRs, all latched by ``push``:

      * ``addr_lo`` / ``addr_hi`` : host byte address (dword aligned).
      * ``lba``                    : first logical block.
      * ``nblocks``                : 1..8 blocks of 512 bytes.
      * ``push``                   : enqueue. Ignored while the queue is full or a
                                   batch is already on the wire.
      * ``flush``                  : send every queued header, then END.
      * ``cancel``                 : drop the queue and return to idle.
      * ``status``                 : busy, done, error, and free slot count.
      * ``fault0..4``              : what the engine looked like the first time
                                   the receive side gave up (see below).
      * ``words``                  : USB words taken so far. Wraps.
    """

    def __init__(self, endpoint, timeout_cycles=100_000_000):
        self.timeout_cycles = timeout_cycles
        self.port = port = endpoint.crossbar.get_master_port(write_only=True)
        adr_width = len(port.source.adr)

        self.addr_lo  = CSRStorage(32)
        self.addr_hi  = CSRStorage(32)
        self.lba      = CSRStorage(32)
        self.nblocks  = CSRStorage(8)
        self.push     = CSRStorage(1)
        self.flush    = CSRStorage(1)
        self.cancel   = CSRStorage(1)
        self.status   = CSRStatus(fields=[
            CSRField("busy",  size=1, description="A queued chunk has not finished."),
            CSRField("done",  size=1, description="Idle after a transfer that did not fail."),
            CSRField("error", size=1, description="The last attempt failed."),
            CSRField("slots", size=bits_for(SLOTS), description="How many chunks can still be pushed."),
            # Push and flush are ignored while a header burst is on the wire.
            # Firmware pushes the next command once this is set, which is as
            # soon as END has left and before the payload returns.
            CSRField("accept", size=1, description="A push or flush will be accepted."),
        ])
        # Frozen the first time a reply did not arrive in time. Read-only
        # diagnostics: nothing in the engine depends on them.
        self.fault0 = CSRStatus(fields=[
            CSRField("wptr",  size=bits_for(SLOTS - 1), description="Next slot to push."),
            CSRField("iptr",  size=bits_for(SLOTS - 1), description="Next header to send."),
            CSRField("rxptr", size=bits_for(SLOTS - 1), description="Next reply expected."),
            CSRField("rptr",  size=bits_for(SLOTS - 1), description="Next chunk to retire."),
            CSRField("count", size=bits_for(SLOTS),     description="Chunks queued."),
            CSRField("taken", size=1, offset=31,        description="A fault has been recorded."),
        ])
        self.fault1 = CSRStatus(fields=[
            CSRField("rx",       size=5,  description="Receive state: HUNT, OP, LBA, NBLK, PAY."),
            CSRField("tx",       size=3,  description="Header state: IDLE, SEND, END."),
            CSRField("pcie",     size=6,  description="Writer state: IDLE, PLAN, TAKE0, TAKE1, FIRE, CLOSE."),
            CSRField("batch",    size=1,  description="A header burst was on the wire."),
            CSRField("rx_valid", size=1,  description="A USB word was waiting."),
            CSRField("tx_ready", size=1,  description="The USB side took headers."),
            CSRField("fifo_in",  size=1,  description="The payload FIFO had room."),
            CSRField("fifo_out", size=1,  description="The payload FIFO held a word."),
            CSRField("port",     size=1,  description="The PCIe port was ready."),
            CSRField("pay_left", size=11, description="Payload words still owed for the chunk."),
        ])
        self.fault2 = CSRStatus(fields=[
            CSRField("words", size=20, description="The `words` count at that moment."),
            CSRField("level", size=11, offset=20, description="Words in the payload FIFO."),
        ])
        self.fault3 = CSRStatus(32, description="LBA of the reply that was expected.")
        self.fault4 = CSRStatus(32, description="LBA in the last DATA header that arrived.")
        self.faults = CSRStatus(16, description="Times the receive side gave up. Stops at 0xffff.")
        # Firmware reads this when a round starts. With the copy in fault2 it
        # tells how many words of the failed round came in, to the word.
        self.words  = CSRStatus(20, description="USB words taken so far. Wraps.")
        self.requester_id = Signal(16)

        self.usb_tx_data  = Signal(32)
        self.usb_tx_valid = Signal()
        self.usb_tx_ready = Signal()
        self.usb_rx_data  = Signal(32)
        self.usb_rx_valid = Signal()
        self.usb_rx_ready = Signal()
        self.active       = Signal()
        # Set while the receive side is waiting for the next header word.
        # The idle steer peeks at that word so a tunnel message is not
        # swallowed as a failed DATA header.
        self.at_header    = Signal()

        # # #

        wptr   = Signal(max=SLOTS)
        iptr   = Signal(max=SLOTS)
        rxptr  = Signal(max=SLOTS)
        rptr   = Signal(max=SLOTS)
        count  = Signal(max=SLOTS + 1)
        pending_issue = Signal(max=SLOTS + 1)
        inflight = Signal(max=SLOTS + 1)

        push_fire = Signal()
        flush_fire = Signal()
        tx_done   = Signal()
        end_done  = Signal()
        rx_done   = Signal()
        retire    = Signal()
        bad       = Signal()
        abort     = Signal()
        error     = Signal()
        done      = Signal()
        closing   = Signal()
        batch     = Signal()
        batch_len = Signal(max=SLOTS + 1)

        # `bad` is raised by the receive FSM. Register it before it feeds back
        # into that FSM, or the cancel path is a combinatorial loop.
        self.sync += abort.eq((self.cancel.re & self.cancel.storage) | bad)

        self.comb += [
            push_fire.eq(self.push.re & self.push.storage & ~abort & ~batch &
                         (count < SLOTS) &
                         (self.nblocks.storage != 0) &
                         (self.nblocks.storage <= MAX_BLOCKS)),
            flush_fire.eq(self.flush.re & self.flush.storage & ~abort &
                          ~batch & (pending_issue != 0)),
            self.active.eq(count != 0),
            # A cancel empties the queue at once, but a packet that has begun
            # is still finished. Busy until the port has taken its last beat.
            self.status.fields.busy.eq(self.active | closing),
            self.status.fields.done.eq(done),
            self.status.fields.error.eq(error),
            self.status.fields.slots.eq(SLOTS - count),
            self.status.fields.accept.eq(~batch),
        ]

        self.sync += [
            If(abort,
                count.eq(0),
                pending_issue.eq(0),
                inflight.eq(0),
                wptr.eq(0),
                iptr.eq(0),
                rxptr.eq(0),
                rptr.eq(0),
                batch.eq(0),
                error.eq(1),
                done.eq(0),
            ).Else(
                count.eq(count + push_fire - retire),
                pending_issue.eq(pending_issue + push_fire - tx_done),
                inflight.eq(inflight + tx_done - rx_done),
                If(flush_fire,
                    batch.eq(1),
                    batch_len.eq(pending_issue),
                ),
                If(end_done,
                    batch.eq(0),
                ),
                If(push_fire,
                    wptr.eq(wptr + 1),
                    error.eq(0),
                ),
                If(tx_done, iptr.eq(iptr + 1)),
                If(rx_done, rxptr.eq(rxptr + 1)),
                If(retire,  rptr.eq(rptr + 1)),
                If(~self.active & ~error, done.eq(1)),
                If(push_fire, done.eq(0)),
            ),
        ]

        # The descriptors live in distributed RAM: written at `wptr` on a
        # push, read combinationally wherever one of the pointers looks.
        def queue(value, pointers):
            mem = Memory(len(value), SLOTS)
            wr  = mem.get_port(write_capable=True)
            self.specials += mem, wr
            self.comb += [
                wr.adr.eq(wptr),
                wr.dat_w.eq(value),
                wr.we.eq(push_fire),
            ]
            reads = []
            for pointer in pointers:
                rd = mem.get_port(async_read=True)
                self.specials += rd
                self.comb += rd.adr.eq(pointer)
                reads.append(rd.dat_r)
            return reads

        tx_lba, rx_lba = queue(self.lba.storage, [iptr, rxptr])
        tx_nblk, rx_nblk, wr_nblk = queue(self.nblocks.storage[:4], [iptr, rxptr, rptr])
        wr_addr, = queue(Cat(self.addr_lo.storage, self.addr_hi.storage), [rptr])

        # Payload words waiting to become PCIe beats. One 4 KiB chunk fits.
        self.submodules.fifo = fifo = ResetInserter()(
            stream.SyncFIFO([("data", 32)], 1024))
        self.comb += fifo.reset.eq(abort)

        # Transmit -------------------------------------------------------------------------------
        tx_word = Signal(2)
        self.submodules.tx = tx = FSM(reset_state="IDLE")
        tx.act("IDLE",
            If(abort,
                NextState("IDLE"),
            # The whole command's headers leave before any payload. END tells
            # the host the burst is finished so it can turn the bus around
            # and write every reply back to back.
            ).Elif(batch & (pending_issue != 0),
                NextValue(tx_word, 0),
                NextState("SEND"),
            ).Elif(batch,
                NextValue(tx_word, 0),
                NextState("END"),
            )
        )
        tx.act("SEND",
            self.usb_tx_valid.eq(1),
            Case(tx_word, {
                0: self.usb_tx_data.eq(FT_MAGIC),
                1: self.usb_tx_data.eq(FT_OP_READ),
                2: self.usb_tx_data.eq(tx_lba),
                3: self.usb_tx_data.eq(tx_nblk),
            }),
            If(abort,
                NextState("IDLE"),
            ).Elif(self.usb_tx_ready,
                If(tx_word == 3,
                    tx_done.eq(1),
                    NextState("IDLE"),
                ).Else(
                    NextValue(tx_word, tx_word + 1),
                ),
            )
        )
        tx.act("END",
            self.usb_tx_valid.eq(1),
            Case(tx_word, {
                0: self.usb_tx_data.eq(FT_MAGIC),
                1: self.usb_tx_data.eq(FT_OP_END),
                2: self.usb_tx_data.eq(batch_len),
                3: self.usb_tx_data.eq(0),
            }),
            If(abort,
                NextState("IDLE"),
            ).Elif(self.usb_tx_ready,
                If(tx_word == 3,
                    end_done.eq(1),
                    NextState("IDLE"),
                ).Else(
                    NextValue(tx_word, tx_word + 1),
                ),
            )
        )

        # Receive --------------------------------------------------------------------------------
        hdr_lba  = Signal(32)
        pay_left = Signal(11)
        rx_wait  = Signal(max=timeout_cycles)
        self.submodules.rx = rx = FSM(reset_state="HUNT")
        self.comb += self.at_header.eq(rx.ongoing("HUNT") & (inflight != 0))

        # A magic word always starts a header attempt, including when it
        # arrives where an opcode or length was expected. Anything else that
        # is not the oldest request's DATA header is consumed and ignored.
        rx.act("HUNT",
            If(abort,
                NextState("HUNT"),
            ).Elif(inflight != 0,
                self.usb_rx_ready.eq(1),
                If(self.usb_rx_valid,
                    NextValue(rx_wait, 0),
                    If(self.usb_rx_data == FT_MAGIC,
                        NextState("OP"),
                    ),
                ).Elif(rx_wait == timeout_cycles - 1,
                    bad.eq(1),
                ).Else(
                    NextValue(rx_wait, rx_wait + 1),
                ),
            )
        )
        rx.act("OP",
            self.usb_rx_ready.eq(1),
            If(abort,
                NextState("HUNT"),
            ).Elif(self.usb_rx_valid,
                NextValue(rx_wait, 0),
                If(self.usb_rx_data == FT_OP_DATA,
                    NextState("LBA"),
                ).Elif(self.usb_rx_data == FT_MAGIC,
                    NextState("OP"),
                ).Else(
                    NextState("HUNT"),
                ),
            ).Elif(rx_wait == timeout_cycles - 1,
                bad.eq(1),
                NextState("HUNT"),
            ).Else(
                NextValue(rx_wait, rx_wait + 1),
            )
        )
        rx.act("LBA",
            self.usb_rx_ready.eq(1),
            If(abort,
                NextState("HUNT"),
            ).Elif(self.usb_rx_valid,
                NextValue(rx_wait, 0),
                If(self.usb_rx_data == FT_MAGIC,
                    NextState("OP"),
                ).Else(
                    NextValue(hdr_lba, self.usb_rx_data),
                    NextState("NBLK"),
                ),
            ).Elif(rx_wait == timeout_cycles - 1,
                bad.eq(1),
                NextState("HUNT"),
            ).Else(
                NextValue(rx_wait, rx_wait + 1),
            )
        )
        rx.act("NBLK",
            self.usb_rx_ready.eq(1),
            If(abort,
                NextState("HUNT"),
            ).Elif(self.usb_rx_valid,
                NextValue(rx_wait, 0),
                If(self.usb_rx_data == FT_MAGIC,
                    NextState("OP"),
                ).Elif((self.usb_rx_data != rx_nblk) |
                       (hdr_lba != rx_lba),
                    NextState("HUNT"),
                ).Else(
                    NextValue(pay_left, rx_nblk << 7),
                    NextState("PAY"),
                ),
            ).Elif(rx_wait == timeout_cycles - 1,
                bad.eq(1),
                NextState("HUNT"),
            ).Else(
                NextValue(rx_wait, rx_wait + 1),
            )
        )
        rx.act("PAY",
            self.usb_rx_ready.eq(fifo.sink.ready),
            fifo.sink.valid.eq(self.usb_rx_valid),
            # The server copies the file as stored. The link has byte-swapped
            # the word, as it does every word; undo that so host memory gets
            # the file's own bytes.
            fifo.sink.data.eq(Cat(self.usb_rx_data[24:32], self.usb_rx_data[16:24],
                                  self.usb_rx_data[8:16], self.usb_rx_data[0:8])),
            If(abort,
                NextState("HUNT"),
            ).Elif(self.usb_rx_valid & fifo.sink.ready,
                NextValue(rx_wait, 0),
                If(pay_left == 1,
                    rx_done.eq(1),
                    NextState("HUNT"),
                ).Else(
                    NextValue(pay_left, pay_left - 1),
                ),
            ).Elif(rx_wait == timeout_cycles - 1,
                bad.eq(1),
                NextState("HUNT"),
            ).Else(
                NextValue(rx_wait, rx_wait + 1),
            )
        )

        # The wait starts over with every round. It used to keep its value
        # through a timeout: the next header then found it already used up,
        # and every later command was aborted as soon as it was sent.
        self.sync += If(abort | bad, rx_wait.eq(0))

        # Posted writes --------------------------------------------------------------------------
        # `n` is the dword count of the TLP about to be issued. Even, or exactly 1.
        addr       = Signal(64)
        words_left = Signal(11)
        room       = Signal(11)
        cap        = Signal(11)
        n_tlp      = Signal(6)
        lo         = Signal(32)
        hi         = Signal(32)
        next_lo    = Signal(32)
        next_v     = Signal()
        beat       = Signal(5)
        beats      = Signal(5)
        single     = Signal()

        self.comb += [
            If(addr[0:12] == 0,
                room.eq(1024),
            ).Else(
                room.eq((0x1000 - addr[0:12]) >> 2),
            ),
            cap.eq(Mux(words_left < room, words_left, room)),
            If(cap > MAX_TLP_DWORDS,
                n_tlp.eq(MAX_TLP_DWORDS),
            ).Elif((cap > 1) & cap[0],
                n_tlp.eq(cap - 1),
            ).Else(
                n_tlp.eq(cap),
            ),
        ]

        self.comb += [
            port.source.channel.eq(port.channel),
            port.source.we.eq(1),
            port.source.req_id.eq(self.requester_id),
            port.source.adr.eq(addr[:adr_width]),
            port.sink.ready.eq(1),
        ]

        self.submodules.pcie = pcie = FSM(reset_state="IDLE")
        pcie.act("IDLE",
            If(fifo.source.valid & ~abort,
                NextValue(words_left, wr_nblk << 7),
                NextValue(addr, wr_addr),
                NextState("PLAN"),
            )
        )
        pcie.act("PLAN",
            If(abort | (n_tlp == 0),
                NextState("IDLE"),
            ).Else(
                NextValue(single, n_tlp == 1),
                NextValue(beats, n_tlp >> 1),
                NextValue(beat, 0),
                NextState("TAKE0"),
            )
        )
        # A packet that has started is always finished. The crossbar keeps
        # the port granted until it sees `last`, and the packetizer would
        # glue the next packet's beats onto a cut one. `beat` counts the
        # beats the port has taken, so non-zero here means one is open.
        pcie.act("TAKE0",
            fifo.source.ready.eq(1),
            If(abort,
                If(beat != 0,
                    NextState("CLOSE"),
                ).Else(
                    NextState("IDLE"),
                ),
            ).Elif(fifo.source.valid,
                NextValue(lo, fifo.source.data),
                If(single,
                    NextState("FIRE"),
                ).Else(
                    NextState("TAKE1"),
                ),
            )
        )
        pcie.act("TAKE1",
            fifo.source.ready.eq(1),
            If(abort,
                If(beat != 0,
                    NextState("CLOSE"),
                ).Else(
                    NextState("IDLE"),
                ),
            ).Elif(fifo.source.valid,
                NextValue(hi, fifo.source.data),
                NextState("FIRE"),
            )
        )
        # While a beat is offered, the low dword of the next beat of the same
        # TLP is taken from the FIFO. A beat then costs two cycles instead of
        # three. Nothing is taken ahead across a TLP boundary, so `next_v` is
        # only ever set inside FIRE and the word it holds is always used.
        last_beat = Signal()
        take_next = Signal()
        self.comb += last_beat.eq(single | (beat == (beats - 1)))
        pcie.act("FIRE",
            port.source.valid.eq(1),
            port.source.len.eq(Mux(single, 1, n_tlp)),
            port.source.first.eq(beat == 0),
            port.source.last.eq(last_beat),
            port.source.dat.eq(Mux(single, lo, Cat(lo, hi))),
            take_next.eq(~last_beat & ~next_v & ~abort),
            fifo.source.ready.eq(take_next),
            If(abort,
                # The beat on offer has been seen by the port, so the packet
                # counts as begun whether or not it was taken this cycle.
                NextValue(next_v, 0),
                If(port.source.ready & last_beat,
                    NextState("IDLE"),
                ).Else(
                    If(port.source.ready,
                        NextValue(beat, beat + 1),
                    ),
                    NextState("CLOSE"),
                ),
            ).Elif(port.source.ready,
                If(last_beat,
                    NextValue(addr, addr + (n_tlp << 2)),
                    NextValue(words_left, words_left - n_tlp),
                    If(words_left == n_tlp,
                        retire.eq(1),
                        NextState("IDLE"),
                    ).Else(
                        NextState("PLAN"),
                    ),
                ).Else(
                    NextValue(beat, beat + 1),
                    If(next_v,
                        NextValue(lo, next_lo),
                        NextValue(next_v, 0),
                        NextState("TAKE1"),
                    ).Elif(fifo.source.valid,
                        NextValue(lo, fifo.source.data),
                        NextState("TAKE1"),
                    ).Else(
                        NextState("TAKE0"),
                    ),
                ),
            ).Elif(take_next & fifo.source.valid,
                NextValue(next_lo, fifo.source.data),
                NextValue(next_v, 1),
            )
        )
        # The rest of a cancelled packet. Its address and length are the ones
        # already announced, so the beats land inside the chunk that was being
        # written. That command is failed, and its completion is only written
        # once `busy` has dropped. What the beats carry does not matter.
        pcie.act("CLOSE",
            closing.eq(1),
            port.source.valid.eq(1),
            port.source.len.eq(Mux(single, 1, n_tlp)),
            port.source.first.eq(beat == 0),
            port.source.last.eq(last_beat),
            port.source.dat.eq(Mux(single, lo, Cat(lo, hi))),
            If(port.source.ready,
                If(last_beat,
                    NextState("IDLE"),
                ).Else(
                    NextValue(beat, beat + 1),
                ),
            )
        )

        # Fault record ---------------------------------------------------------------------------
        words = self.words.status
        taken = Signal()
        self.sync += [
            If(self.usb_rx_valid & self.usb_rx_ready,
                words.eq(words + 1),
            ),
            If(bad,
                If(self.faults.status != 0xffff,
                    self.faults.status.eq(self.faults.status + 1),
                ),
                If(~taken,
                    taken.eq(1),
                    self.fault0.fields.wptr.eq(wptr),
                    self.fault0.fields.iptr.eq(iptr),
                    self.fault0.fields.rxptr.eq(rxptr),
                    self.fault0.fields.rptr.eq(rptr),
                    self.fault0.fields.count.eq(count),
                    self.fault1.fields.rx.eq(Cat(*[rx.ongoing(name) for name in
                        ("HUNT", "OP", "LBA", "NBLK", "PAY")])),
                    self.fault1.fields.tx.eq(Cat(*[tx.ongoing(name) for name in
                        ("IDLE", "SEND", "END")])),
                    self.fault1.fields.pcie.eq(Cat(*[pcie.ongoing(name) for name in
                        ("IDLE", "PLAN", "TAKE0", "TAKE1", "FIRE", "CLOSE")])),
                    self.fault1.fields.batch.eq(batch),
                    self.fault1.fields.rx_valid.eq(self.usb_rx_valid),
                    self.fault1.fields.tx_ready.eq(self.usb_tx_ready),
                    self.fault1.fields.fifo_in.eq(fifo.sink.ready),
                    self.fault1.fields.fifo_out.eq(fifo.source.valid),
                    self.fault1.fields.port.eq(port.source.ready),
                    self.fault1.fields.pay_left.eq(pay_left),
                    self.fault2.fields.words.eq(words),
                    self.fault2.fields.level.eq(fifo.level),
                    self.fault3.status.eq(rx_lba),
                    self.fault4.status.eq(hdr_lba),
                ),
            ),
        ]
        self.comb += self.fault0.fields.taken.eq(taken)
