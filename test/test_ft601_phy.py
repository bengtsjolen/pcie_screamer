#
# FT601Sync write path against a model of the chip's TXE# handshake.
#
# The pins are driven through output registers, so a word the FSM puts out
# in cycle n is sampled by the chip two clock edges later. When the chip
# fills up it raises TXE# after the edge that took its last word. The word
# the FSM put out one cycle before it saw TXE# is then still on its way,
# and the chip refuses it. The FSM has to send that word again, once, and
# must not send anything again that the chip did take.

import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from migen import *
from migen.fhdl.specials import Tristate

from gateware.ft601 import FT601Sync


FILLER = 0x66665555


class _Pads:
    def __init__(self):
        self.data  = Signal(32)
        self.be    = Signal(4)
        self.rxf_n = Signal(reset=1)
        self.txe_n = Signal()
        self.rd_n  = Signal()
        self.wr_n  = Signal()
        self.oe_n  = Signal()
        self.siwua = Signal()
        self.rst   = Signal()


class _DUT(Module):
    def __init__(self):
        self.clock_domains.cd_sys = ClockDomain()
        self.clock_domains.cd_usb = ClockDomain()
        self.pads = _Pads()
        self.submodules.phy = FT601Sync(self.pads)


class TestFT601Write(unittest.TestCase):
    def _run(self, groups, seed, usb_period=10, full_odds=1.0):
        """Send `groups` of words and return what the chip model took.

        Words of a group are written back to back and groups are spaced
        out, the way the disk DMA sends a header burst and then nothing.
        The chip fills up after a random number of words and stays full
        for a random time, so TXE# rises at every point of a group.
        """
        rng = random.Random(seed)
        dut = _DUT()
        phy = dut.phy
        want = [w for group in groups for w in group]
        took = []
        state = {"fed": False}

        def feeder():
            for _ in range(20):
                yield
            for group in groups:
                for word in group:
                    yield phy.sink.data.eq(word)
                    yield phy.sink.valid.eq(1)
                    yield
                    while not (yield phy.sink.ready):
                        yield
                yield phy.sink.valid.eq(0)
                for _ in range(rng.randrange(0, 300)):
                    yield
            state["fed"] = True

        def chip():
            # (wr_n, data) the FSM put out last cycle. It reaches the chip
            # at the edge that ends this cycle.
            flying = (1, 0)
            room = rng.randrange(1, 12)
            full_for = 0
            quiet = 0
            for cycle in range(200000):
                now = ((yield phy.wr_n), (yield phy.data_w))
                wr_n, data = flying
                flying = now
                if wr_n == 0:
                    if full_for:
                        pass                # refused: the chip is full
                    else:
                        if data != FILLER:
                            took.append(data)
                        room -= 1
                        if room == 0 and rng.random() < full_odds:
                            full_for = rng.randrange(1, 30)
                        elif room == 0:
                            room = rng.randrange(1, 12)
                elif full_for:
                    full_for -= 1
                    if full_for == 0:
                        room = rng.randrange(1, 12)
                yield dut.pads.txe_n.eq(1 if full_for else 0)
                quiet = quiet + 1 if len(took) >= len(want) and state["fed"] else 0
                if quiet > 400:
                    break
                yield

        # The output registers and the bus buffer are vendor primitives the
        # simulator cannot run. The model above stands in for them.
        fragment = dut.get_fragment()
        fragment.specials = {special for special in fragment.specials
                             if not isinstance(special, (Instance, Tristate))}
        run_simulation(fragment, {"sys": [feeder()], "usb": [chip()]},
                       clocks={"sys": 10, "usb": usb_period}, vcd_name=None)
        return want, took

    @staticmethod
    def _headers(rng, bursts):
        """Bursts shaped like the disk DMA's: READ headers, then END."""
        groups = []
        tag = 0
        for _ in range(bursts):
            group = []
            n = rng.randrange(1, 10)
            for _ in range(n):
                tag += 1
                group += [0x314D564E, 2, 0x10000 + tag, rng.randrange(1, 9)]
            group += [0x314D564E, 5, n, 0]
            groups.append(group)
        return groups

    def test_no_word_is_lost_or_sent_twice_when_the_chip_fills_up(self):
        # Same clock on both sides, then the USB clock a little faster and
        # a little slower, so the FIFO runs empty at different points of a
        # burst.
        for seed, period in enumerate([10, 9, 11, 10, 9, 11]):
            rng = random.Random(100 + seed)
            want, took = self._run(self._headers(rng, 25), seed, usb_period=period)
            self.assertEqual(len(took), len(want), (seed, period))
            self.assertEqual(took, want, (seed, period))

    def test_single_words_survive(self):
        # One word at a time: every word is the last one in the FIFO.
        for seed in range(4):
            groups = [[0xA0000000 + i] for i in range(300)]
            want, took = self._run(groups, seed)
            self.assertEqual(took, want, seed)

    def test_a_chip_that_never_fills_takes_every_word_once(self):
        rng = random.Random(5)
        want, took = self._run(self._headers(rng, 40), 5, full_odds=0.0)
        self.assertEqual(took, want)


if __name__ == "__main__":
    unittest.main()
