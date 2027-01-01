# 0016 — Adapter lifecycle order, cleanup on failure, and anomalies in the manifest

**Context.** The first real adapter (BITalino) did not fit three things the
session manager did. It called `probe()` before `configure()`, but the Bluetooth
address arrives in the configuration. On failure it stopped only adapters that had
started, but a successful BITalino probe already holds the only Bluetooth
connection. And it read only `n_samples` from `StopInfo`, so a disconnect would
have left no trace in the take.

**Decision.**

- **Order: `configure()` for every adapter, then `probe()` for every adapter, then
  `start()`.** A bad configuration is refused before any slow connect. `streams` is
  read after `configure()`, since the chosen channels define the columns.
- **On any failure every adapter created is stopped, started or not.** The contract
  already required `stop()` to be safe if never started. An adapter's start error
  becomes a `SessionError`, so the operator sees its message.
- **The manifest gains `anomalies`**, filled at stop from every `StopInfo`, and
  **`device_info`**, what each probe reported (battery). Both default to empty, so
  `schema_version` stays 1.
- **One daemon thread per take owns every PLUX call**, connect to close; the async
  methods wait on it with deadlines (connect 50 s, first frame 5 s, stop 10 s). If
  the SDK does not return in time, `stop()` abandons the thread, records
  `stop_timeout`, and the take is finalised anyway. Nothing is emitted after
  `stop()` begins.
- **`start()` waits for the first frame.** The SDK's `start()` returns in 0.1 ms and
  confirms nothing.
- **`stop()` relies on the receive timeout, not `interrupt()`.** With no frames
  arriving, `interrupt()` took 3.3 s to act, while `setTimeout(1000)` ended the loop
  after 1.0 s (probe, 2027-01-01). The limit is 10 s because `close()` takes 7 s once
  the device is gone (2 s otherwise).
- **A device that goes silent does not end the take.** The adapter keeps listening,
  since stalls of up to 1.8 s recovered by themselves. If there is still no data at
  stop, it records `connection_lost` with the length of the silence. The SDK gave no
  error and no disconnect event in either real loss, so silence is the only sign.

**A stream that does not start at `nSeq` 0 is restarted before the take begins.**
Some streams open with `nSeq` 12, then 17. Seen in 2 of 9 takes on 2027-01-01
(`b48675a9`, `c86f417c`) and in the prototype's `ecg_recording_20251121_184318.csv`.
The first value is 816-819 each time and the signal then jumps to its normal level,
which suggests a leftover frame. Normally the earliest samples arrive 27-82 ms after
their computed `t`. In `b48675a9`:

- `t_start + nSeq / f` (the thesis and the manufacturer) puts samples up to 136 ms
  after their own arrival, which is impossible;
- `t_start + (nSeq - nSeq_first) / f` still puts them up to 16 ms after it;
- counting from 17 fits the normal range, but 16 or 18 cannot be ruled out.

No formula is proven for such a stream, so the adapter avoids it: it stops and starts
the stream again on the same connection, up to 3 times, and records each restart as
`stream_restarted`. The frames dropped precede the take's first sample. `t` stays
`t_start + nSeq / f`. If every restart is bad, the take is recorded as received with
`nseq_first`, and raw `nseq` allows a later correction. Replay still subtracts the
first value because it can seek into a recording.

**A refused connection is retried for about 30 s.** After a close the device can refuse
connections for a while (at least 13 s measured), though 13 later takes in a row
reconnected at once. One capture in seven still failed
after five refusals; the cause is unknown and may be specific to macOS.

**Consequences.** A take that lost its device is still a valid take that says so. A
failed start can take up to 10 s longer, while the connection closes.
