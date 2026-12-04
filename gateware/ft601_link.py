#
# CPU-facing FT601 link for the NVMe disk backend.
#
# FT601Sync already crosses the 100 MHz USB clock into `sys` and presents a
# 32-bit stream each way. This block is the firmware's view of that stream:
# one CSR write pushes a word, one CSR read pops a word.
#
# The first USB byte lands on data[7:0]. Swapping here means a logical
# little-endian uint32 is big-endian on the wire. The host server swaps
# header words to match, so the uint32 firmware writes is the uint32 it
# reads. Disk payload is not swapped by the server; DiskReadDMA swaps
# those words back after this link.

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
        # Bus, device and function, as the PCIe hard IP reports them.
        # Firmware reads this for a config-space register reply.
        self.pcie_id = Signal(16)
        self.req_id = CSRStatus(16, description="PCIe requester id.")
        self.comb += self.req_id.status.eq(self.pcie_id)

        # The disk DMA owns the pipes while a read is in flight. Its valid
        # stays high until ready, which a one-cycle CSR strobe does not: that
        # strobe drops the word when the write FIFO is busy between the
        # firmware's ready check and the write.
        self.dma_grant    = Signal()
        self.dma_tx_data  = Signal(32)
        self.dma_tx_valid = Signal()
        self.dma_tx_ready = Signal()
        self.dma_rx_data  = Signal(32)
        self.dma_rx_valid = Signal()
        self.dma_rx_ready = Signal()

        # When set, RX always comes out on ``ext_rx_*`` (logical words, after
        # the byte swap) and a steer in front of the disk and CPU paths
        # decides who sees each word. TX while the disk does not own the
        # pipe comes from ``ext_tx_*`` instead of the CPU CSR. Left clear,
        # the link is the direct CPU/disk mux the disk tests use.
        self.steer_en = Signal()
        self.ext_rx_data  = Signal(32)
        self.ext_rx_valid = Signal()
        self.ext_rx_ready = Signal()
        self.ext_tx_data  = Signal(32)
        self.ext_tx_valid = Signal()
        self.ext_tx_ready = Signal()
        self.ext_disk_rx_data  = Signal(32)
        self.ext_disk_rx_valid = Signal()
        self.ext_disk_rx_ready = Signal()
        self.ext_cpu_rx_data  = Signal(32)
        self.ext_cpu_rx_valid = Signal()
        self.ext_cpu_rx_ready = Signal()
        self.ext_cpu_tx_ready = Signal()

        # # #

        self.comb += [
            # Transmit -----------------------------------------------------------------
            If(self.dma_grant,
                phy.sink.data.eq(bswap32(self.dma_tx_data)),
                phy.sink.valid.eq(self.dma_tx_valid),
                self.dma_tx_ready.eq(phy.sink.ready),
                self.status.fields.tx_ready.eq(0),
            ).Elif(self.steer_en,
                phy.sink.data.eq(bswap32(self.ext_tx_data)),
                phy.sink.valid.eq(self.ext_tx_valid),
                self.ext_tx_ready.eq(phy.sink.ready),
                self.dma_tx_ready.eq(0),
                self.status.fields.tx_ready.eq(self.ext_cpu_tx_ready),
            ).Else(
                phy.sink.data.eq(bswap32(self.tx.storage)),
                phy.sink.valid.eq(self.tx.re),
                self.dma_tx_ready.eq(0),
                self.status.fields.tx_ready.eq(phy.sink.ready),
            ),
            # Receive ------------------------------------------------------------------
            If(self.steer_en,
                self.ext_rx_data.eq(bswap32(phy.source.data)),
                self.ext_rx_valid.eq(phy.source.valid),
                phy.source.ready.eq(self.ext_rx_ready),
                self.dma_rx_data.eq(self.ext_disk_rx_data),
                self.dma_rx_valid.eq(self.dma_grant & self.ext_disk_rx_valid),
                self.ext_disk_rx_ready.eq(self.dma_grant & self.dma_rx_ready),
                self.rx.status.eq(self.ext_cpu_rx_data),
                self.status.fields.rx_valid.eq(~self.dma_grant & self.ext_cpu_rx_valid),
                # CSRStatus.we is the read strobe: the value returned is the
                # current head, and the pop is visible to the next read.
                self.ext_cpu_rx_ready.eq(~self.dma_grant & self.rx.we),
            ).Elif(self.dma_grant,
                self.dma_rx_data.eq(bswap32(phy.source.data)),
                self.dma_rx_valid.eq(phy.source.valid),
                phy.source.ready.eq(self.dma_rx_ready),
                self.status.fields.rx_valid.eq(0),
            ).Else(
                self.rx.status.eq(bswap32(phy.source.data)),
                phy.source.ready.eq(self.rx.we),
                self.status.fields.rx_valid.eq(phy.source.valid),
                self.dma_rx_valid.eq(0),
            ),
        ]
