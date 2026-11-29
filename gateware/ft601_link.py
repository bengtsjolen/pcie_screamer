#
# CPU-facing FT601 link for the NVMe disk backend.
#
# FT601Sync already crosses the 100 MHz USB clock into `sys` and presents a
# 32-bit stream each way. This block is the firmware's view of that stream:
# one CSR write pushes a word, one CSR read pops a word.
#
# The first USB byte lands on data[7:0]. Swapping here means a logical
# little-endian uint32 is big-endian on the wire. The host server swaps
# each word as well, so the uint32 firmware writes is the uint32 it reads.

from migen import *

from litex.soc.interconnect.csr import CSRStorage, CSRStatus, CSRField, AutoCSR


def bswap32(word):
    return Cat(word[24:32], word[16:24], word[8:16], word[0:8])


class FT601CpuLink(Module, AutoCSR):
    """Push/pop access to an FT601Sync stream, in `sys` domain.

    ``phy`` is a ``FT601Sync`` (or any object with ``source`` / ``sink``
    endpoints whose payload is a 32-bit ``data`` field).
    """

    def __init__(self, phy):
        self.tx     = CSRStorage(32, description="Push one word toward the host.")
        self.rx     = CSRStatus(32, description="Head word from the host. Reading pops it.")
        self.status = CSRStatus(fields=[
            CSRField("tx_ready", size=1, description="A tx write will be accepted."),
            CSRField("rx_valid", size=1, description="rx holds a word."),
        ])

        # # #

        self.comb += [
            phy.sink.data.eq(bswap32(self.tx.storage)),
            phy.sink.valid.eq(self.tx.re),
            self.status.fields.tx_ready.eq(phy.sink.ready),
            self.rx.status.eq(bswap32(phy.source.data)),
            # CSRStatus.we is the read strobe: the value returned is the
            # current head, and the pop is visible to the next read.
            phy.source.ready.eq(self.rx.we),
            self.status.fields.rx_valid.eq(phy.source.valid),
        ]
