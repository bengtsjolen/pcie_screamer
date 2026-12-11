#
# PCILeech tunnel on the NVMe disk pipe.
#
# Between disk bursts the host may send one message whose payload is a
# single PCILeech TLP, as the FT601 words PCILeechFIFO would have seen:
# a data dword, then a flags dword, repeated, with `last` set on the
# final pair. This block turns a memory read or write into crossbar
# requests and sends the completion dwords back as a reply message.
#
# The disk engine owns the pipes while a burst is in flight. While it is
# waiting for the next header word, a MAGIC is peeked. Opcode TUNNEL is
# taken here, so those words never become a failed DATA header and never
# reach the CPU. HELLO and every other idle word are forwarded to the CPU
# path, which is where HELLO is consumed. A register access arrives as
# its own opcode, so the CPU answers it and a bare 0x77 word stays a
# normal word.
#
# Wire format, logical little-endian uint32, same byte swap as the other
# headers on the way in. Reply words are swapped again before the link, so
# the link's swap puts the completion dword on the USB bytes and the host
# copies them. One message is a stream of TLPs.
#
#   opcode 6 TUNNEL  host → FPGA   a = cookie, b = payload words (even)
#                                  The payload is a stream of PCILeech TLPs:
#                                  data dword, flags dword, repeated. Bit 18
#                                  of the flags ends one TLP and the next beat
#                                  starts the next one. b words end the message.
#   opcode 7 REPLY   FPGA → host   a = cookie
#                                  b = (status << 24) | dword count
#                                  Opcode 6 sends the completion dwords first,
#                                  in TLP order, then this trailer with a count
#                                  of 0. Opcode 8 does the same.
#   opcode 8 STREAM  host → FPGA   a = cookie, b = dword count,
#                                  then address low, address high.
#                                  The FPGA then sends exactly b data dwords
#                                  and a REPLY trailer with a dword count of 0.
#
# status 0 ok, 1 malformed frame, 2 unsupported TLP, 3 PCIe completion failed.
# A write's reply has a dword count of 0. Opcode 6 writes are at most 32
# dwords, which is what the TLP buffer holds. A read length of 0 means 1024
# dwords. The issuer splits a read into requests of at most 32 dwords, on an
# 8-byte boundary, broken at 4 KiB, with four of those requests in flight.
# When every chunk of a read is 32 dwords, each chunk leaves as five
# LeechCore records (40 words) instead of 32 raw dwords. Anything else is
# still the raw dwords, and the host builds those records. Completions stay
# in request order.

from migen import *
from migen.genlib.fifo import SyncFIFOBuffered

from gateware.disk_read_dma import FT_MAGIC, FT_PAD
from gateware.ft601_link import bswap32


FT_OP_TUNNEL = 6
FT_OP_REPLY = 7
FT_OP_STREAM = 8
FT_OP_REG = 9
# Beat words in one opcode 6 message. The TLPs are parsed as they arrive,
# so this is a cap, not a buffer.
MAX_TUNNEL = 1 << 20
MAX_TLP = 36
MAX_DATA = 32
# 16 MiB. The count is even and the address is 8-byte aligned, which is what
# a burst completion of two dwords per beat needs.
MAX_STREAM = 4 << 20
STREAM_TLP = 32
# 16 KiB of block RAM. The XC7A35T has no room for the PCILeech 32 KiB
# comtx FIFO on top of the NVMe SoC; this is the depth that still fits.
# The read port is registered so the memory infers BRAM.
STREAM_FIFO = 4096
# Open the USB write once 2 KiB is queued, then keep it open for the
# rest of the stream. Disk replies do not use this FIFO.
STREAM_BURST = 512
STREAM_ISSUE = 4
# No RX word for this long while a TUNNEL frame is mid-receipt means the host
# stalled mid-frame (a truncated write). The engine gives the frame up and
# returns to HUNT so the next message is not eaten as payload. 8_000_000
# cycles is 64 ms at the 125 MHz user clock.
GAP_TIMEOUT_CYCLES = 8_000_000

ST_OK = 0
ST_BAD = 1
ST_UNSUP = 2
ST_PCIE = 3

_MRD32 = 0x00
_MRD64 = 0x20
_MWR32 = 0x40
_MWR64 = 0x60


class TunnelEngine(Module):
    """One TUNNEL message in, one REPLY message out, via a crossbar master."""

    def __init__(self, port, timeout_cycles, gap_timeout_cycles=1_000_000):
        adr_width = len(port.source.adr)
        self.requester_id = Signal(16)
        self.take = Signal()
        self.busy = Signal()
        self.receiving = Signal()
        self.ctrl_rst = Signal()
        self.in_hunt = Signal()

        self.rx_data = Signal(32)
        self.rx_valid = Signal()
        self.rx_ready = Signal()
        self.tx_data = Signal(32)
        self.tx_valid = Signal()
        self.tx_ready = Signal()

        # # #

        tlp = Memory(32, MAX_TLP)
        tlp_wr = tlp.get_port(write_capable=True)
        tlp_rd = tlp.get_port(async_read=True)
        rep = Memory(32, MAX_DATA)
        rep_wr = rep.get_port(write_capable=True)
        rep_rd = rep.get_port(async_read=True)
        self.specials += tlp, tlp_wr, tlp_rd, rep, rep_wr, rep_rd
        self.submodules.sfifo = sfifo = SyncFIFOBuffered(32, STREAM_FIFO)

        cookie = Signal(32)
        nwords = Signal(32)
        got = Signal(32)
        status = Signal(8)
        # During PAIR this is the next dword index. HEAD turns it into a count.
        tlp_n = Signal(max=MAX_TLP + 1)
        beat = Signal(32)
        abort = Signal()
        ftype = Signal(8)
        # 0 in a read TLP is 1024 dwords, so the count needs one more bit
        # than the 10-bit PCIe field.
        length = Signal(max=1025)
        is_64 = Signal()
        is_write = Signal()
        hdr_len = Signal(3)
        addr = Signal(64)
        data_i = Signal(max=MAX_DATA + 1)
        reply_n = Signal(max=MAX_DATA + 1)
        reply_i = Signal(6)
        wait = Signal(max=timeout_cycles)
        wr_wait = Signal(max=timeout_cycles)
        rst_cnt = Signal(3)
        # No-progress watchdog for a TUNNEL frame mid-receipt (see GAP).
        gap = Signal(max=gap_timeout_cycles)
        rx_wait = Signal()
        swapped = Signal(32)
        reply_b = Signal(32)
        reply_valid = Signal()
        reply_data = Signal(32)
        # STREAM: one outstanding burst read, completions queued for the IN pipe.
        scount = Signal(24)
        left = Signal(24)
        pushed = Signal(24)
        sent = Signal(24)
        room = Signal(11)
        n_req = Signal(6)
        beats = Signal(5)
        hi_word = Signal(32)
        fin = Signal()
        out_en = Signal()
        bad_count = Signal()
        issuing = Signal()
        outstanding = Signal(3)
        skid0 = Signal(32)
        skid1 = Signal(32)
        skid_n = Signal(2)
        can_issue = Signal()
        burst = Signal()
        # Opcode 6 read pipeline. One TLP is split into requests; four of
        # those requests may be waiting on the host at once.
        issue_addr = Signal(64)
        issue_left = Signal(max=1025)
        need = Signal(24)
        parsed = Signal()
        comp_left = Signal(6)
        comp_on = Signal()
        raw_n = Signal(6)
        rd_n = Signal(6)
        rd_room = Signal(11)
        can_rd = Signal()
        pipe_arm = Signal()
        rd_ready = Signal()
        lens = Array(Signal(6) for _ in range(STREAM_ISSUE))
        # One descriptor per in-flight chunk. A framed chunk is emitted as
        # five 8-word records; the tag and byte count are fixed when issued.
        frame_q = Array(Signal() for _ in range(STREAM_ISSUE))
        tag_q = Array(Signal(8) for _ in range(STREAM_ISSUE))
        bc_q = Array(Signal(13) for _ in range(STREAM_ISSUE))
        lo_q = Array(Signal(7) for _ in range(STREAM_ISSUE))
        len_w = Signal(max=STREAM_ISSUE)
        len_r = Signal(max=STREAM_ISSUE)
        len_n = Signal(max=STREAM_ISSUE + 1)
        tlp_tag = Signal(8)
        issue_tag = Signal(8)
        issue_frame = Signal()
        extra = Signal(24)
        framed = Signal()
        hdr_left = Signal(3)
        hdr_kind = Signal(2)
        pcount = Signal(6)
        cur_tag = Signal(8)
        cur_bc = Signal(13)
        cur_lo = Signal(7)
        hdr_word = Signal(32)
        h1 = Signal(32)
        h2 = Signal(32)
        wire_need = Signal(24)
        emit_hdr = Signal()
        uniform = Signal()
        page_off = Signal(10)
        page_room = Signal(11)

        self.comb += [
            swapped.eq(bswap32(tlp_rd.dat_r)),
            reply_b.eq(Cat(reply_n, Constant(0, 24 - len(reply_n)), status)),
            port.source.channel.eq(port.channel),
            port.source.req_id.eq(self.requester_id),
            port.source.first.eq(1),
            port.source.last.eq(1),
            room.eq(1024 - addr[2:12]),
            If(left <= STREAM_TLP,
                If(left <= room,
                    n_req.eq(left[:6]),
                ).Else(
                    n_req.eq(room[:6]),
                ),
            ).Elif(room <= STREAM_TLP,
                n_req.eq(room[:6]),
            ).Else(
                n_req.eq(STREAM_TLP),
            ),
            rd_room.eq(1024 - issue_addr[2:12]),
            If(issue_left == 0,
                raw_n.eq(0),
            ).Elif(issue_addr[2],
                raw_n.eq(1),
            ).Else(
                If(issue_left <= STREAM_TLP,
                    If(issue_left <= rd_room,
                        raw_n.eq(issue_left[:6]),
                    ).Else(
                        raw_n.eq(rd_room[:6]),
                    ),
                ).Elif(rd_room <= STREAM_TLP,
                    raw_n.eq(rd_room[:6]),
                ).Else(
                    raw_n.eq(STREAM_TLP),
                ),
            ),
            # An odd request longer than one dword would end on a half beat.
            If((raw_n > 1) & raw_n[0],
                rd_n.eq(raw_n - 1),
            ).Else(
                rd_n.eq(raw_n),
            ),
            If(issuing,
                port.source.len.eq(n_req),
                port.source.adr.eq((addr + (data_i << 2))[:adr_width]),
            ).Elif(pipe_arm,
                port.source.len.eq(rd_n),
                port.source.adr.eq(issue_addr[:adr_width]),
            ).Else(
                port.source.len.eq(1),
                port.source.adr.eq((addr + (data_i << 2))[:adr_width]),
            ),
            # Four full reads must still fit, or a stalled IN pipe deadlocks.
            can_issue.eq((outstanding < STREAM_ISSUE) & (left != 0) &
                         (sfifo.level <= (STREAM_FIFO - STREAM_ISSUE * STREAM_TLP))),
            can_rd.eq((issue_left != 0) & (outstanding < STREAM_ISSUE) &
                      (len_n < STREAM_ISSUE) & (rd_n != 0) & ~abort &
                      (sfifo.level <= (STREAM_FIFO - STREAM_ISSUE * STREAM_TLP))),
            rd_ready.eq(parsed & (need != 0) & (pushed == wire_need) &
                        (issue_left == 0) & (outstanding == 0) & (skid_n == 0)),
            # A multiple of 32 dwords, 8-byte aligned, that never breaks into
            # a shorter chunk at a 4 KiB boundary. Those chunks are records.
            page_off.eq(addr[2:12]),
            page_room.eq(1024 - page_off),
            uniform.eq((length[:5] == 0) & (length != 0) & ~addr[2] &
                       ((addr[2:7] == 0) | (page_room >= length))),
            wire_need.eq(need + extra),
            h1.eq(bswap32(Cat(cur_bc[:12], Constant(0, 20)))),
            h2.eq(bswap32(Cat(cur_lo, Constant(0, 1), cur_tag, Constant(0, 16)))),
            If(hdr_kind == 0,
                If(hdr_left == 4,
                    hdr_word.eq(0xE0000008),
                ).Elif(hdr_left == 3,
                    hdr_word.eq(0x2000004A),
                ).Elif(hdr_left == 2,
                    hdr_word.eq(h1),
                ).Else(
                    hdr_word.eq(h2),
                ),
            ).Elif(hdr_kind == 2,
                hdr_word.eq(0xE4000000),
            ).Else(
                hdr_word.eq(0xE0000000),
            ),
            emit_hdr.eq(framed & (hdr_left != 0) & ~abort &
                        (pushed < wire_need) &
                        ((skid_n != 0) | (pcount != 0))),
            If(out_en,
                self.tx_valid.eq(sfifo.readable & burst),
                self.tx_data.eq(sfifo.dout),
                sfifo.re.eq(self.tx_ready & burst),
            ).Else(
                self.tx_valid.eq(reply_valid),
                self.tx_data.eq(reply_data),
            ),
        ]
        self.sync += [
            If(~out_en,
                burst.eq(0),
            ).Elif(~burst & (
                    ((scount != 0) & (
                        (sfifo.level >= STREAM_BURST) |
                        ((pushed == scount) & (left == 0) &
                         (outstanding == 0) & (skid_n == 0)))) |
                    ((need != 0) & (sfifo.level >= STREAM_BURST)) |
                    rd_ready),
                burst.eq(1),
            ),
            If(out_en & burst & sfifo.readable & self.tx_ready,
                sent.eq(sent + 1)),
        ]

        def _issued(len_next, out_next):
            return [
                NextValue(issue_left, issue_left - rd_n),
                NextValue(issue_addr, issue_addr + (rd_n << 2)),
                Case(len_w, {i: NextValue(lens[i], rd_n)
                             for i in range(STREAM_ISSUE)}),
                Case(len_w, {i: NextValue(frame_q[i], issue_frame)
                             for i in range(STREAM_ISSUE)}),
                Case(len_w, {i: NextValue(tag_q[i], issue_tag)
                             for i in range(STREAM_ISSUE)}),
                Case(len_w, {i: NextValue(bc_q[i], (issue_left << 2)[:13])
                             for i in range(STREAM_ISSUE)}),
                Case(len_w, {i: NextValue(lo_q[i], issue_addr[:7])
                             for i in range(STREAM_ISSUE)}),
                If(issue_frame,
                    NextValue(extra, extra + 8),
                ),
                NextValue(len_w, len_w + 1),
                NextValue(len_n, len_next),
                NextValue(outstanding, out_next),
                NextValue(wait, 0),
            ]

        def _retire(drop):
            step = [
                NextValue(comp_on, 0),
                NextValue(len_r, len_r + 1),
            ]
            if drop:
                step.append(NextValue(len_n, len_n - 1))
            return step

        def _give_up():
            return [
                NextValue(abort, 1),
                NextValue(status, ST_PCIE),
                NextValue(rst_cnt, 0),
                NextValue(outstanding, 0),
                NextValue(len_n, 0),
                NextValue(len_w, 0),
                NextValue(len_r, 0),
                NextValue(issue_left, 0),
                NextValue(skid_n, 0),
                NextValue(comp_on, 0),
            ]

        def pipe(do_issue, do_pad=False):
            """Accept read completions and, when asked, issue the next chunk.

            Runs from every state that is live while an opcode 6 read is in
            flight, including the states that are still pulling the next TLP
            off the USB pipe.
            """
            arm = [
                pipe_arm.eq(1),
                port.source.valid.eq(1),
                port.source.we.eq(0),
            ]
            issue = do_issue
            pad = [
                sfifo.we.eq(1),
                sfifo.din.eq(0),
                NextValue(pushed, pushed + 1),
            ]
            skid_issue = []
            beat_done = _retire(True) + [NextValue(outstanding, outstanding - 1)]
            if issue:
                skid_issue = [
                    If(can_rd,
                        *arm,
                        If(port.source.ready,
                            *_issued(len_n + 1, outstanding + 1)),
                    ),
                ]
                beat_done = [
                    If(can_rd & port.source.ready,
                        *arm,
                        *_retire(False),
                        *_issued(len_n, outstanding),
                    ).Else(
                        *_retire(True),
                        NextValue(outstanding, outstanding - 1),
                    ),
                ]
            body = [
                port.sink.ready.eq(((skid_n == 0) & comp_on & ~abort & ~emit_hdr) |
                                   (abort & (rst_cnt != 7))),
                # rst_cnt is three bits, so it stops at 7, the same count the
                # reset state uses. Waiting for 8 left the fail reply in R_WAIT.
                If(abort & (rst_cnt != 7),
                    self.ctrl_rst.eq(rst_cnt < 4),
                    NextValue(rst_cnt, rst_cnt + 1),
                    NextValue(skid_n, 0),
                    NextValue(comp_on, 0),
                ).Elif(port.sink.valid & (skid_n == 0) & port.sink.err & comp_on,
                    *_give_up(),
                ).Elif(emit_hdr,
                    If(sfifo.writable,
                        sfifo.we.eq(1),
                        sfifo.din.eq(hdr_word),
                        NextValue(hdr_left, hdr_left - 1),
                        NextValue(pushed, pushed + 1),
                    ),
                    *skid_issue,
                ).Elif(skid_n != 0,
                    If(sfifo.writable,
                        sfifo.we.eq(1),
                        sfifo.din.eq(skid0),
                        NextValue(skid0, skid1),
                        NextValue(skid_n, skid_n - 1),
                        NextValue(pushed, pushed + 1),
                        NextValue(pcount, pcount + 1),
                        # A status word sits in front of payload dwords 4, 11,
                        # 18 and 25. The one before 25 closes the TLP.
                        If(framed & ((pcount + 1 == 4) | (pcount + 1 == 11) |
                                    (pcount + 1 == 18)),
                            NextValue(hdr_left, 1),
                            NextValue(hdr_kind, 1),
                        ).Elif(framed & (pcount + 1 == 25),
                            NextValue(hdr_left, 1),
                            NextValue(hdr_kind, 2),
                        ),
                    ),
                    *skid_issue,
                ).Elif(port.sink.valid & comp_on,
                    NextValue(wait, 0),
                    If(comp_left <= 1,
                        NextValue(skid0, port.sink.dat[:32]),
                        NextValue(skid_n, 1),
                        *beat_done,
                    ).Else(
                        NextValue(skid0, port.sink.dat[:32]),
                        NextValue(skid1, port.sink.dat[32:64]),
                        NextValue(skid_n, 2),
                        NextValue(comp_left, comp_left - 2),
                        If(comp_left == 2,
                            *beat_done,
                        ).Elif(issue & can_rd,
                            *arm,
                            If(port.source.ready,
                                *_issued(len_n + 1, outstanding + 1)),
                        ),
                    ),
                ).Elif(issue & can_rd,
                    *arm,
                    If(port.source.ready,
                        *_issued(len_n + 1, outstanding + 1),
                    ).Elif(wait == timeout_cycles - 1,
                        *_give_up(),
                    ).Else(
                        NextValue(wait, wait + 1),
                    ),
                ).Elif(~comp_on & (len_n != 0) & ~abort,
                    Case(len_r, {i: NextValue(comp_left, lens[i])
                                 for i in range(STREAM_ISSUE)}),
                    Case(len_r, {i: NextValue(framed, frame_q[i])
                                 for i in range(STREAM_ISSUE)}),
                    Case(len_r, {i: NextValue(cur_tag, tag_q[i])
                                 for i in range(STREAM_ISSUE)}),
                    Case(len_r, {i: NextValue(cur_bc, bc_q[i])
                                 for i in range(STREAM_ISSUE)}),
                    Case(len_r, {i: NextValue(cur_lo, lo_q[i])
                                 for i in range(STREAM_ISSUE)}),
                    Case(len_r, {i: NextValue(hdr_left, Mux(frame_q[i], 4, 0))
                                 for i in range(STREAM_ISSUE)}),
                    NextValue(hdr_kind, 0),
                    NextValue(pcount, 0),
                    NextValue(comp_on, 1),
                ).Elif(do_pad & abort & (rst_cnt == 7) & (skid_n == 0) &
                       (outstanding == 0) & (issue_left == 0) &
                       (pushed < wire_need) & sfifo.writable,
                    *pad,
                ).Elif((outstanding != 0) & ~abort,
                    If(wait == timeout_cycles - 1,
                        *_give_up(),
                    ).Else(
                        NextValue(wait, wait + 1),
                    ),
                ),
            ]
            return body

        self.submodules.usb = usb = FSM(reset_state="HUNT")
        self.comb += [
            self.in_hunt.eq(usb.ongoing("HUNT")),
            self.receiving.eq(usb.ongoing("COOKIE") | usb.ongoing("NWORDS") |
                              usb.ongoing("B_LO") | usb.ongoing("B_HI") | usb.ongoing("EAT") |
                              usb.ongoing("S_COOKIE") | usb.ongoing("S_COUNT") |
                              usb.ongoing("S_ADDR0") | usb.ongoing("S_ADDR1")),
            rx_wait.eq(usb.ongoing("COOKIE") | usb.ongoing("NWORDS") |
                       usb.ongoing("B_LO") | usb.ongoing("B_HI") | usb.ongoing("EAT")),
        ]

        # The no-progress watchdog. It only runs while a TUNNEL frame is being
        # received. Any accepted word resets it; a stretch of silence with no
        # word at all accumulates it, and the payload states give the frame up
        # when it expires (see GAP). Outside a frame it is held at zero so a
        # stale count can never fire early.
        self.sync += [
            If(~rx_wait,
                gap.eq(0),
            ).Elif(self.rx_valid & self.rx_ready,
                gap.eq(0),
            ).Elif(gap != gap_timeout_cycles - 1,
                gap.eq(gap + 1),
            ),
        ]

        usb.act("HUNT",
            self.rx_ready.eq(self.take),
            If(self.take & self.rx_valid & (self.rx_data == FT_MAGIC),
                NextState("OP"),
            ),
        )
        usb.act("OP",
            self.rx_ready.eq(self.take),
            If(self.take & self.rx_valid,
                If(self.rx_data == FT_OP_TUNNEL,
                    NextValue(self.busy, 1),
                    NextValue(status, ST_OK),
                    NextState("COOKIE"),
                ).Elif(self.rx_data == FT_OP_STREAM,
                    NextValue(self.busy, 1),
                    NextValue(status, ST_OK),
                    NextValue(out_en, 0),
                    NextState("S_COOKIE"),
                ).Else(
                    NextState("HUNT"),
                ),
            ),
        )
        usb.act("COOKIE",
            self.rx_ready.eq(1),
            If(gap == gap_timeout_cycles - 1,
                NextValue(rst_cnt, 0),
                NextState("GAP"),
            ).Elif(self.rx_valid,
                NextValue(cookie, self.rx_data),
                NextState("NWORDS"),
            ),
        )
        usb.act("NWORDS",
            self.rx_ready.eq(1),
            If(gap == gap_timeout_cycles - 1,
                NextValue(rst_cnt, 0),
                NextState("GAP"),
            ).Elif(self.rx_valid,
                NextValue(nwords, self.rx_data),
                NextValue(got, 0),
                NextValue(tlp_n, 0),
                NextValue(abort, 0),
                NextValue(need, 0),
                NextValue(extra, 0),
                NextValue(parsed, 0),
                NextValue(out_en, 0),
                NextValue(issue_left, 0),
                NextValue(outstanding, 0),
                NextValue(skid_n, 0),
                NextValue(comp_on, 0),
                NextValue(framed, 0),
                NextValue(hdr_left, 0),
                NextValue(pcount, 0),
                NextValue(pushed, 0),
                NextValue(sent, 0),
                NextValue(scount, 0),
                NextValue(left, 0),
                NextValue(len_n, 0),
                NextValue(len_w, 0),
                NextValue(len_r, 0),
                If((self.rx_data == 0) | self.rx_data[0] | (self.rx_data > MAX_TUNNEL),
                    NextValue(status, ST_BAD),
                    NextValue(reply_n, 0),
                    NextValue(reply_i, 0),
                    NextState("REPLY"),
                ).Else(
                    NextValue(status, ST_OK),
                    NextState("B_LO"),
                ),
            ),
        )
        # One PCILeech beat at a time. `last` closes the TLP and the next
        # beat, if b is not used up, opens the following one.
        usb.act("B_LO",
            *pipe(True),
            self.rx_ready.eq(1),
            If(gap == gap_timeout_cycles - 1,
                NextValue(rst_cnt, 0),
                NextState("GAP"),
            ).Elif(self.rx_valid,
                NextValue(beat, self.rx_data),
                NextValue(got, got + 1),
                NextState("B_HI"),
            ),
        )
        usb.act("B_HI",
            *pipe(True),
            self.rx_ready.eq(1),
            tlp_wr.adr.eq(tlp_n),
            tlp_wr.dat_w.eq(beat),
            If(gap == gap_timeout_cycles - 1,
                NextValue(rst_cnt, 0),
                NextState("GAP"),
            ).Elif(self.rx_valid,
                NextValue(got, got + 1),
                If((self.rx_data[24:32] != 0x77) | (self.rx_data[16:18] != 0) |
                   (tlp_n == MAX_TLP),
                    NextValue(status, ST_BAD),
                    NextState("EAT"),
                ).Else(
                    tlp_wr.we.eq(1),
                    If(self.rx_data[18],
                        NextState("HEAD"),
                    ).Elif(got + 1 == nwords,
                        NextValue(status, ST_BAD),
                        NextValue(parsed, 1),
                        NextState("R_WAIT"),
                    ).Else(
                        NextValue(tlp_n, tlp_n + 1),
                        NextState("B_LO"),
                    ),
                ),
            ),
        )
        usb.act("EAT",
            *pipe(True),
            self.rx_ready.eq(got != nwords),
            If(gap == gap_timeout_cycles - 1,
                NextValue(rst_cnt, 0),
                NextState("GAP"),
            ).Elif(got == nwords,
                NextValue(parsed, 1),
                NextState("R_WAIT"),
            ).Elif(self.rx_valid,
                NextValue(got, got + 1),
            ),
        )
        usb.act("GAP",
            # The host stopped mid-frame. Pulse the crossbar reset to drop any
            # outstanding tags, drain a late completion, then hand the pipe
            # back so the next message is not eaten as this frame's payload.
            NextValue(rst_cnt, rst_cnt + 1),
            self.ctrl_rst.eq(rst_cnt < 4),
            port.sink.ready.eq(1),
            If(rst_cnt == 7,
                NextValue(self.busy, 0),
                NextValue(status, ST_BAD),
                NextState("HUNT"),
            ),
        )
        usb.act("HEAD",
            *pipe(True),
            tlp_rd.adr.eq(0),
            NextValue(ftype, tlp_rd.dat_r[:8]),
            NextValue(length, Cat(tlp_rd.dat_r[24:32], tlp_rd.dat_r[16:18])),
            # tlp_n was the last written index.
            NextValue(tlp_n, tlp_n + 1),
            NextState("CHECK"),
        )
        usb.act("CHECK",
            *pipe(True),
            If((ftype != _MRD32) & (ftype != _MRD64) &
               (ftype != _MWR32) & (ftype != _MWR64),
                NextValue(status, ST_UNSUP),
                NextValue(reply_n, 0),
                NextValue(reply_i, 0),
                NextState("EAT"),
            ).Elif(((ftype == _MWR32) | (ftype == _MWR64)) &
                   ((length == 0) | (length > MAX_DATA)),
                # A write's dwords have to sit in the TLP buffer.
                NextValue(status, ST_UNSUP),
                NextValue(reply_n, 0),
                NextValue(reply_i, 0),
                NextState("EAT"),
            ).Else(
                # A read length of 0 is 1024 dwords. The issuer chops it
                # into requests of at most 32.
                NextValue(length, Mux(length == 0, 1024, length)),
                NextValue(is_64, (ftype == _MRD64) | (ftype == _MWR64)),
                NextValue(is_write, (ftype == _MWR32) | (ftype == _MWR64)),
                NextValue(hdr_len, Mux((ftype == _MRD64) | (ftype == _MWR64), 4, 3)),
                NextState("COUNT"),
            ),
        )
        usb.act("COUNT",
            *pipe(True),
            # Tag byte of the second header dword. It stays with this TLP
            # while the next one is parsed.
            tlp_rd.adr.eq(1),
            NextValue(tlp_tag, tlp_rd.dat_r[16:24]),
            If(Mux(is_write, tlp_n != (hdr_len + length), tlp_n != hdr_len),
                NextValue(status, ST_UNSUP),
                NextValue(reply_n, 0),
                NextValue(reply_i, 0),
                NextState("EAT"),
            ).Else(
                NextValue(data_i, 0),
                NextValue(wait, 0),
                NextState("ADDR"),
            ),
        )
        usb.act("ADDR",
            *pipe(True),
            tlp_rd.adr.eq(2),
            If(is_64,
                NextValue(addr[32:64], swapped),
                NextState("ADDRLO"),
            ).Else(
                NextValue(addr, Cat(swapped & ~0b11, Constant(0, 32))),
                NextState("ISSUE"),
            ),
        )
        usb.act("ADDRLO",
            *pipe(True),
            tlp_rd.adr.eq(3),
            NextValue(addr[:32], swapped & ~0b11),
            NextState("ISSUE"),
        )
        usb.act("ISSUE",
            *pipe(True),
            If(is_write,
                NextState("W_WAIT"),
            ).Else(
                NextState("ARM"),
            ),
        )
        # Hand this read to the issuer once the previous TLP has been split.
        # Completions from earlier requests keep flowing.
        usb.act("ARM",
            *pipe(True),
            If(issue_left == 0,
                If(~abort,
                    NextValue(issue_addr, addr),
                    NextValue(issue_left, length),
                    NextValue(issue_tag, tlp_tag),
                    NextValue(issue_frame, uniform),
                ),
                NextValue(need, need + length),
                NextValue(out_en, 1),
                If(got == nwords,
                    NextValue(parsed, 1),
                    NextState("R_WAIT"),
                ).Else(
                    NextValue(tlp_n, 0),
                    NextState("B_LO"),
                ),
            ),
        )
        usb.act("W_WAIT",
            *pipe(True),
            If(abort,
                If(got == nwords,
                    NextValue(parsed, 1),
                    NextState("R_WAIT"),
                ).Else(
                    NextValue(tlp_n, 0),
                    NextState("B_LO"),
                ),
            ).Elif(issue_left == 0,
                NextValue(wr_wait, 0),
                NextState("WR"),
            ),
        )
        usb.act("WR",
            *pipe(False),
            tlp_rd.adr.eq(hdr_len + data_i),
            port.source.valid.eq(1),
            port.source.we.eq(1),
            port.source.dat.eq(tlp_rd.dat_r),
            If(wr_wait == timeout_cycles - 1,
                NextValue(abort, 1),
                NextValue(status, ST_PCIE),
                NextValue(issue_left, 0),
                If(got == nwords,
                    NextValue(parsed, 1),
                    NextState("R_WAIT"),
                ).Else(
                    NextValue(tlp_n, 0),
                    NextState("B_LO"),
                ),
            ).Elif(port.source.ready,
                NextValue(wr_wait, 0),
                If(data_i + 1 == length,
                    If(got == nwords,
                        NextValue(parsed, 1),
                        NextState("R_WAIT"),
                    ).Else(
                        NextValue(tlp_n, 0),
                        NextState("B_LO"),
                    ),
                ).Else(
                    NextValue(data_i, data_i + 1),
                ),
            ).Else(
                NextValue(wr_wait, wr_wait + 1),
            ),
        )
        usb.act("R_WAIT",
            *pipe(True, True),
            If((issue_left == 0) & (outstanding == 0) & (skid_n == 0) &
               (pushed == wire_need) & (~abort | (rst_cnt == 7)),
                If(need == 0,
                    NextValue(reply_n, 0),
                    NextValue(reply_i, 0),
                    NextState("REPLY"),
                ).Else(
                    NextState("R_DRAIN"),
                ),
            ),
        )
        usb.act("R_DRAIN",
            If(sent == wire_need,
                NextValue(out_en, 0),
                NextValue(reply_n, 0),
                NextValue(reply_i, 0),
                NextState("REPLY"),
            ),
        )
        usb.act("RST",
            self.ctrl_rst.eq(rst_cnt < 4),
            port.sink.ready.eq(1),
            If(rst_cnt == 7,
                NextValue(status, ST_PCIE),
                NextValue(reply_n, 0),
                NextValue(reply_i, 0),
                NextState("REPLY"),
            ).Else(
                NextValue(rst_cnt, rst_cnt + 1),
            ),
        )
        usb.act("REPLY",
            reply_valid.eq(1),
            Case(reply_i, {
                0: reply_data.eq(FT_MAGIC),
                1: reply_data.eq(FT_OP_REPLY),
                2: reply_data.eq(cookie),
                3: reply_data.eq(reply_b),
            }),
            If(self.tx_ready,
                If(reply_i < 3,
                    NextValue(reply_i, reply_i + 1),
                ).Elif(reply_n == 0,
                    NextValue(self.busy, 0),
                    NextState("HUNT"),
                ).Else(
                    NextValue(reply_i, 0),
                    NextState("RPAY"),
                ),
            ),
        )
        usb.act("RPAY",
            rep_rd.adr.eq(reply_i),
            reply_data.eq(rep_rd.dat_r),
            reply_valid.eq(1),
            If(self.tx_ready,
                If(reply_i + 1 == reply_n,
                    NextValue(self.busy, 0),
                    NextState("HUNT"),
                ).Else(
                    NextValue(reply_i, reply_i + 1),
                ),
            ),
        )
        # STREAM. The command is cookie, dword count, address low, address high.
        # Up to four reads are outstanding. Completions come back in the order
        # they were issued and the IN pipe drains the FIFO at the same time.
        # A failure still emits the remaining dwords (as zeros) so the host's
        # count stays aligned, then the same REPLY trailer.
        usb.act("S_COOKIE",
            self.rx_ready.eq(1),
            If(self.rx_valid,
                NextValue(cookie, self.rx_data),
                NextValue(need, 0),
                NextValue(extra, 0),
                NextValue(parsed, 0),
                NextValue(abort, 0),
                NextValue(issue_left, 0),
                NextState("S_COUNT"),
            ),
        )
        usb.act("S_COUNT",
            self.rx_ready.eq(1),
            If(self.rx_valid,
                NextValue(scount, self.rx_data[:24]),
                NextValue(bad_count, (self.rx_data == 0) | self.rx_data[0] |
                           (self.rx_data > MAX_STREAM)),
                NextState("S_ADDR0"),
            ),
        )
        usb.act("S_ADDR0",
            self.rx_ready.eq(1),
            If(self.rx_valid,
                NextValue(addr[:32], self.rx_data),
                NextState("S_ADDR1"),
            ),
        )
        usb.act("S_ADDR1",
            self.rx_ready.eq(1),
            If(self.rx_valid,
                NextValue(addr[32:64], self.rx_data),
                NextValue(reply_n, 0),
                NextValue(reply_i, 0),
                If(bad_count | (addr[:3] != 0),
                    NextValue(status, ST_BAD),
                    NextState("REPLY"),
                ).Else(
                    NextValue(left, scount),
                    NextValue(pushed, 0),
                    NextValue(sent, 0),
                    NextValue(data_i, 0),
                    NextValue(out_en, 1),
                    NextValue(outstanding, 0),
                    NextValue(skid_n, 0),
                    NextValue(wait, 0),
                    NextState("S_RUN"),
                ),
            ),
        )
        usb.act("S_RUN",
            issuing.eq(can_issue),
            port.source.valid.eq(can_issue),
            port.source.we.eq(0),
            port.sink.ready.eq(skid_n == 0),
            # One write port, so a completion beat (two dwords) sits in the
            # skid and leaves one dword per cycle. The next beat waits.
            If(port.sink.valid & (skid_n == 0) & (port.sink.err | port.sink.len[0]),
                NextValue(status, ST_PCIE),
                NextValue(rst_cnt, 0),
                NextState("S_RST"),
            ).Elif(skid_n != 0,
                If(sfifo.writable,
                    sfifo.we.eq(1),
                    sfifo.din.eq(skid0),
                    NextValue(skid0, skid1),
                    NextValue(skid_n, skid_n - 1),
                    NextValue(pushed, pushed + 1),
                ),
                If(can_issue & port.source.ready,
                    NextValue(left, left - n_req),
                    NextValue(addr, addr + (n_req << 2)),
                    NextValue(outstanding, outstanding + 1),
                    NextValue(wait, 0),
                ),
            ).Elif(port.sink.valid,
                NextValue(skid0, port.sink.dat[:32]),
                NextValue(skid1, port.sink.dat[32:64]),
                NextValue(skid_n, 2),
                NextValue(wait, 0),
                If(can_issue & port.source.ready,
                    NextValue(left, left - n_req),
                    NextValue(addr, addr + (n_req << 2)),
                    NextValue(outstanding, outstanding + 1
                              - (port.sink.last & port.sink.end)),
                ).Else(
                    NextValue(outstanding, outstanding
                              - (port.sink.last & port.sink.end)),
                ),
            ).Elif(can_issue & port.source.ready,
                NextValue(left, left - n_req),
                NextValue(addr, addr + (n_req << 2)),
                NextValue(outstanding, outstanding + 1),
                NextValue(wait, 0),
            ).Elif((left == 0) & (outstanding == 0) & (pushed == scount),
                NextState("S_DRAIN"),
            ).Elif(outstanding != 0,
                If(wait == timeout_cycles - 1,
                    NextValue(status, ST_PCIE),
                    NextValue(rst_cnt, 0),
                    NextState("S_RST"),
                ).Else(
                    NextValue(wait, wait + 1),
                ),
            ),
        )
        usb.act("S_DRAIN",
            If(sent == scount,
                NextValue(out_en, 0),
                NextValue(reply_n, 0),
                NextValue(reply_i, 0),
                NextState("REPLY"),
            ),
        )
        usb.act("S_RST",
            self.ctrl_rst.eq(rst_cnt < 4),
            port.sink.ready.eq(1),
            If(rst_cnt == 7,
                NextState("S_PAD"),
            ).Else(
                NextValue(rst_cnt, rst_cnt + 1),
            ),
        )
        usb.act("S_PAD",
            If(pushed == scount,
                NextState("S_DRAIN"),
            ).Elif(sfifo.level <= (STREAM_FIFO - 2),
                sfifo.we.eq(1),
                sfifo.din.eq(0),
                NextValue(pushed, pushed + 1),
            ),
        )


class Ft601Tunnel(Module):
    """Idle-path steer in front of the disk engine and the CPU link.

    Logical words on the receive ports and on the CPU transmit port.
    ``disk_active`` is the disk engine's own flag, before ``hold`` masks
    the link grant. While ``hold`` is set the disk pipe stays idle and the
    reply uses the transmit side. Reply words are byte-swapped here so the
    link's own swap cancels and the host copies the USB bytes.
    """

    def __init__(self, endpoint, timeout_cycles=1_000_000, peek_timeout=65_536,
                 gap_timeout_cycles=GAP_TIMEOUT_CYCLES):
        self.port = port = endpoint.crossbar.get_master_port()
        self.submodules.engine = engine = TunnelEngine(port, timeout_cycles,
                                                       gap_timeout_cycles)
        self.requester_id = engine.requester_id
        self.ctrl_rst = engine.ctrl_rst
        self.receiving = engine.receiving

        self.hold = Signal()
        self.rx_data = Signal(32)
        self.rx_valid = Signal()
        self.rx_ready = Signal()
        self.tx_data = Signal(32)
        self.tx_valid = Signal()
        self.tx_ready = Signal()

        self.disk_active = Signal()
        self.disk_at_header = Signal()
        self.disk_rx_data = Signal(32)
        self.disk_rx_valid = Signal()
        self.disk_rx_ready = Signal()

        self.cpu_rx_data = Signal(32)
        self.cpu_rx_valid = Signal()
        self.cpu_rx_ready = Signal()
        self.cpu_tx_data = Signal(32)
        self.cpu_tx_valid = Signal()
        self.cpu_tx_ready = Signal()

        # # #

        divert = Signal()
        saw_busy = Signal()
        held = Signal(32)
        held_v = Signal()
        peek_wait = Signal(max=peek_timeout)
        # Opcode 9: cookie, length, then that many words, all to the CPU.
        reg_seen = Signal()
        reg_have_len = Signal()
        reg_left = Signal(16)

        self.comb += [
            self.hold.eq(divert | engine.busy),
            If(engine.tx_valid,
                # The link swaps every word it sends. Swap first, and the
                # USB bytes are the completion dword.
                self.tx_data.eq(bswap32(engine.tx_data)),
                self.tx_valid.eq(1),
                engine.tx_ready.eq(self.tx_ready),
                self.cpu_tx_ready.eq(0),
            ).Else(
                self.tx_data.eq(self.cpu_tx_data),
                self.tx_valid.eq(self.cpu_tx_valid & ~self.hold),
                engine.tx_ready.eq(0),
                self.cpu_tx_ready.eq(self.tx_ready & ~self.hold),
            ),
        ]

        self.submodules.steer = steer = FSM(reset_state="PASS")

        steer.act("PASS",
            If(held_v,
                If(self.rx_valid,
                    If((self.rx_data == FT_OP_TUNNEL) | (self.rx_data == FT_OP_STREAM),
                        NextValue(divert, 1),
                        self.rx_ready.eq(1),
                        NextValue(held_v, 0),
                        NextValue(held, self.rx_data),
                        NextState("ENG_MAGIC"),
                    ).Elif(self.rx_data == FT_OP_REG,
                        # The whole message goes to the CPU, including while
                        # the disk is waiting for its next header. A 0x77
                        # word inside it is payload, not a disk header.
                        NextValue(divert, 1),
                        self.rx_ready.eq(1),
                        NextValue(held_v, 0),
                        NextValue(held, self.rx_data),
                        NextValue(reg_seen, 0),
                        NextValue(reg_have_len, 0),
                        NextState("CPU_MAGIC"),
                    ).Elif(self.disk_active & ~divert,
                        self.disk_rx_data.eq(held),
                        self.disk_rx_valid.eq(1),
                        If(self.disk_rx_ready,
                            NextValue(held_v, 0),
                        ),
                    ).Else(
                        self.cpu_rx_data.eq(held),
                        self.cpu_rx_valid.eq(1),
                        If(self.cpu_rx_ready,
                            NextValue(held_v, 0),
                        ),
                    ),
                ).Elif(peek_wait == peek_timeout - 1,
                    If(self.disk_active & ~divert,
                        self.disk_rx_data.eq(held),
                        self.disk_rx_valid.eq(1),
                        If(self.disk_rx_ready,
                            NextValue(held_v, 0),
                            NextValue(peek_wait, 0),
                        ),
                    ).Else(
                        self.cpu_rx_data.eq(held),
                        self.cpu_rx_valid.eq(1),
                        If(self.cpu_rx_ready,
                            NextValue(held_v, 0),
                            NextValue(peek_wait, 0),
                        ),
                    ),
                ).Else(
                    NextValue(peek_wait, peek_wait + 1),
                ),
            ).Else(
                NextValue(peek_wait, 0),
                If(self.disk_active & self.disk_at_header & ~divert &
                   self.rx_valid & (self.rx_data == FT_MAGIC),
                    NextValue(held, self.rx_data),
                    NextValue(held_v, 1),
                    self.rx_ready.eq(1),
                ).Elif(self.disk_active & ~divert,
                    self.disk_rx_data.eq(self.rx_data),
                    self.disk_rx_valid.eq(self.rx_valid),
                    self.rx_ready.eq(self.disk_rx_ready),
                ).Elif(self.rx_valid & (self.rx_data == FT_MAGIC),
                    NextValue(held, self.rx_data),
                    NextValue(held_v, 1),
                    self.rx_ready.eq(1),
                ).Elif(self.rx_valid & (self.rx_data == FT_PAD),
                    self.rx_ready.eq(1),
                ).Else(
                    self.cpu_rx_data.eq(self.rx_data),
                    self.cpu_rx_valid.eq(self.rx_valid),
                    self.rx_ready.eq(self.cpu_rx_ready),
                ),
            ),
        )
        steer.act("ENG_MAGIC",
            engine.take.eq(1),
            engine.rx_data.eq(FT_MAGIC),
            engine.rx_valid.eq(1),
            If(engine.rx_ready,
                NextState("ENG_OP"),
            ),
        )
        steer.act("ENG_OP",
            engine.take.eq(1),
            engine.rx_data.eq(held),
            engine.rx_valid.eq(1),
            If(engine.rx_ready,
                NextState("ENG_REST"),
            ),
        )
        steer.act("ENG_REST",
            engine.take.eq(1),
            engine.rx_data.eq(self.rx_data),
            engine.rx_valid.eq(self.rx_valid),
            self.rx_ready.eq(engine.rx_ready),
            If(engine.busy,
                NextValue(saw_busy, 1),
            ),
            If(saw_busy & ~engine.busy & engine.in_hunt,
                NextValue(divert, 0),
                NextValue(saw_busy, 0),
                NextState("PASS"),
            ),
        )
        steer.act("CPU_MAGIC",
            self.cpu_rx_data.eq(FT_MAGIC),
            self.cpu_rx_valid.eq(1),
            If(self.cpu_rx_ready,
                NextState("CPU_OP"),
            ),
        )
        steer.act("CPU_OP",
            self.cpu_rx_data.eq(held),
            self.cpu_rx_valid.eq(1),
            If(self.cpu_rx_ready,
                NextState("CPU_REST"),
            ),
        )
        steer.act("CPU_REST",
            self.cpu_rx_data.eq(self.rx_data),
            self.cpu_rx_valid.eq(self.rx_valid),
            self.rx_ready.eq(self.cpu_rx_ready),
            If(self.rx_valid & self.cpu_rx_ready,
                If(~reg_have_len,
                    If(~reg_seen,
                        NextValue(reg_seen, 1),
                    ).Elif(self.rx_data == 0,
                        NextValue(divert, 0),
                        NextState("PASS"),
                    ).Else(
                        NextValue(reg_have_len, 1),
                        NextValue(reg_left, self.rx_data[0:16]),
                    ),
                ).Elif(reg_left == 1,
                    NextValue(divert, 0),
                    NextState("PASS"),
                ).Else(
                    NextValue(reg_left, reg_left - 1),
                ),
            ),
        )
