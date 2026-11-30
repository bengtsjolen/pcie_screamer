"""Deferred MSI source: when the pulse fires relative to the request."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from migen import *

from gateware.nvme_irq import NVMeIRQ


def _run(dut, strobes, cycles, delay=None):
    """Strobe `send` / `defer` at the given cycles. Returns the pulse cycles."""
    pulses = []

    def stim():
        if delay is not None:
            yield dut.delay.storage.eq(delay)
        yield dut.send.storage.eq(1)
        yield dut.defer.storage.eq(1)
        for cycle in range(cycles):
            yield dut.send.re.eq(1 if strobes.get(cycle) == "send" else 0)
            yield dut.defer.re.eq(1 if strobes.get(cycle) == "defer" else 0)
            yield
            # Signals written before this yield are visible to the DUT in the
            # cycle that has just been simulated.
            if (yield dut.pulse):
                pulses.append(cycle + 1)

    run_simulation(dut, stim())
    return pulses


class TestNVMeIRQ(unittest.TestCase):
    def test_send_is_not_delayed(self):
        first = _run(NVMeIRQ(delay=20), {5: "send"}, 60)
        self.assertEqual(len(first), 1)
        again = _run(NVMeIRQ(delay=500), {5: "send"}, 60)
        self.assertEqual(again, first)

    def test_defer_fires_once_after_the_delay(self):
        sent = _run(NVMeIRQ(delay=20), {5: "send"}, 80)
        deferred = _run(NVMeIRQ(delay=20), {5: "defer"}, 80)
        self.assertEqual(len(deferred), 1)
        self.assertEqual(deferred[0] - sent[0], 20)

    def test_delay_register_sets_the_wait(self):
        sent = _run(NVMeIRQ(delay=20), {5: "send"}, 80)
        deferred = _run(NVMeIRQ(delay=20), {5: "defer"}, 80, delay=33)
        self.assertEqual(deferred[0] - sent[0], 33)

    def test_request_during_the_wait_gets_its_own_full_delay(self):
        base = _run(NVMeIRQ(delay=20), {5: "send"}, 120)[0]
        pulses = _run(NVMeIRQ(delay=20), {5: "defer", 18: "defer"}, 120)
        # First on time, not pushed back by the second request.
        self.assertEqual(pulses[0] - base, 20)
        self.assertEqual(len(pulses), 2)
        second_request = base + 13
        self.assertGreaterEqual(pulses[1] - second_request, 20)
        self.assertEqual(pulses[1] - pulses[0], 20)

    def test_request_on_the_firing_cycle_is_not_lost(self):
        base = _run(NVMeIRQ(delay=20), {5: "send"}, 120)[0]
        pulses = _run(NVMeIRQ(delay=20), {5: "defer", 25: "defer"}, 120)
        self.assertEqual(len(pulses), 2)
        self.assertEqual(pulses[0] - base, 20)
        self.assertEqual(pulses[1] - pulses[0], 20)

    def test_many_requests_collapse_but_the_last_is_covered(self):
        strobes = {5 + 3 * i: "defer" for i in range(10)}
        base = _run(NVMeIRQ(delay=20), {5: "send"}, 200)[0]
        pulses = _run(NVMeIRQ(delay=20), strobes, 200)
        last_request = base + 27
        self.assertLess(len(pulses), 10)
        self.assertGreaterEqual(pulses[-1] - last_request, 20)
        self.assertEqual(pulses[0] - base, 20)

    def test_zero_delay_still_fires(self):
        pulses = _run(NVMeIRQ(delay=20), {5: "defer"}, 40, delay=0)
        self.assertEqual(len(pulses), 1)


if __name__ == "__main__":
    unittest.main()
