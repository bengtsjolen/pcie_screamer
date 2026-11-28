#!/usr/bin/env python3
"""The UDP bridge keeps accepting words while a datagram is on the wire."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from migen import *
from migen.sim import run_simulation

from litex.soc.interconnect import stream
from liteeth.common import eth_udp_user_description

from gateware.udp_pcileech import UDP_PORT, UDPWordBridge, MAX_WORDS


class Top(Module):
    def __init__(self):
        self.port = port = stream.Endpoint(eth_udp_user_description(32))
        self.rx = rx = stream.Endpoint(eth_udp_user_description(32))
        # The bridge sees a UDP core: sink is our transmit, source is our receive.
        core = type("Port", (), {})()
        core.sink = port
        core.source = rx
        self.submodules.bridge = UDPWordBridge(core, UDP_PORT)


def tb(top):
    bridge = top.bridge
    port = top.port
    rx = top.rx
    # A peer, so replies are allowed out.
    yield rx.valid.eq(1)
    yield rx.be.eq(0xf)
    yield rx.data.eq(0)
    yield rx.ip_address.eq(0x0101a8c0)
    yield rx.src_port.eq(1234)
    yield rx.last.eq(1)
    yield
    yield rx.valid.eq(0)

    # The MAC takes nothing. Words must still be accepted until the second
    # datagram is queued: ready stays high past the first 256.
    yield port.ready.eq(0)
    sent_in = 0
    ready_after_full = None
    for _ in range(MAX_WORDS + 80):
        yield bridge.usb_tx.valid.eq(1)
        yield bridge.usb_tx.data.eq(0x1000 + sent_in)
        yield
        if (yield bridge.usb_tx.ready):
            sent_in += 1
            if sent_in == MAX_WORDS + 1:
                ready_after_full = True
    yield bridge.usb_tx.valid.eq(0)
    assert sent_in > MAX_WORDS, "bridge stopped accepting once a datagram was full"
    assert ready_after_full, "usb_tx.ready dropped on the word after a full datagram"

    # Release the MAC. Every accepted word comes back out, including the
    # ones taken while the first datagram was waiting.
    yield port.ready.eq(1)
    got = []
    for _ in range(sent_in + 400):
        if (yield port.valid) and (yield port.ready):
            got.append((yield port.data))
        if len(got) == sent_in:
            break
        yield
    assert got == [0x1000 + i for i in range(sent_in)], (
        f"got {len(got)} of {sent_in}")


if __name__ == "__main__":
    top = Top()
    run_simulation(top, tb(top))
    print("UDP bridge keeps accepting during SEND")
