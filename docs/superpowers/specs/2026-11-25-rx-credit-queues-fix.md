# RX credit queues: fixes before this is a pull request

Review of `contrib/litepcie` commit `464c1f6389434ea1fe9b0e65feaf36073d70cc1e` (`soft/phy: split received TLPs into per-credit-type RX queues`, branch `phy-soft-rx-credit-queues`). The same datapath is on `ecp5-softphy-cfg-mgmt` at `eacce73`. Apply the fixes on top of whichever branch you are actually submitting.

The split itself is the right fix and should stay. The items below are what still has to change before it can be sent upstream.

## Keep

One shared DLL receive buffer delivered in order to the transaction layer. A Completion the application does not accept sits at the head of that buffer, so a Config read behind it is never decoded and never answered. That is a host config timeout. PCIe flow control exists so Posted, Non-Posted, and Completion do not block each other.

The commit does the right structural thing, on both the narrow path (`DLLRX`) and the wide path (`WideDLLRX`):

- Three `PacketBuffer`s, selected by `tlp_credits()` sampled on the first word or beat (`FC_P` / `FC_NP` / `FC_CPL`).
- `DataLinkLayer.source_{p,np,cpl}` and `SoftTransactionLayer.sink_{p,np,cpl}` (and the wide TL equivalents).
- Config and Unsupported Request still terminate on the Non-Posted sink, with `ready` held high in `CAPTURE`, and the completion goes out the transmit arbiter. That path does not use `ep_source`.
- `FlowControlRX.deliver` is one pulse per type, with its own data-credit input. A Config capture and a Posted delivery can happen in the same cycle, and both must be counted. Completion credits stay infinite and unwired (`deliver[2]` stuck at 0 is correct).
- A Completion that does not fit is aborted in `PacketBuffer` (the `abort` input suppresses the write and the commit) and is still Ack'd. A Nak would make the link partner replay it forever. Posted and Non-Posted overflow is still Nak'd.
- `debug.py` already aggregates the three sources.

Do not collapse this back into one queue.

## 1. Every old `.source` / `.sink` user has to be updated

`DataLinkLayer.source` and `SoftTransactionLayer.sink` are gone. These still use them and fail at elaboration (`AttributeError`). `test/test_soft_dll_wide.py` and the adapter tests in `test/test_soft_tl.py` use `.sink` on other modules; leave those alone.

| Location | What it does |
|---|---|
| `test/test_soft_dll.py` around 137–144 | `dut.a.source.ready`, and collects `dut.b.source` |
| `test/test_soft_gen3.py` around 685–691 | collects `dut.b.dll.source`, including `dws` |
| `test/test_soft_tl.py` `test_msi_not_starved` around 178–186 | drives `SoftTransactionLayer.sink` with CfgWr0. Move that to `sink_np`. `source` (TX) is unchanged. |
| `bench/soft/sim.py` 379–380 | `dll_up.source` / `dll_dn.source` into the checkers |
| `bench/soft/sim_wide.py` 179–191 and 286–287 | `a.source` / `b.source` / `dll_up.source` / `dll_dn.source`. The stall test gates `b.source.ready`. |
| `bench/soft/sim_endpoint.py` 195 and 376 | `ScriptedRoot` does `rx = dll.source`. The wide root does `root_dll.source.connect(root_rx.sink)`. |
| `bench/soft/sim_soc.py` 387 and 390 | `root_dll.source` into `BeatsToDWs`, and the narrow root reads `root_dll.source` directly. |

### Merge in accept order

Those benches and tests are the only consumer of the DLL RX stream, and they compare TLPs in wire order. `ScriptedRoot` in particular receives Completions, device memory writes, and MSIs on one root RX stream and treats any unexpected TLP as an error.

A priority merge (Completion, then Posted, then Non-Posted) changes that order whenever two types are buffered at once. Build an ordered merge instead:

- Tag each packet that is actually committed into a per-type buffer with a monotonic accept index. Put the tag in the `PacketBuffer` sideband next to `fc_data`.
- Increment it only on commit. A dropped Completion advances the link sequence number and is not stored; using the link sequence number as the tag leaves a hole and the merge waits forever.
- A small module (next to the DLL, reused by the benches and the unit tests) reads `source_p`, `source_np`, and `source_cpl` and emits one stream in tag order, holding a newer tag until the next index is at the head of its queue. Carry `data`, `first`, `last`, and `dws` on the wide path.
- The PHY does not use this merge. `SoftPCIEPHY` keeps connecting the three ports straight through to the transaction layer. Omit the tag the same way `fc_data` is already omitted.

Stall tests must stall that merged stream. Stalling it holds every type, which is what `sim_wide.py`'s `rx_stall` is checking.

## 2. Size the Posted and Non-Posted buffers from the credits that are advertised

`FlowControlRX` still advertises the `DataLinkLayer` constructor values (`p_hdr=16`, `p_data=128`, `np_hdr=8`, `np_data=8` by default) and increments them when a TLP is delivered to the transaction layer. The new buffers use different hardcoded defaults (`p_depth=1024`, `p_packets=16`, `np_depth=128`, `np_packets=16`), and `DataLinkLayer` never passes `p_hdr` / `p_data` / `np_hdr` / `np_data` into `DLLRX` or `WideDLLRX`. `rx_depth` sizes only the Completion buffer.

The defaults happen to be large enough for the default advertisement. Any larger `p_hdr` or `p_data` tells the link partner it may send more than the buffer can hold. Overflow is then Nak'd, and a Nak of a buffer that is still full is a replay storm.

Compute the buffer from the credits inside `DataLinkLayer` and pass the results in. One data credit is 16 bytes, which is 4 DWs (`tlp_credits()` already uses that unit). Each TLP also stores up to 4 header DWs in the buffer (the LCRC DW is not stored).

```text
dws      = 4 * hdr_credits + 4 * data_credits
depth    = smallest power of two that is >= dws and >= ndw
packets  = smallest power of two that is >= hdr_credits
```

`PacketBuffer` requires `depth // ndw` to be a power of two. `ndw` is a power of two, so a power-of-two `depth` satisfies that. Posted uses `p_hdr` / `p_data`. Non-Posted uses `np_hdr` / `np_data`.

Assert that the Posted and Non-Posted advertisements are finite (`hdr` and `data` not both 0). Infinite is the Completion encoding; `FlowControlRX` already treats 0/0 as infinite. The Completion buffer stays on `rx_depth` / `rx_packets` (`max(64, rx_depth // 16)` as today).

After this, the comment that Posted and Non-Posted are bounded by the advertised credits is true. It is not true of the code as it stands. Credits are still returned when the transaction layer consumes the last beat, which is the normal scheme: the buffer has to be able to hold the initial advertisement, because those credits come back only once the TLP has left.

## 3. Keep dropping Messages and MWr64 inside the transaction layer

Before this commit, `SoftTransactionLayer` forwarded only a 3DW type-0 memory request (`fmt[0] == 0` and `type == 0`, i.e. MRd32 and MWr32) and a Completion (`fmt[0] == 0` and `type == 0b01010`). Anything else went through `CAPTURE`. Posted leftovers (Messages, MsgD, MWr64) took the `r_posted` branch and were discarded: no completion, no UR. The module docstring still says that.

`fmt` is `data[5:8]` of DW0 and `type` is `data[0:5]`, with byte 0 of the TLP on bits 7:0. `fmt[0]` is the 4DW-header bit. `fmt[1]` is the with-data bit. That matches `tlp_credits()`.

The new code connects all of `sink_p` to `ep_source`. Every Posted TLP is now forwarded, including:

- Messages. Root complexes send Set_Slot_Power_Limit and error messages during enumeration. Byte 0 of the message in the endpoint bench is `0x34`.
- MWr64 (`fmt[0] == 1`, type 0).

An unconsumed message sits on the application RX stream. The arbiter ranks Completions ahead of Posted, so that message also stalls later memory writes. `bench/soft/sim_endpoint.py` has an explicit step, `"Message dropped"`, for this.

Restore the old rule. On `sink_p` (narrow and wide), forward a TLP to the application only when `fmt[0] == 0` and `type == 0` (MWr32). Any other Posted TLP is consumed locally with `ready` held high through `last`, and produces nothing on `ep_source` and nothing on `source`. MRd32 stays on the Non-Posted forward path. MRd64 and other Non-Posted requests stay on `CAPTURE` and still become UR when they are not a type-0 config access to function 0. Completions stay on `sink_cpl` and go to the application.

Do the same filter in `WideTransactionLayer` on the wide `sink_p`. The inner `SoftTransactionLayer` only sees Config and UR, via `tl.sink_np`.

## 4. Correct the comments that oversell Posted

`TLPArbiter([sink_cpl, sink_p, np_fwd], ep_source)` is still one stream into the application, Completions first. A Completion the application does not accept holds that stream. Posted writes and forwarded memory reads wait behind it.

Config is the path that is actually unblocked: it is sunk from `sink_np` with `ready` high and answered on the transmit arbiter (`cpl`, MSI, `ep_sink`). Leave the arbiter priority as it is.

Update the comments in `dll/rx.py`, `dll/wide.py`, `dll/core.py`, `tl/core.py`, and `tl/wide.py`, and the commit message, so they describe that. The sentence to replace is the one that says a stalled Completion can no longer block a Config/Posted TLP. It blocks Posted at `ep_source`. It does not block Config.

## 5. Make Completion overflow visible

Drop-and-Ack of a Completion that does not fit is the right emergency behavior, and it has to stay. It is also silent DMA data loss: infinite Completion credits are a promise to accept every Completion for the requests this endpoint has in flight, and `errors` only counts Naks, so a drop currently increments nothing.

Add a counter (or a pulse the existing debug block can sample) that increments when a Completion is Ack'd and aborted because its buffer did not accept it. State in the `DataLinkLayer` comment that `rx_depth` has to hold the Completions of the requests in flight, and that overflow drops the TLP, Acks it, and counts the drop.

## 6. Tests that cover the bug

There is no test of the case this commit is for. Add these, and run the existing soft DLL / TL / gen3 tests plus the benches in section 1 far enough that they elaborate and the loopback checkers pass.

1. Transaction layer. Hold `ep_source.ready` at 0. Present a Completion on `sink_cpl` and leave it there. Present a CfgRd0 on `sink_np`. A successful completion of that config read must appear on `source` while `ep_source.ready` is still 0. Then raise `ep_source.ready` and the original Completion must come out on `ep_source` unchanged. Cover the wide transaction layer the same way.
2. Transaction layer. Present the bench's message (`0x34` in byte 0, 4 DWs) on `sink_p`. It must be absorbed. `ep_source` and `source` stay idle. An MWr32 on `sink_p` must still be forwarded.
3. DLL. Fill the Completion buffer, then send one more good in-order Completion. It is Ack'd, it does not appear on `source_cpl`, the drop counter increments, and a following Posted or Non-Posted TLP is still delivered on its own source. A Nak of that overflow Completion is a failure.

## Done when

- The files in section 1 elaborate against `source_{p,np,cpl}` / `sink_np`, through an accept-order merge where the consumer wants wire order.
- `DataLinkLayer(p_hdr=..., p_data=..., np_hdr=..., np_data=...)` sizes those two buffers from those credits, for both `ndw == 1` and `ndw > 1`.
- Messages and MWr64 are discarded in the transaction layer. MWr32, MRd32, and Completions still reach LitePCIe. Config still completes while `ep_source` is stalled.
- A Completion overflow is counted, Ack'd, and does not Nak.
- The new tests pass, and `test_soft_dll.py`, `test_soft_tl.py`, and `test_soft_gen3.py` pass.
