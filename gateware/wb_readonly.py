from migen import *

from litex.gen import LiteXModule
from litex.soc.interconnect import wishbone


class WishboneWriteBlock(LiteXModule):
    """Turn writes to selected word addresses into reads.

    Used between the BAR0 Wishbone bridge and the SoC bus so the NVMe
    read-only CAP/VS identity registers cannot be changed by a host BAR write.
    A blocked write still completes: it is presented to the slave as a read,
    so the bridge receives an ack instead of hanging.
    """

    def __init__(self, addresses):
        self.sink = sink = wishbone.Interface()
        self.source = source = wishbone.Interface()

        blocked = Signal()
        match = (sink.adr == addresses[0])
        for addr in addresses[1:]:
            match = match | (sink.adr == addr)
        self.comb += blocked.eq(sink.cyc & sink.stb & sink.we & match)
        self.comb += [
            source.adr.eq(sink.adr),
            source.dat_w.eq(sink.dat_w),
            source.sel.eq(sink.sel),
            source.cyc.eq(sink.cyc),
            source.stb.eq(sink.stb),
            source.we.eq(sink.we & ~blocked),
            source.cti.eq(sink.cti),
            source.bte.eq(sink.bte),
            sink.ack.eq(source.ack),
            sink.err.eq(source.err),
            sink.dat_r.eq(source.dat_r),
        ]
