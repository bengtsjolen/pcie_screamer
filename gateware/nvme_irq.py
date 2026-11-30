#
# Firmware-requested MSI for the NVMe endpoint SoC.
#
# cfg_interrupt on the 7-series hard IP is not ordered with the posted MWr
# that carries the completion entry. An MSI that reaches the host first finds
# no new entry, and the driver waits for its command timeout. The firmware
# used to burn about 0.45 ms of CPU per completion to stay clear of that.
# `defer` moves the wait into a counter, so the CPU can fetch the next command
# while it runs.
#
# License: BSD-2-Clause
#

from migen import *

from litex.soc.interconnect.csr import *


class NVMeIRQ(Module, AutoCSR):
    """MSI source (vector 0).

      * ``send``  : one MSI now. The caller has already waited.
      * ``defer`` : one MSI ``delay`` sys clock cycles from now.
      * ``delay`` : the wait for ``defer``, in cycles.

    A ``defer`` that arrives while the counter is running does not restart
    it. The pending MSI still fires on time and a second one follows a full
    ``delay`` later, so every request is covered by an MSI that is at least
    ``delay`` cycles younger than it, and a steady stream of requests cannot
    hold the interrupt off.
    """
    def __init__(self, delay=2000):
        self.send  = CSRStorage(1, description="Write 1 to generate one MSI (vector 0).")
        self.defer = CSRStorage(1, description="Write 1 to generate one MSI after `delay` cycles.")
        self.delay = CSRStorage(20, reset=delay, description="Cycles between `defer` and its MSI.")
        self.pulse = Signal()

        # # #

        count = Signal(20)
        again = Signal()
        req   = Signal()
        fire  = Signal()
        load  = Signal(20)

        self.comb += [
            req.eq(self.defer.re & self.defer.storage),
            fire.eq(count == 1),
            # A delay of 0 would never reach 1.
            load.eq(Mux(self.delay.storage == 0, 1, self.delay.storage)),
            self.pulse.eq((self.send.re & self.send.storage) | fire),
        ]
        self.sync += [
            If(fire,
                If(again | req,
                    count.eq(load),
                ).Else(
                    count.eq(0),
                ),
                again.eq(0),
            ).Elif(count != 0,
                count.eq(count - 1),
                If(req, again.eq(1)),
            ).Elif(req,
                count.eq(load),
            ),
        ]
