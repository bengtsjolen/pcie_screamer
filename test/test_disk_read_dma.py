#
# DiskReadDMA: four outstanding FT601 reads, posted as 128-byte Memory Writes.

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from migen import *
from litex.soc.interconnect import stream
from litepcie.common import request_layout, completion_layout

from gateware.disk_read_dma import (
    FT_MAGIC, FT_OP_DATA, FT_OP_END, FT_OP_READ, FT_PAD, DiskReadDMA,
    SLOTS, WORDS_PER_BLOCK,
)


class _MockPort:
    def __init__(self, data_width, address_width):
        self.source  = stream.Endpoint(request_layout(data_width, address_width))
        self.sink    = stream.Endpoint(completion_layout(data_width))
        self.channel = 0


class _MockCrossbar:
    def __init__(self):
        self.port = None

    def get_master_port(self, **kwargs):
        self.port = _MockPort(64, 64)
        return self.port


class _MockEndpoint:
    def __init__(self):
        self.crossbar = _MockCrossbar()


def _csr_write(csr, value):
    yield csr.storage.eq(value)
    yield csr.re.eq(1)
    yield
    yield csr.re.eq(0)


def _push(dut, addr, lba, nblocks):
    yield dut.addr_lo.storage.eq(addr & 0xffffffff)
    yield dut.addr_hi.storage.eq((addr >> 32) & 0xffffffff)
    yield dut.lba.storage.eq(lba)
    yield dut.nblocks.storage.eq(nblocks)
    yield from _csr_write(dut.push, 1)


def _flush(dut):
    yield from _csr_write(dut.flush, 1)


def _bswap(word):
    return (((word & 0xff) << 24) | ((word & 0xff00) << 8) |
            ((word >> 8) & 0xff00) | ((word >> 24) & 0xff))


def _reply(lba, nblocks, payload):
    # What the link delivers for a file-order image: the header is logical,
    # and each payload word is byte-reversed. The engine swaps the payload.
    return [FT_PAD, FT_MAGIC, FT_OP_DATA, lba, nblocks] + [_bswap(w) for w in payload]


class TestDiskReadDMA(unittest.TestCase):
    def _run(self, host, usb, limit=20000):
        self.ep = _MockEndpoint()
        dut = DiskReadDMA(self.ep, timeout_cycles=500)
        dut.requester_id_value = 0x1234
        self.dut = dut

        def tie_id():
            yield dut.requester_id.eq(0x1234)
            for _ in range(limit):
                yield

        run_simulation(dut, [host(dut), usb(dut), tie_id()], vcd_name=None)

    def test_one_block_round_trip(self):
        payload = [0xA0000000 + i for i in range(WORDS_PER_BLOCK)]
        got = []

        def host(dut):
            yield from _push(dut, 0x2000, 5, 1)
            yield from _flush(dut)
            yield dut.port.source.ready.eq(1)
            for _ in range(8000):
                if (yield dut.port.source.valid):
                    got.append((
                        (yield dut.port.source.adr),
                        (yield dut.port.source.len),
                        (yield dut.port.source.first),
                        (yield dut.port.source.last),
                        (yield dut.port.source.dat) & 0xffffffffffffffff,
                        (yield dut.port.source.req_id),
                    ))
                if (yield dut.status.fields.done) and not (yield dut.status.fields.busy):
                    if len(got) > 10:
                        break
                yield

        def usb(dut):
            # Hold the write FIFO unready, then accept. Every header word
            # must still arrive exactly once.
            yield dut.usb_tx_ready.eq(0)
            for _ in range(8):
                yield
            yield dut.usb_tx_ready.eq(1)
            hdr = []
            for _ in range(40):
                if (yield dut.usb_tx_valid) and (yield dut.usb_tx_ready):
                    hdr.append((yield dut.usb_tx_data))
                if len(hdr) == 4:
                    break
                yield
            self.assertEqual(FT_OP_READ, 2)
            self.assertEqual(hdr, [FT_MAGIC, FT_OP_READ, 5, 1])
            for word in _reply(5, 1, payload):
                yield dut.usb_rx_data.eq(word)
                yield dut.usb_rx_valid.eq(1)
                while not (yield dut.usb_rx_ready):
                    yield
                yield
            yield dut.usb_rx_valid.eq(0)
            for _ in range(4000):
                yield

        self._run(host, usb)
        data = []
        base = None
        for adr, length, first, last, dat, req in got:
            self.assertEqual(req, 0x1234)
            self.assertLessEqual(length, 32)
            self.assertEqual(length % 2, 0 if length != 1 else 1)
            end = adr + length * 4
            self.assertEqual(adr >> 12, (end - 1) >> 12)
            if base is None:
                base = adr
            if length == 1:
                self.assertEqual(first, 1)
                self.assertEqual(last, 1)
                data.append(dat & 0xffffffff)
            else:
                # Beats are reconstructed by the order they were accepted.
                # The engine emits one beat per two dwords, first on the
                # first beat and last on the last.
                data.append(dat & 0xffffffff)
                data.append((dat >> 32) & 0xffffffff)
        self.assertEqual(base, 0x2000)
        self.assertEqual(data, payload)

    def test_page_split_and_odd_tail(self):
        # One dword sits at the end of a page, then the rest on the next page.
        n = WORDS_PER_BLOCK
        payload = [0xB0000000 + i for i in range(n)]
        got = []

        def host(dut):
            yield from _push(dut, 0x0ffc, 1, 1)
            yield from _flush(dut)
            yield dut.port.source.ready.eq(1)
            for _ in range(8000):
                if (yield dut.port.source.valid):
                    got.append(((yield dut.port.source.adr),
                                (yield dut.port.source.len),
                                (yield dut.port.source.dat) & 0xffffffffffffffff))
                if len(got) > 4 and (yield dut.status.fields.done):
                    break
                yield

        def usb(dut):
            yield dut.usb_tx_ready.eq(1)
            seen = 0
            while seen < 4:
                if (yield dut.usb_tx_valid):
                    seen += 1
                yield
            for word in _reply(1, 1, payload):
                yield dut.usb_rx_data.eq(word)
                yield dut.usb_rx_valid.eq(1)
                while not (yield dut.usb_rx_ready):
                    yield
                yield
            yield dut.usb_rx_valid.eq(0)
            for _ in range(4000):
                yield

        self._run(host, usb)
        self.assertEqual(got[0][0], 0x0ffc)
        self.assertEqual(got[0][1], 1)
        data = []
        for adr, length, dat in got:
            end = adr + length * 4
            self.assertEqual(adr >> 12, (end - 1) >> 12)
            if length == 1:
                data.append(dat & 0xffffffff)
            else:
                # Each accepted beat of a multi-dword TLP carries two dwords,
                # but the monitor records one entry per beat. A 32-dword TLP
                # is 16 beats, all with the same address and length. Collapse
                # those below by walking beats separately — here each `got`
                # entry is one beat, and a multi-beat TLP repeats adr/len.
                data.append(dat & 0xffffffff)
                if length != 1:
                    data.append((dat >> 32) & 0xffffffff)
        self.assertEqual(data, payload)

    def test_batch_headers_leave_before_any_reply(self):
        # One flush sends every READ and then END, before a single payload
        # word is accepted. The replies still complete in order.
        headers = []

        def host(dut):
            for i in range(4):
                yield from _push(dut, 0x8000 + i * 0x1000, 10 + i, 1)
            yield from _flush(dut)
            yield dut.port.source.ready.eq(1)
            for _ in range(40000):
                yield
                if ((yield dut.status.fields.done) and
                        (yield dut.status.fields.slots) == SLOTS):
                    break

        def usb(dut):
            yield dut.usb_tx_ready.eq(1)
            while len(headers) < 20:
                if (yield dut.usb_tx_valid) and (yield dut.usb_tx_ready):
                    headers.append((yield dut.usb_tx_data))
                yield
            for i in range(4):
                payload = [0x1000 * i + w for w in range(WORDS_PER_BLOCK)]
                for word in _reply(10 + i, 1, payload):
                    yield dut.usb_rx_data.eq(word)
                    yield dut.usb_rx_valid.eq(1)
                    while not (yield dut.usb_rx_ready):
                        yield
                    yield
            yield dut.usb_rx_valid.eq(0)
            for _ in range(20000):
                yield

        self._run(host, usb, limit=100000)
        self.assertEqual(FT_OP_END, 5)
        reads = []
        i = 0
        while i + 3 < len(headers):
            if headers[i] == FT_MAGIC and headers[i + 1] == FT_OP_READ:
                reads.append((headers[i + 2], headers[i + 3]))
                i += 4
            elif headers[i] == FT_MAGIC and headers[i + 1] == FT_OP_END:
                self.assertEqual(headers[i + 2], 4)
                self.assertEqual(i, 16)
                break
            else:
                i += 1
        self.assertEqual(reads, [(10, 1), (11, 1), (12, 1), (13, 1)])

    def _transfer(self, groups, ready_odds, valid_odds, seed=1):
        """Run commands through the engine the way the firmware does.

        `groups` is one list of chunks [(addr, lba, nblocks)] per command.
        Each command is pushed and flushed once the engine accepts it, and a
        push waits for a free slot. The USB side answers every header burst
        when its END arrives. The PCIe port is ready, and the USB side has a
        word, with the given probabilities per cycle.

        TLP framing is checked beat by beat, and the memory the posted writes
        built must be exactly the payloads. Returns the cycle of every beat.
        """
        import random
        rng = random.Random(seed)
        mem = {}
        beat_cycles = []
        replies = []        # words still to be sent to the engine
        state = {"pushed": False, "done": False}

        def payload(lba, nblocks):
            return [((lba & 0xfff) << 20) | i for i in range(nblocks * WORDS_PER_BLOCK)]

        def driver(dut):
            for chunks in groups:
                while not (yield dut.status.fields.accept):
                    yield
                for addr, lba, nblocks in chunks:
                    while (yield dut.status.fields.slots) == 0:
                        yield
                    yield from _push(dut, addr, lba, nblocks)
                    yield
                yield from _flush(dut)
                yield
            state["pushed"] = True

        def monitor(dut):
            tlp = None      # (adr, len, beats seen) of the TLP in progress
            for cycle in range(400000):
                valid = (yield dut.port.source.valid)
                ready = (yield dut.port.source.ready)
                if valid and ready:
                    adr = (yield dut.port.source.adr)
                    length = (yield dut.port.source.len)
                    first = (yield dut.port.source.first)
                    last = (yield dut.port.source.last)
                    dat = (yield dut.port.source.dat)
                    if tlp is None:
                        self.assertEqual(first, 1)
                        self.assertTrue(length == 1 or (length % 2 == 0 and 2 <= length <= 32))
                        self.assertEqual(adr % 4, 0)
                        self.assertEqual(adr >> 12, (adr + 4 * length - 1) >> 12)
                        tlp = (adr, length, 0)
                    else:
                        self.assertEqual(first, 0)
                        self.assertEqual((adr, length), tlp[:2])
                    seen = tlp[2]
                    words = [dat & 0xffffffff] if length == 1 else [
                        dat & 0xffffffff, (dat >> 32) & 0xffffffff]
                    for k, word in enumerate(words):
                        at = adr + 4 * (2 * seen + k)
                        self.assertNotIn(at, mem)
                        mem[at] = word
                    seen += 1
                    done = seen == max(1, length // 2)
                    self.assertEqual(last, int(done))
                    tlp = None if done else (adr, length, seen)
                    beat_cycles.append(cycle)
                if state["pushed"] and not (yield dut.status.fields.busy):
                    self.assertEqual((yield dut.status.fields.error), 0)
                    self.assertIsNone(tlp)
                    state["done"] = True
                    break
                yield dut.port.source.ready.eq(int(rng.random() < ready_odds))
                yield

        def usb_tx(dut):
            yield dut.usb_tx_ready.eq(1)
            words = []
            while not state["done"]:
                if (yield dut.usb_tx_valid):
                    words.append((yield dut.usb_tx_data))
                    if len(words) == 4:
                        self.assertEqual(words[0], FT_MAGIC)
                        if words[1] == FT_OP_READ:
                            lba, nblocks = words[2], words[3]
                            pending.append(_reply(lba, nblocks, payload(lba, nblocks)))
                        else:
                            self.assertEqual(words[1], FT_OP_END)
                            self.assertEqual(words[2], len(pending))
                            for reply in pending:
                                replies.extend(reply)
                            del pending[:]
                        words = []
                yield

        pending = []

        def usb_rx(dut):
            while not state["done"]:
                if not replies or rng.random() >= valid_odds:
                    yield dut.usb_rx_valid.eq(0)
                    yield
                    continue
                yield dut.usb_rx_data.eq(replies.pop(0))
                yield dut.usb_rx_valid.eq(1)
                yield
                while not (yield dut.usb_rx_ready):
                    yield
            yield dut.usb_rx_valid.eq(0)

        self.ep = _MockEndpoint()
        dut = DiskReadDMA(self.ep, timeout_cycles=500)
        run_simulation(dut, [driver(dut), monitor(dut), usb_tx(dut), usb_rx(dut)],
                       vcd_name=None)
        self.assertTrue(state["done"])
        want = {}
        for chunks in groups:
            for addr, lba, nblocks in chunks:
                for i, word in enumerate(payload(lba, nblocks)):
                    want[addr + 4 * i] = word
        self.assertEqual(mem, want)
        return beat_cycles

    # Whole pages, a page tail, an address that is 4 mod 8 (one-dword TLPs),
    # one dword before a page boundary, and a full 4 KiB chunk.
    MIXED = [
        (0x10000, 8, 4), (0x10800, 12, 4),
        (0x21e00, 16, 1),
        (0x30004, 20, 2),
        (0x40ffc, 24, 1),
        (0x51000, 32, 8),
    ]

    def test_every_dword_lands_once_with_no_stalls(self):
        self._transfer([self.MIXED], 1.0, 1.0)

    def test_every_dword_lands_once_under_backpressure(self):
        # The port and the USB side stall independently and at random, so
        # the two halves of a beat arrive in every relative order.
        for seed, (ready, valid) in enumerate([(0.5, 0.5), (0.9, 0.3), (0.3, 0.9), (0.2, 1.0)]):
            self._transfer([self.MIXED], ready, valid, seed=seed)

    def test_a_beat_costs_two_cycles_when_nothing_stalls(self):
        # 2 KiB is 16 TLPs of 16 beats. Two cycles a beat and two a TLP.
        cycles = self._transfer([[(0x10000, 8, 4)]], 1.0, 1.0)
        self.assertEqual(len(cycles), 256)
        self.assertLessEqual(cycles[-1] - cycles[0], 256 * 2 + 16 * 2)

    def test_more_commands_than_slots_wait_their_turn(self):
        # Five commands of eighteen chunks do not fit the queue. The later
        # ones are pushed as the first retire, and nothing is lost.
        groups = [[(0x100000 * (c + 1) + 0x200 * i, 100 * c + i, 1) for i in range(18)]
                  for c in range(5)]
        self.assertGreater(sum(len(g) for g in groups), SLOTS)
        self._transfer(groups, 0.7, 0.8)

    def test_eight_commands_of_whole_pages(self):
        # What the firmware does by default: 4 KiB chunks, and every header
        # burst leaves before the first payload comes back.
        groups = [[(0x100000 * (c + 1) + 0x1000 * i, 64 * c + 8 * i, 8) for i in range(2)]
                  for c in range(8)]
        self._transfer(groups, 0.8, 0.9)

    def test_a_full_queue_reports_no_room_and_then_all_of_it(self):
        # The free count has to hold SLOTS itself, or an empty queue reads
        # as a full one.
        seen = {}

        def host(dut):
            seen["empty"] = (yield dut.status.fields.slots)
            for i in range(SLOTS):
                yield from _push(dut, 0x1000 * (i + 1), i, 1)
            yield
            seen["full"] = (yield dut.status.fields.slots)
            # One more is ignored, not wrapped onto the first.
            yield from _push(dut, 0xdead000, 999, 1)
            yield
            seen["over"] = (yield dut.status.fields.slots)
            yield from _csr_write(dut.cancel, 1)
            for _ in range(4):
                yield
            seen["cancelled"] = (yield dut.status.fields.slots)

        def usb(dut):
            yield

        self._run(host, usb, limit=10)
        self.assertEqual(seen, {"empty": SLOTS, "full": 0, "over": 0, "cancelled": SLOTS})

    def _bench(self, host, reply_for, ready=lambda cycle: 1, limit=40000):
        """A host generator against a USB side that answers each burst.

        `reply_for(lba, nblocks)` is the list of words sent for a READ once
        its END has arrived, or None for no answer. `ready(cycle)` is the
        PCIe port's ready. Returns every packet the port took as
        [address, dwords, [words]], and every USB word the engine sent.

        Framing is checked on every beat, and the engine must say it is
        busy for as long as a packet is open or on offer.
        """
        tlps = []
        sent = []
        replies = []
        state = {"stop": False}

        def run(dut):
            yield from host(dut)
            state["stop"] = True

        def monitor(dut):
            tlp = None
            for cycle in range(limit):
                if state["stop"]:
                    break
                valid = (yield dut.port.source.valid)
                if valid or tlp is not None:
                    self.assertEqual((yield dut.status.fields.busy), 1)
                if valid and (yield dut.port.source.ready):
                    adr = (yield dut.port.source.adr)
                    length = (yield dut.port.source.len)
                    dat = (yield dut.port.source.dat)
                    if tlp is None:
                        self.assertEqual((yield dut.port.source.first), 1)
                        tlp = [adr, length, []]
                        tlps.append(tlp)
                    else:
                        self.assertEqual((yield dut.port.source.first), 0)
                        self.assertEqual([adr, length], tlp[:2])
                    tlp[2].append(dat & 0xffffffff)
                    if length != 1:
                        tlp[2].append((dat >> 32) & 0xffffffff)
                    closed = len(tlp[2]) == length
                    self.assertEqual((yield dut.port.source.last), int(closed))
                    if closed:
                        tlp = None
                yield dut.port.source.ready.eq(ready(cycle))
                yield
            self.assertTrue(state["stop"], "the host side did not finish")
            self.assertIsNone(tlp)

        def usb_tx(dut):
            yield dut.usb_tx_ready.eq(1)
            pending = []
            at = 0
            while not state["stop"]:
                if (yield dut.usb_tx_valid):
                    sent.append((yield dut.usb_tx_data))
                while at + 4 <= len(sent):
                    if sent[at] != FT_MAGIC:
                        at += 1
                        continue
                    if sent[at + 1] == FT_OP_READ:
                        pending.append(reply_for(sent[at + 2], sent[at + 3]))
                    elif sent[at + 1] == FT_OP_END:
                        for reply in pending:
                            replies.extend(reply or [])
                        del pending[:]
                    at += 4
                yield

        def usb_rx(dut):
            while not state["stop"]:
                if not replies:
                    yield dut.usb_rx_valid.eq(0)
                    yield
                    continue
                yield dut.usb_rx_data.eq(replies.pop(0))
                yield dut.usb_rx_valid.eq(1)
                yield
                while not (yield dut.usb_rx_ready) and not state["stop"]:
                    yield
            yield dut.usb_rx_valid.eq(0)

        self.ep = _MockEndpoint()
        dut = DiskReadDMA(self.ep, timeout_cycles=500)
        run_simulation(dut, [run(dut), monitor(dut), usb_tx(dut), usb_rx(dut)],
                       vcd_name=None)
        return tlps, sent

    @staticmethod
    def _until(dut, field, value, limit):
        """Wait for a status field. Returns the cycles it took, or None."""
        for cycle in range(limit):
            if (yield getattr(dut.status.fields, field)) == value:
                return cycle
            yield
        return None

    def _one_block(self, dut, addr, lba):
        """Push one block and wait for it. Returns (busy, error, done)."""
        yield from _push(dut, addr, lba, 1)
        yield from _flush(dut)
        yield
        yield from self._until(dut, "busy", 0, 3000)
        yield       # `done` follows the queue emptying by a cycle
        return ((yield dut.status.fields.busy), (yield dut.status.fields.error),
                (yield dut.status.fields.done))

    def test_a_command_after_a_receive_timeout_still_works(self):
        # The first command is never answered. The engine gives up on it,
        # and the next one must be served like any other. The wait used to
        # stay used up, which failed every command after the first timeout.
        payload = [0xD0000000 + i for i in range(WORDS_PER_BLOCK)]
        seen = {}

        def host(dut):
            yield from _push(dut, 0x3000, 5, 1)
            yield from _flush(dut)
            seen["gave up after"] = yield from self._until(dut, "error", 1, 2000)
            seen["first"] = ((yield dut.status.fields.busy), (yield dut.fault0.fields.taken),
                             (yield dut.faults.status))
            yield from _csr_write(dut.cancel, 1)
            for _ in range(50):
                yield
            for lba in (9, 10, 11):
                seen[lba] = yield from self._one_block(dut, 0x1000 * lba, lba)
            seen["faults"] = (yield dut.faults.status)
            seen["words"] = (yield dut.words.status)
            # The record is of the first fault and does not move after it.
            seen["record"] = ((yield dut.fault0.fields.count), (yield dut.fault1.fields.rx),
                              (yield dut.fault1.fields.pay_left), (yield dut.fault2.fields.words))

        tlps, sent = self._bench(host, lambda lba, n: None if lba == 5 else _reply(lba, n, payload))
        self.assertGreaterEqual(seen["gave up after"], 500)
        self.assertEqual(seen["first"], (0, 1, 1))
        for lba in (9, 10, 11):
            self.assertEqual(seen[lba], (0, 0, 1), lba)
        self.assertEqual(seen["faults"], 1)
        self.assertEqual(seen["words"], 3 * (5 + WORDS_PER_BLOCK))
        # One chunk was queued, the parser was hunting, and nothing had come.
        self.assertEqual(seen["record"], (1, 0b00001, 0, 0))
        self.assertEqual([t[0] for t in tlps], [0x1000 * lba + 0x80 * i
                                                for lba in (9, 10, 11) for i in range(4)])
        self.assertEqual([w for t in tlps for w in t[2]], payload * 3)
        # Every burst after the fault is a whole one: header, then END.
        self.assertEqual(sent[8:], [w for lba in (9, 10, 11) for w in
                                    (FT_MAGIC, FT_OP_READ, lba, 1, FT_MAGIC, FT_OP_END, 1, 0)])

    def test_a_reply_that_stops_inside_a_packet_still_ends_the_packet(self):
        # Five payload words arrive and then nothing. Two beats of the first
        # packet are out and the third is half assembled when the engine
        # gives up. The packet is finished anyway, busy holds until it is,
        # and the next command starts a packet of its own.
        import random
        rng = random.Random(7)
        payload = [0xE0000000 + i for i in range(WORDS_PER_BLOCK)]
        seen = {}

        def host(dut):
            yield from _push(dut, 0x3000, 5, 1)
            yield from _flush(dut)
            yield from self._until(dut, "error", 1, 4000)
            seen["record"] = ((yield dut.fault1.fields.rx), (yield dut.fault1.fields.pay_left),
                              (yield dut.fault2.fields.words), (yield dut.fault3.status),
                              (yield dut.fault4.status))
            yield from _csr_write(dut.cancel, 1)
            seen["closing took"] = yield from self._until(dut, "busy", 0, 400)
            seen["second"] = yield from self._one_block(dut, 0x7000, 9)

        def reply_for(lba, n):
            reply = _reply(lba, n, payload)
            return reply[:5 + 5] if lba == 5 else reply

        tlps, _ = self._bench(host, reply_for, ready=lambda cycle: int(rng.random() < 0.3))
        # Inside the payload of LBA 5 with 123 words owed. Ten words had come:
        # the pad, the header and five of the payload.
        self.assertEqual(seen["record"], (0b10000, WORDS_PER_BLOCK - 5, 10, 5, 5))
        self.assertGreater(seen["closing took"], 0)
        self.assertEqual(seen["second"], (0, 0, 1))
        self.assertEqual(tlps[0][:2], [0x3000, 32])
        self.assertEqual(tlps[0][2][:4], payload[:4])
        self.assertEqual(len(tlps[0][2]), 32)
        self.assertEqual([t[0] for t in tlps[1:]], [0x7000 + 0x80 * i for i in range(4)])
        self.assertEqual([w for t in tlps[1:] for w in t[2]], payload)

    def test_a_cancel_with_the_first_beat_on_offer_still_sends_the_packet(self):
        # The port has seen the first beat but not taken it. Withdrawing it
        # would leave the crossbar granted to a packet that never comes.
        payload = [0xF0000000 + i for i in range(WORDS_PER_BLOCK)]
        seen = {}
        gate = {"open": False}

        def host(dut):
            yield from _push(dut, 0x3000, 5, 1)
            yield from _flush(dut)
            for _ in range(2000):
                if (yield dut.port.source.valid):
                    break
                yield
            for _ in range(300):    # the whole block is in the FIFO by now
                yield
            yield from _csr_write(dut.cancel, 1)
            for _ in range(20):
                yield
            seen["held"] = ((yield dut.status.fields.busy), (yield dut.port.source.valid),
                            (yield dut.status.fields.slots))
            gate["open"] = True
            yield from self._until(dut, "busy", 0, 400)
            seen["second"] = yield from self._one_block(dut, 0x7000, 9)

        tlps, _ = self._bench(host, lambda lba, n: _reply(lba, n, payload),
                              ready=lambda cycle: int(gate["open"]))
        self.assertEqual(seen["held"], (1, 1, SLOTS))
        self.assertEqual(seen["second"], (0, 0, 1))
        self.assertEqual(tlps[0][:2], [0x3000, 32])
        self.assertEqual(len(tlps[0][2]), 32)
        self.assertEqual([t[0] for t in tlps[1:]], [0x7000 + 0x80 * i for i in range(4)])
        self.assertEqual([w for t in tlps[1:] for w in t[2]], payload)

    def test_skips_junk_and_a_mismatched_header(self):
        # Leftover payload and a DATA header for a different LBA must not
        # fail the command. The matching reply is what gets written.
        payload = [0xC0000000 + i for i in range(WORDS_PER_BLOCK)]
        got = []

        def host(dut):
            yield from _push(dut, 0x3000, 5, 1)
            yield from _flush(dut)
            yield dut.port.source.ready.eq(1)
            for _ in range(12000):
                if (yield dut.port.source.valid):
                    length = (yield dut.port.source.len)
                    dat = (yield dut.port.source.dat)
                    got.append(dat & 0xffffffff)
                    if length != 1:
                        got.append((dat >> 32) & 0xffffffff)
                busy = (yield dut.status.fields.busy)
                done = (yield dut.status.fields.done)
                error = (yield dut.status.fields.error)
                if done and not busy and len(got) >= WORDS_PER_BLOCK:
                    self.assertEqual(error, 0)
                    break
                yield

        def usb(dut):
            yield dut.usb_tx_ready.eq(1)
            seen = 0
            while seen < 4:
                if (yield dut.usb_tx_valid):
                    seen += 1
                yield
            junk = [
                0x11111111, 0x22222222,
                FT_MAGIC, 0xDEADBEEF,
                FT_MAGIC, FT_OP_DATA, 99, 1, 0x33333333, 0x44444444,
            ]
            for word in junk + _reply(5, 1, payload):
                yield dut.usb_rx_data.eq(word)
                yield dut.usb_rx_valid.eq(1)
                while not (yield dut.usb_rx_ready):
                    yield
                yield
            yield dut.usb_rx_valid.eq(0)
            for _ in range(8000):
                yield

        self._run(host, usb, limit=30000)
        self.assertEqual(got, payload)


    def test_default_timeout_covers_slow_host_stall(self):
        dut = DiskReadDMA(_MockEndpoint())
        self.assertGreaterEqual(dut.timeout_cycles, 100_000_000)


if __name__ == "__main__":
    unittest.main()
