# RX credit queues: wide-beat buffer depth

Follow-up to `contrib/litepcie` commit `e7a00ef2e21e9dd25e0cb1434cb15f31287e3e09` (`soft/phy: split received TLPs into per-credit-type RX queues`). The earlier fix list (ordered merge, credit-derived depths, Message/MWr64 drop, Completion-drop counter, Config-while-stalled tests) is in that commit. `test/test_soft_tl.py` and `test/test_soft_dll.py` at that commit pass (13 tests).

One sizing hole is still open. It shows up on wide links. The x1 PHY is unaffected.

## What is wrong

`rx_buffer_size` in `litepcie/phy/soft/dll/core.py` sizes a Posted or Non-Posted `PacketBuffer` from the advertised credits:

```text
dws = 4*hdr + 4*data
```

That is the TLP content: up to 4 header DWs per header credit, and 4 DWs per data credit (one data credit is 16 bytes). `PacketBuffer` then does `depth //= ndw` and counts free space in beats. Every accepted beat, including a short last beat, decrements `free` by one.

A TLP of `size` DWs occupies `ceil(size / ndw)` beats and wastes up to `ndw - 1` DWs in its last beat. The partner is allowed to have all `hdr` header credits outstanding at once, so the waste adds up to `hdr * (ndw - 1)` DWs on top of the content.

Default Posted credits are 16 header and 128 data: 576 DWs, rounded up to 1024. That slack covers the padding out to a 16-wide beat. Default Non-Posted credits are 8 and 8: exactly 64 DWs, already a power of two, so the round-up adds nothing. At `ndw == 8` that buffer is 8 beats, equal to `np_hdr`. Eight one-beat Non-Posted TLPs fit. Replace one of them with a TLP that takes two beats (9 DWs or more: a 4 DW header plus 5 or more payload DWs, which is 2 data credits) and use the remaining header credits on one-beat TLPs, and the buffer is full while the partner is still inside the credits it was advertised. The overflow is Nak'd, and a Nak of a buffer that is still full is a replay storm. That is the case this sizing was added to prevent.

Config, I/O, and 32-bit memory reads are at most 4 DWs, so they stay in one beat for `ndw >= 4` and still fit. The hole is any wider Non-Posted TLP, and any caller whose `4 * (hdr + data)` is already a power of two on `ndw > 1`. `SoftPCIEPHY` uses `ndw = nlanes` (or `2 * nlanes` when Gen3-capable), so an x8 or Gen3 x4 link hits `ndw == 8` with the default Non-Posted credits.

At `ndw == 1` a beat is one DW, the padding term is zero, and the current formula already matches the buffer. Keep that.

## Change

In `rx_buffer_size`, reserve the per-TLP tail padding as well as the content:

```text
dws = 4*hdr + 4*data + hdr*(ndw - 1)
```

which is `hdr * (ndw + 3) + 4 * data`. Then round up with the existing `_next_pow2(max(dws, ndw))`. `ndw` is a power of two, so a power-of-two depth still satisfies `PacketBuffer`'s `depth // ndw` check.

For the default Non-Posted credits at `ndw == 8` this is 120 DWs, rounded to 128 (16 beats). The overflowing mix above is 12 beats and fits. For `ndw == 1` the formula is identical to today's, so the x1 depths and the existing tests stay put.

Update the docstring on `rx_buffer_size` so it states that the depth is in DWs of storage, and that each outstanding TLP can cost a partial final beat.

Descriptor count (`_next_pow2(hdr)`) is already enough. `SyncFIFO` holds `depth` entries. Leave it.

## Test

Add a wide DLL test, next to the existing loopback coverage, with `ndw=8` and the default Non-Posted credits (`np_hdr=8`, `np_data=8`):

- One Non-Posted TLP of 9 DWs (4 DW header, 5 DW payload: 1 header credit and 2 data credits, 2 beats).
- Seven one-beat Non-Posted TLPs using the remaining 7 header credits and at most 6 data credits (a 4 DW header with no payload uses none).

Hold the receiver's merged `source.ready` low until every TLP has been accepted on the transmit side, then release it. All eight TLPs must arrive, `rx.errors` must stay 0, and the transmitter's replay count must stay 0. A Nak on that sequence means the buffer is still short of the advertised credits.

## Done when

- `rx_buffer_size(8, 8, ndw=8)` returns a depth of at least 128, and `rx_buffer_size(8, 8, ndw=1)` still returns 64.
- The new wide test passes, and `test/test_soft_dll.py` and `test/test_soft_tl.py` still pass.
