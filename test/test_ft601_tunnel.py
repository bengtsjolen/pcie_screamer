#
# Tunnel: a PCILeech memory TLP on the idle FT601 stream becomes one
# crossbar request, and the completion comes back as a REPLY. A disk
# header still reaches the disk engine. HELLO still reaches the CPU.

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "software"))

from migen import *
from litex.soc.interconnect import stream
from litepcie.common import request_layout, completion_layout

from gateware.ft601_tunnel import (
    FT_OP_REPLY, FT_OP_STREAM, FT_OP_TUNNEL, ST_OK, ST_PCIE, Ft601Tunnel)
from gateware.ft601_link import FT601CpuLink
from gateware.disk_read_dma import FT_MAGIC, FT_PAD
from litex.soc.cores.usb_fifo import phy_description
from nvme_ft601_server import pcileech_beats, tlp_mrd, tlp_mwr, _bswap32


def _records(payload, tag, bytecount, lower):
    """Logical words of one 32-dword completion, the shape the tunnel emits."""
    h0 = _bswap32((0x4A << 24) | 32)
    h1 = _bswap32(bytecount & 0xFFF)
    h2 = _bswap32(((tag & 0xFF) << 8) | (lower & 0x7F))
    words = [0xE0000008, h0, h1, h2, *payload[:4]]
    rest = list(payload[4:])
    while rest:
        status = 0xE4000000 if len(rest) <= 7 else 0xE0000000
        words.append(status)
        words.extend(rest[:7])
        rest = rest[7:]
    return words


class _MockPort:
    def __init__(self, data_width, address_width):
        self.source = stream.Endpoint(request_layout(data_width, address_width))
        self.sink = stream.Endpoint(completion_layout(data_width))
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


def _run(dut, generators):
    run_simulation(dut, generators)


def _send(dut, words):
    """One PHY word per handshake. Valid drops before the next word."""
    for word in words:
        yield dut.rx_data.eq(word)
        yield dut.rx_valid.eq(1)
        yield
        while not (yield dut.rx_ready):
            yield
        yield dut.rx_valid.eq(0)
        yield


def _to_link(words):
    """Byte order handed to the link. The link swaps it back to the dword."""
    out = []
    for word in words:
        word &= 0xFFFFFFFF
        out.append(((word & 0xFF) << 24) | (((word >> 8) & 0xFF) << 16) |
                    (((word >> 16) & 0xFF) << 8) | (word >> 24))
    return out


def _beats(valid, ready, data, into, cycles):
    """Every cycle both valid and ready are high is one accepted word."""
    for _ in range(cycles):
        if (yield valid) and (yield ready):
            into.append((yield data))
        yield


class TestFt601Tunnel(unittest.TestCase):
    def setUp(self):
        self.ep = _MockEndpoint()
        self.dut = Ft601Tunnel(self.ep, timeout_cycles=200, peek_timeout=30)

    def _collect(self, signal_valid, signal_data, into, cycles=4000):
        dut = self.dut
        for _ in range(cycles):
            if (yield signal_valid):
                into.append((yield signal_data))
            yield

    def test_hello_reaches_the_cpu_and_pads_do_not(self):
        dut = self.dut
        cpu = []
        hello = [FT_MAGIC, 1, 128, 512]

        def host():
            yield dut.cpu_rx_ready.eq(1)
            yield dut.tx_ready.eq(1)
            yield from _send(dut, [FT_PAD] + hello)
            for _ in range(20):
                yield

        def watch():
            yield from _beats(dut.cpu_rx_valid, dut.cpu_rx_ready, dut.cpu_rx_data, cpu, 200)

        _run(dut, [host(), watch()])
        self.assertEqual(cpu, hello)

    def test_read_comes_back_as_a_reply(self):
        dut = self.dut
        port = self.ep.crossbar.port
        beats = pcileech_beats(tlp_mrd(0x1000, 2))
        msg = [FT_MAGIC, FT_OP_TUNNEL, 0x11, len(beats)] + beats
        tx = []
        seen = []

        def host():
            yield dut.tx_ready.eq(1)
            yield dut.cpu_rx_ready.eq(1)
            yield from _send(dut, msg)
            for _ in range(500):
                yield

        def pcie():
            for _ in range(2000):
                if (yield port.source.valid) and not (yield port.source.we):
                    self.assertEqual((yield port.source.len), 2)
                    seen.append((yield port.source.adr))
                    yield port.source.ready.eq(1)
                    yield
                    yield port.source.ready.eq(0)
                    yield port.sink.dat.eq(0xA0 | (0xA1 << 32))
                    yield port.sink.err.eq(0)
                    yield port.sink.last.eq(1)
                    yield port.sink.end.eq(1)
                    yield port.sink.valid.eq(1)
                    yield
                    while not (yield port.sink.ready):
                        yield
                    yield port.sink.valid.eq(0)
                    return
                yield

        def watch():
            yield from _beats(dut.tx_valid, dut.tx_ready, dut.tx_data, tx, 2000)

        _run(dut, [host(), pcie(), watch()])
        self.assertEqual(seen, [0x1000])
        self.assertEqual(tx, _to_link([0xA0, 0xA1, FT_MAGIC, FT_OP_REPLY, 0x11, 0]))

    def test_write_is_posted(self):
        dut = self.dut
        port = self.ep.crossbar.port
        beats = pcileech_beats(tlp_mwr(0x2000, [0x11223344]))
        msg = [FT_MAGIC, FT_OP_TUNNEL, 0x22, len(beats)] + beats
        tx = []
        seen = []

        def host():
            yield dut.tx_ready.eq(1)
            yield from _send(dut, msg)
            for _ in range(400):
                yield

        def pcie():
            for _ in range(2000):
                if (yield port.source.valid) and (yield port.source.we):
                    seen.append(((yield port.source.adr), (yield port.source.dat) & 0xFFFFFFFF))
                    yield port.source.ready.eq(1)
                    yield
                    return
                yield

        def watch():
            yield from _beats(dut.tx_valid, dut.tx_ready, dut.tx_data, tx, 2000)

        _run(dut, [host(), pcie(), watch()])
        self.assertEqual(seen, [(0x2000, 0x11223344)])
        self.assertEqual(tx, _to_link([FT_MAGIC, FT_OP_REPLY, 0x22, 0]))

    def test_two_reads_are_one_message(self):
        dut = self.dut
        port = self.ep.crossbar.port
        beats = pcileech_beats(tlp_mrd(0x1000, 1)) + pcileech_beats(tlp_mrd(0x2000, 1))
        msg = [FT_MAGIC, FT_OP_TUNNEL, 0x77, len(beats)] + beats
        tx = []
        seen = []

        def host():
            yield dut.tx_ready.eq(1)
            yield from _send(dut, msg)
            for _ in range(800):
                yield

        def pcie():
            got = 0
            for _ in range(4000):
                if (yield port.source.valid) and not (yield port.source.we):
                    seen.append((yield port.source.adr))
                    yield port.source.ready.eq(1)
                    yield
                    yield port.source.ready.eq(0)
                    yield port.sink.dat.eq(0x10 + got)
                    yield port.sink.err.eq(0)
                    yield port.sink.valid.eq(1)
                    yield
                    while not (yield port.sink.ready):
                        yield
                    yield port.sink.valid.eq(0)
                    got += 1
                    if got == 2:
                        return
                else:
                    yield

        def watch():
            yield from _beats(dut.tx_valid, dut.tx_ready, dut.tx_data, tx, 4000)

        _run(dut, [host(), pcie(), watch()])
        self.assertEqual(seen, [0x1000, 0x2000])
        self.assertEqual(tx, _to_link([0x10, 0x11, FT_MAGIC, FT_OP_REPLY, 0x77, 0]))

    def test_four_reads_are_in_flight_before_any_completion(self):
        dut = self.dut
        port = self.ep.crossbar.port
        beats = []
        for i in range(4):
            beats += pcileech_beats(tlp_mrd(0x1000 + 8 * i, 1))
        msg = [FT_MAGIC, FT_OP_TUNNEL, 0x81, len(beats)] + beats
        tx = []
        seen = []

        def host():
            yield dut.tx_ready.eq(1)
            yield from _send(dut, msg)
            for _ in range(800):
                yield

        def pcie():
            # Accept a request on one cycle, then ignore valid until the
            # following cycle so the same beat is not counted twice.
            pending = []
            hold = False
            for _ in range(4000):
                if hold:
                    hold = False
                    yield port.source.ready.eq(0)
                elif (yield port.source.valid) and not (yield port.source.we) and len(seen) < 4:
                    seen.append(((yield port.source.adr), (yield port.source.len)))
                    hold = True
                    yield port.source.ready.eq(1)
                else:
                    yield port.source.ready.eq(0)
                if len(seen) == 4 and not pending and not (yield port.sink.valid):
                    pending = list(seen)
                if pending and not (yield port.sink.valid):
                    adr, _ndw = pending[0]
                    yield port.sink.dat.eq(adr)
                    yield port.sink.err.eq(0)
                    yield port.sink.last.eq(1)
                    yield port.sink.end.eq(1)
                    yield port.sink.valid.eq(1)
                yield
                if (yield port.sink.valid) and (yield port.sink.ready):
                    yield port.sink.valid.eq(0)
                    pending.pop(0)
                    if len(seen) == 4 and not pending:
                        return
                elif not pending:
                    yield port.sink.valid.eq(0)

        def watch():
            yield from _beats(dut.tx_valid, dut.tx_ready, dut.tx_data, tx, 4000)

        _run(dut, [host(), pcie(), watch()])
        self.assertEqual(seen, [(0x1000, 1), (0x1008, 1), (0x1010, 1), (0x1018, 1)])
        self.assertEqual(tx[:4], _to_link([0x1000, 0x1008, 0x1010, 0x1018]))
        self.assertEqual(tx[4:], _to_link([FT_MAGIC, FT_OP_REPLY, 0x81, 0]))

    def test_one_read_is_one_32_dword_request(self):
        dut = self.dut
        port = self.ep.crossbar.port
        beats = pcileech_beats(tlp_mrd(0x2000, 32))
        msg = [FT_MAGIC, FT_OP_TUNNEL, 0x82, len(beats)] + beats
        tx = []
        seen = []

        def host():
            yield dut.tx_ready.eq(1)
            yield from _send(dut, msg)
            for _ in range(2000):
                yield

        def pcie():
            pending = []
            beat = 0
            for _ in range(8000):
                if (yield port.source.valid) and not (yield port.source.we) and not seen:
                    seen.append(((yield port.source.adr), (yield port.source.len)))
                    yield port.source.ready.eq(1)
                else:
                    yield port.source.ready.eq(0)
                if seen and not pending and not (yield port.sink.valid):
                    pending = list(seen)
                if pending and not (yield port.sink.valid):
                    adr, ndw = pending[0]
                    lo = (adr >> 2) + beat * 2
                    hi = lo + 1
                    last = beat * 2 + 2 >= ndw
                    yield port.sink.dat.eq(lo | (hi << 32))
                    yield port.sink.last.eq(last)
                    yield port.sink.end.eq(last)
                    yield port.sink.err.eq(0)
                    yield port.sink.valid.eq(1)
                yield
                if (yield port.sink.valid) and (yield port.sink.ready):
                    yield port.sink.valid.eq(0)
                    _adr, ndw = pending[0]
                    if beat * 2 + 2 >= ndw:
                        return
                    beat += 1
                elif not pending:
                    yield port.sink.valid.eq(0)

        def watch():
            yield from _beats(dut.tx_valid, dut.tx_ready, dut.tx_data, tx, 8000)

        _run(dut, [host(), pcie(), watch()])
        self.assertEqual(seen, [(0x2000, 32)])
        data = list(range(0x2000 >> 2, (0x2000 >> 2) + 32))
        self.assertEqual(tx[:40], _to_link(_records(data, 0, 128, 0)))
        self.assertEqual(tx[40:], _to_link([FT_MAGIC, FT_OP_REPLY, 0x82, 0]))

    def test_a_read_with_no_completion_still_replies(self):
        """PCIe accepts the read and never completes it. The timeout still
        ends in an opcode-7 trailer, with the PCIe status set."""
        dut = self.dut
        port = self.ep.crossbar.port
        beats = pcileech_beats(tlp_mrd(0x01000000, 32))
        msg = [FT_MAGIC, FT_OP_TUNNEL, 0x5A, len(beats)] + beats
        tx = []
        taken = []

        def host():
            yield dut.tx_ready.eq(1)
            yield from _send(dut, msg)
            for _ in range(4000):
                yield

        def pcie():
            for _ in range(4000):
                if (not taken and (yield port.source.valid)
                        and not (yield port.source.we)):
                    taken.append(1)
                    yield port.source.ready.eq(1)
                else:
                    yield port.source.ready.eq(0)
                yield

        def watch():
            yield from _beats(dut.tx_valid, dut.tx_ready, dut.tx_data, tx, 4000)

        _run(dut, [host(), pcie(), watch()])
        self.assertTrue(taken)
        fail = (ST_PCIE & 0xFF) << 24
        self.assertEqual(tx[:40], _to_link([0] * 40))
        self.assertEqual(tx[40:], _to_link([FT_MAGIC, FT_OP_REPLY, 0x5A, fail]))

    def test_a_zero_length_read_is_1024_dwords(self):
        dut = self.dut
        port = self.ep.crossbar.port
        beats = pcileech_beats(tlp_mrd(0x2000, 1024))
        msg = [FT_MAGIC, FT_OP_TUNNEL, 0x90, len(beats)] + beats
        tx = []
        seen = []

        def host():
            yield dut.tx_ready.eq(1)
            yield from _send(dut, msg)
            for _ in range(20000):
                yield

        def pcie():
            pending = []
            beat = 0
            hold = False
            for _ in range(20000):
                if hold:
                    hold = False
                    yield port.source.ready.eq(0)
                elif ((yield port.source.valid) and not (yield port.source.we)
                        and len(pending) < 4):
                    seen.append(((yield port.source.adr), (yield port.source.len)))
                    pending.append(seen[-1])
                    hold = True
                    yield port.source.ready.eq(1)
                else:
                    yield port.source.ready.eq(0)
                if pending and not (yield port.sink.valid):
                    adr, ndw = pending[0]
                    lo = (adr >> 2) + beat * 2
                    hi = lo + 1
                    last = beat * 2 + 2 >= ndw
                    yield port.sink.dat.eq(lo | (hi << 32))
                    yield port.sink.last.eq(last)
                    yield port.sink.end.eq(last)
                    yield port.sink.err.eq(0)
                    yield port.sink.valid.eq(1)
                yield
                if (yield port.sink.valid) and (yield port.sink.ready):
                    yield port.sink.valid.eq(0)
                    _adr, ndw = pending[0]
                    if beat * 2 + 2 >= ndw:
                        pending.pop(0)
                        beat = 0
                    else:
                        beat += 1
                elif not pending:
                    yield port.sink.valid.eq(0)

        def watch():
            yield from _beats(dut.tx_valid, dut.tx_ready, dut.tx_data, tx, 20000)

        _run(dut, [host(), pcie(), watch()])
        self.assertEqual(seen, [(0x2000 + 128 * i, 32) for i in range(32)])
        base = 0x2000 >> 2
        expect = []
        for i in range(32):
            chunk = list(range(base + i * 32, base + (i + 1) * 32))
            expect.extend(_records(chunk, 0, (1024 - i * 32) * 4, 0))
        self.assertEqual(tx[:1280], _to_link(expect))
        self.assertEqual(tx[1280:], _to_link([FT_MAGIC, FT_OP_REPLY, 0x90, 0]))

    def test_a_read_longer_than_32_dwords_is_split(self):
        dut = self.dut
        port = self.ep.crossbar.port
        beats = pcileech_beats(tlp_mrd(0x3000, 40))
        msg = [FT_MAGIC, FT_OP_TUNNEL, 0x91, len(beats)] + beats
        tx = []
        seen = []

        def host():
            yield dut.tx_ready.eq(1)
            yield from _send(dut, msg)
            for _ in range(4000):
                yield

        def pcie():
            pending = []
            beat = 0
            hold = False
            for _ in range(4000):
                if hold:
                    hold = False
                    yield port.source.ready.eq(0)
                elif (yield port.source.valid) and not (yield port.source.we):
                    seen.append(((yield port.source.adr), (yield port.source.len)))
                    pending.append(seen[-1])
                    hold = True
                    yield port.source.ready.eq(1)
                else:
                    yield port.source.ready.eq(0)
                if pending and not (yield port.sink.valid):
                    adr, ndw = pending[0]
                    lo = (adr >> 2) + beat * 2
                    hi = lo + 1
                    last = beat * 2 + 2 >= ndw
                    yield port.sink.dat.eq(lo | (hi << 32))
                    yield port.sink.last.eq(last)
                    yield port.sink.end.eq(last)
                    yield port.sink.err.eq(0)
                    yield port.sink.valid.eq(1)
                yield
                if (yield port.sink.valid) and (yield port.sink.ready):
                    yield port.sink.valid.eq(0)
                    _adr, ndw = pending[0]
                    if beat * 2 + 2 >= ndw:
                        pending.pop(0)
                        beat = 0
                        if not pending and len(seen) >= 2:
                            return
                    else:
                        beat += 1
                elif not pending:
                    yield port.sink.valid.eq(0)

        def watch():
            yield from _beats(dut.tx_valid, dut.tx_ready, dut.tx_data, tx, 4000)

        _run(dut, [host(), pcie(), watch()])
        self.assertEqual(seen, [(0x3000, 32), (0x3080, 8)])
        base = 0x3000 >> 2
        self.assertEqual(tx[:40], _to_link(range(base, base + 40)))
        self.assertEqual(tx[40:], _to_link([FT_MAGIC, FT_OP_REPLY, 0x91, 0]))

    def test_read_splits_at_the_page_and_an_odd_dword(self):
        dut = self.dut
        port = self.ep.crossbar.port
        beats = pcileech_beats(tlp_mrd(0x1FF8, 4)) + pcileech_beats(tlp_mrd(0x1004, 4))
        msg = [FT_MAGIC, FT_OP_TUNNEL, 0x83, len(beats)] + beats
        tx = []
        seen = []

        def host():
            yield dut.tx_ready.eq(1)
            yield from _send(dut, msg)
            for _ in range(2000):
                yield

        def pcie():
            pending = []
            beat = 0
            hold = False
            for _ in range(8000):
                if hold:
                    hold = False
                    yield port.source.ready.eq(0)
                elif (yield port.source.valid) and not (yield port.source.we):
                    seen.append(((yield port.source.adr), (yield port.source.len)))
                    pending.append(seen[-1])
                    hold = True
                    yield port.source.ready.eq(1)
                else:
                    yield port.source.ready.eq(0)
                if pending and not (yield port.sink.valid):
                    adr, ndw = pending[0]
                    if ndw == 1:
                        yield port.sink.dat.eq(adr)
                        last = True
                    else:
                        lo = adr + beat * 8
                        hi = lo + 4
                        last = beat * 2 + 2 >= ndw
                        yield port.sink.dat.eq(lo | (hi << 32))
                    yield port.sink.last.eq(1 if last else 0)
                    yield port.sink.end.eq(1 if last else 0)
                    yield port.sink.err.eq(0)
                    yield port.sink.valid.eq(1)
                yield
                if (yield port.sink.valid) and (yield port.sink.ready):
                    yield port.sink.valid.eq(0)
                    _adr, ndw = pending[0]
                    if ndw == 1 or beat * 2 + 2 >= ndw:
                        pending.pop(0)
                        beat = 0
                        if not pending and len(seen) >= 5:
                            return
                    else:
                        beat += 1
                elif not pending:
                    yield port.sink.valid.eq(0)

        def watch():
            yield from _beats(dut.tx_valid, dut.tx_ready, dut.tx_data, tx, 8000)

        _run(dut, [host(), pcie(), watch()])
        self.assertEqual(seen, [
            (0x1FF8, 2), (0x2000, 2),
            (0x1004, 1), (0x1008, 2), (0x1010, 1),
        ])

    def test_register_opcode_reaches_the_cpu_during_a_disk_hunt(self):
        dut = self.dut
        # Opcode 9 carries the raw register pair, including the 0x77 word.
        msg = [FT_MAGIC, 9, 0x42, 2, 0x00000000, 0x00001377]
        cpu = []
        disk = []

        def host():
            yield dut.disk_active.eq(1)
            yield dut.disk_at_header.eq(1)
            yield dut.disk_rx_ready.eq(1)
            yield dut.cpu_rx_ready.eq(1)
            yield dut.tx_ready.eq(1)
            yield from _send(dut, msg)
            for _ in range(40):
                yield

        def watch():
            for _ in range(400):
                if (yield dut.cpu_rx_valid) and (yield dut.cpu_rx_ready):
                    cpu.append((yield dut.cpu_rx_data))
                if (yield dut.disk_rx_valid) and (yield dut.disk_rx_ready):
                    disk.append((yield dut.disk_rx_data))
                yield

        _run(dut, [host(), watch()])
        self.assertEqual(cpu, msg)
        self.assertEqual(disk, [])

    def test_disk_header_is_not_stolen(self):
        dut = self.dut
        disk = []
        header = [FT_MAGIC, 3, 5, 1]

        def host():
            yield dut.disk_active.eq(1)
            yield dut.disk_at_header.eq(1)
            yield dut.disk_rx_ready.eq(1)
            yield dut.cpu_rx_ready.eq(1)
            yield from _send(dut, header)
            for _ in range(10):
                yield

        def watch():
            yield from _beats(dut.disk_rx_valid, dut.disk_rx_ready, dut.disk_rx_data, disk, 200)

        _run(dut, [host(), watch()])
        self.assertEqual(disk, header)

    def test_tunnel_during_a_disk_hunt_does_not_reach_the_disk(self):
        dut = self.dut
        port = self.ep.crossbar.port
        beats = pcileech_beats(tlp_mrd(0x3000, 1))
        msg = [FT_MAGIC, FT_OP_TUNNEL, 0x33, len(beats)] + beats
        disk = []
        tx = []

        def host():
            yield dut.disk_active.eq(1)
            yield dut.disk_at_header.eq(1)
            yield dut.disk_rx_ready.eq(1)
            yield dut.tx_ready.eq(1)
            yield from _send(dut, msg)
            for _ in range(400):
                yield

        def pcie():
            for _ in range(2000):
                if (yield port.source.valid) and not (yield port.source.we):
                    yield port.source.ready.eq(1)
                    yield
                    yield port.source.ready.eq(0)
                    yield port.sink.dat.eq(0x55)
                    yield port.sink.err.eq(0)
                    yield port.sink.valid.eq(1)
                    yield
                    while not (yield port.sink.ready):
                        yield
                    yield port.sink.valid.eq(0)
                    return
                yield

        def watch():
            for _ in range(2000):
                if (yield dut.disk_rx_valid) and (yield dut.disk_rx_ready):
                    disk.append((yield dut.disk_rx_data))
                if (yield dut.tx_valid) and (yield dut.tx_ready):
                    tx.append((yield dut.tx_data))
                yield

        _run(dut, [host(), pcie(), watch()])
        self.assertEqual(disk, [])
        self.assertEqual(tx, _to_link([0x55, FT_MAGIC, FT_OP_REPLY, 0x33, 0]))

    def test_a_truncated_tunnel_frame_does_not_wedge_the_next_hello(self):
        # A TUNNEL header that claims more payload words than the host ever
        # sends leaves the engine counting words that never arrive. Without a
        # no-progress timeout the engine stays busy forever and the steer keeps
        # feeding every later frame, HELLO included, in as payload. With the
        # gap timeout the engine gives up, the steer releases, and HELLO lands.
        ep = _MockEndpoint()
        dut = Ft601Tunnel(ep, timeout_cycles=200, peek_timeout=30,
                          gap_timeout_cycles=60)
        cpu = []
        truncated = [FT_MAGIC, FT_OP_TUNNEL, 0x77, 40]
        hello = [FT_MAGIC, 1, 128, 512]

        def host():
            yield dut.cpu_rx_ready.eq(1)
            yield dut.tx_ready.eq(1)
            yield from _send(dut, truncated)
            for _ in range(400):
                yield
            yield from _send(dut, hello)
            for _ in range(400):
                yield

        def watch():
            yield from _beats(dut.cpu_rx_valid, dut.cpu_rx_ready,
                              dut.cpu_rx_data, cpu, 1200)

        _run(dut, [host(), watch()])
        self.assertEqual(cpu, hello)


class _Phy(Module):
    def __init__(self):
        self.source = stream.Endpoint(phy_description(32))
        self.sink = stream.Endpoint(phy_description(32))


class TestTunnelOnTheLink(unittest.TestCase):
    def test_completion_bytes_are_the_dword(self):
        """The steer swaps, the link swaps back, and the PHY word is the dword."""
        phy = _Phy()
        link = FT601CpuLink(phy)
        ep = _MockEndpoint()
        tunnel = Ft601Tunnel(ep, timeout_cycles=200, peek_timeout=30)
        top = Module()
        top.submodules += phy, link, tunnel
        top.comb += [
            link.steer_en.eq(1),
            link.dma_grant.eq(0),
            tunnel.rx_data.eq(link.ext_rx_data),
            tunnel.rx_valid.eq(link.ext_rx_valid),
            link.ext_rx_ready.eq(tunnel.rx_ready),
            link.ext_tx_data.eq(tunnel.tx_data),
            link.ext_tx_valid.eq(tunnel.tx_valid),
            tunnel.tx_ready.eq(link.ext_tx_ready),
            tunnel.cpu_rx_ready.eq(link.ext_cpu_rx_ready),
            link.ext_cpu_rx_data.eq(tunnel.cpu_rx_data),
            link.ext_cpu_rx_valid.eq(tunnel.cpu_rx_valid),
            tunnel.cpu_tx_valid.eq(0),
        ]
        port = ep.crossbar.port
        beats = pcileech_beats(tlp_mrd(0x1000, 1))
        msg = [FT_MAGIC, FT_OP_TUNNEL, 9, len(beats)] + beats
        tx = []

        def swap(word):
            return int.from_bytes(word.to_bytes(4, "little"), "big")

        def host():
            yield phy.sink.ready.eq(1)
            for word in msg:
                yield phy.source.data.eq(swap(word))
                yield phy.source.valid.eq(1)
                yield
                while not (yield phy.source.ready):
                    yield
                yield phy.source.valid.eq(0)
                yield
            for _ in range(400):
                yield

        def pcie():
            for _ in range(2000):
                if (yield port.source.valid) and not (yield port.source.we):
                    self.assertEqual((yield port.source.adr), 0x1000)
                    yield port.source.ready.eq(1)
                    yield
                    yield port.source.ready.eq(0)
                    yield port.sink.dat.eq(0x99)
                    yield port.sink.valid.eq(1)
                    yield
                    while not (yield port.sink.ready):
                        yield
                    yield port.sink.valid.eq(0)
                    return
                yield

        def watch():
            for _ in range(2000):
                if (yield phy.sink.valid) and (yield phy.sink.ready):
                    tx.append((yield phy.sink.data))
                yield

        run_simulation(top, [host(), pcie(), watch()])
        self.assertEqual(tx, [0x99, FT_MAGIC, FT_OP_REPLY, 9, 0])


class TestStreamRead(unittest.TestCase):
    def test_stream_splits_at_a_page_and_returns_the_dwords(self):
        ep = _MockEndpoint()
        dut = Ft601Tunnel(ep, timeout_cycles=400, peek_timeout=30)
        port = ep.crossbar.port
        # 4 dwords starting 8 bytes before a 4 KiB boundary: two 2-dword reads.
        msg = [FT_MAGIC, FT_OP_STREAM, 0x44, 4, 0x1FF8, 0]
        tx = []
        seen = []

        def host():
            yield dut.tx_ready.eq(1)
            yield dut.cpu_rx_ready.eq(1)
            yield from _send(dut, msg)
            for _ in range(800):
                yield

        def pcie():
            # Requests may be issued before the previous completion is sent.
            # The address is the one present on the cycle ready is raised;
            # it advances on the following clock.
            pending = []
            hold = None
            beat = 0
            for _ in range(4000):
                if hold is not None:
                    pending.append(hold)
                    hold = None
                    yield port.source.ready.eq(0)
                elif (yield port.source.valid) and not (yield port.source.we) and len(seen) < 2:
                    hold = ((yield port.source.adr), (yield port.source.len))
                    seen.append(hold)
                    yield port.source.ready.eq(1)
                else:
                    yield port.source.ready.eq(0)
                if pending and not (yield port.sink.valid):
                    adr, ndw = pending[0]
                    lo = 0xA0000000 | (((adr >> 2) + beat * 2) & 0xFFFFFFFF)
                    hi = 0xA0000000 | (((adr >> 2) + beat * 2 + 1) & 0xFFFFFFFF)
                    last = beat * 2 + 2 >= ndw
                    yield port.sink.dat.eq(lo | (hi << 32))
                    yield port.sink.len.eq(ndw)
                    yield port.sink.first.eq(beat == 0)
                    yield port.sink.last.eq(last)
                    yield port.sink.end.eq(last)
                    yield port.sink.err.eq(0)
                    yield port.sink.valid.eq(1)
                yield
                if (yield port.sink.valid) and (yield port.sink.ready):
                    yield port.sink.valid.eq(0)
                    adr, ndw = pending[0]
                    if beat * 2 + 2 >= ndw:
                        pending.pop(0)
                        beat = 0
                    else:
                        beat += 1
                    if len(seen) == 2 and not pending:
                        return
                elif not pending:
                    yield port.sink.valid.eq(0)

        def watch():
            yield from _beats(dut.tx_valid, dut.tx_ready, dut.tx_data, tx, 4000)

        _run(dut, [host(), pcie(), watch()])
        self.assertEqual(seen, [(0x1FF8, 2), (0x2000, 2)])
        self.assertEqual(tx, _to_link([
            0xA00007FE, 0xA00007FF, 0xA0000800, 0xA0000801,
            FT_MAGIC, FT_OP_REPLY, 0x44, 0,
        ]))

    def test_stream_one_32_dword_read(self):
        ep = _MockEndpoint()
        dut = Ft601Tunnel(ep, timeout_cycles=800, peek_timeout=30)
        port = ep.crossbar.port
        msg = [FT_MAGIC, FT_OP_STREAM, 0x45, 32, 0x1000, 0]
        tx = []
        seen = []

        def host():
            yield dut.tx_ready.eq(1)
            yield from _send(dut, msg)
            for _ in range(2000):
                yield

        def pcie():
            pending = []
            hold = None
            beat = 0
            for _ in range(8000):
                if hold is not None:
                    pending.append(hold)
                    hold = None
                    yield port.source.ready.eq(0)
                elif (yield port.source.valid) and not (yield port.source.we) and not seen:
                    hold = ((yield port.source.adr), (yield port.source.len))
                    seen.append(hold)
                    yield port.source.ready.eq(1)
                else:
                    yield port.source.ready.eq(0)
                if pending and not (yield port.sink.valid):
                    adr, ndw = pending[0]
                    lo = (adr >> 2) + beat * 2
                    hi = lo + 1
                    last = beat * 2 + 2 >= ndw
                    yield port.sink.dat.eq(lo | (hi << 32))
                    yield port.sink.len.eq(ndw)
                    yield port.sink.first.eq(beat == 0)
                    yield port.sink.last.eq(last)
                    yield port.sink.end.eq(last)
                    yield port.sink.err.eq(0)
                    yield port.sink.valid.eq(1)
                yield
                if (yield port.sink.valid) and (yield port.sink.ready):
                    yield port.sink.valid.eq(0)
                    _adr, ndw = pending[0]
                    if beat * 2 + 2 >= ndw:
                        pending.pop(0)
                        beat = 0
                        return
                    beat += 1
                elif not pending:
                    yield port.sink.valid.eq(0)

        def watch():
            yield from _beats(dut.tx_valid, dut.tx_ready, dut.tx_data, tx, 8000)

        _run(dut, [host(), pcie(), watch()])
        self.assertEqual(seen, [(0x1000, 32)])
        self.assertEqual(tx[:32], _to_link((0x1000 >> 2) + i for i in range(32)))
        self.assertEqual(tx[32:], _to_link([FT_MAGIC, FT_OP_REPLY, 0x45, 0]))


if __name__ == "__main__":
    unittest.main()
