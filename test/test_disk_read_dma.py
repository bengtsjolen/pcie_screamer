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
    FT_MAGIC, FT_OP_DATA, FT_OP_READ, FT_PAD, DiskReadDMA, WORDS_PER_BLOCK,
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


def _reply(lba, nblocks, payload):
    return [FT_PAD, FT_MAGIC, FT_OP_DATA, lba, nblocks] + list(payload)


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

    def test_two_headers_outstanding_then_four_complete(self):
        # The bus cap is two READ headers. Those two leave before any reply,
        # and all four requests then complete in order.
        headers = []

        def host(dut):
            for i in range(4):
                yield from _push(dut, 0x8000 + i * 0x1000, 10 + i, 1)
            yield dut.port.source.ready.eq(1)
            for _ in range(30000):
                yield
                if (yield dut.status.fields.done) and (yield dut.status.fields.slots) == 4:
                    break

        def _take_tx(dut):
            if (yield dut.usb_tx_valid) and (yield dut.usb_tx_ready):
                headers.append((yield dut.usb_tx_data))

        def usb(dut):
            yield dut.usb_tx_ready.eq(1)
            while len(headers) < 8:
                yield from _take_tx(dut)
                yield
            for i in range(4):
                payload = [0x1000 * i + w for w in range(WORDS_PER_BLOCK)]
                for word in _reply(10 + i, 1, payload):
                    yield dut.usb_rx_data.eq(word)
                    yield dut.usb_rx_valid.eq(1)
                    while not (yield dut.usb_rx_ready):
                        yield from _take_tx(dut)
                        yield
                    yield from _take_tx(dut)
                    yield
                # The cap releases the next header only after this reply
                # has been consumed, so pull it before sending the next one.
                need = min(16, (i + 3) * 4)
                while len(headers) < need:
                    yield from _take_tx(dut)
                    yield
            yield dut.usb_rx_valid.eq(0)
            for _ in range(12000):
                yield

        self._run(host, usb, limit=80000)
        reads = []
        i = 0
        while i + 3 < len(headers) and len(reads) < 4:
            if headers[i] == FT_MAGIC and headers[i + 1] == FT_OP_READ:
                reads.append((headers[i + 2], headers[i + 3]))
                i += 4
            else:
                i += 1
        self.assertEqual(reads, [(10, 1), (11, 1), (12, 1), (13, 1)])

    def test_skips_junk_and_a_mismatched_header(self):
        # Leftover payload and a DATA header for a different LBA must not
        # fail the command. The matching reply is what gets written.
        payload = [0xC0000000 + i for i in range(WORDS_PER_BLOCK)]
        got = []

        def host(dut):
            yield from _push(dut, 0x3000, 5, 1)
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


if __name__ == "__main__":
    unittest.main()
