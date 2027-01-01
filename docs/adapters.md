# Adapters

Every source of data implements the same interface. This is the seam that keeps
devices independent of each other and makes the reference stream a configuration
choice rather than a structural one.

## Contract

```python
class SourceAdapter(Protocol):
    id: str                    # "bitalino", "tobii", "scaner", "replay:tobii"
    streams: list[StreamSpec]  # what this adapter produces

    async def configure(self, cfg: dict) -> None: ...
    async def probe(self) -> DeviceStatus: ...
    async def start(self, sink: SampleSink) -> StreamEpochs: ...
    async def stop(self) -> StopInfo: ...
```

The session manager calls them in that order, `configure()` and `probe()` for every
adapter before the first `start()`, and reads `streams` after `configure()`. On any
failure it calls `stop()` on every adapter it created, started or not (ADR 0016).

Rules that hold for every adapter, without exception:

- **Never resample, interpolate, filter, or reorder.** Emit what the device gave
  you, with the timestamp rules below. All alignment happens in the post-stop job.
- **Never talk to another device.** No adapter may depend on another being
  present. This is the modularity requirement; event anchoring across devices was
  evaluated and rejected for exactly this reason (see
  `docs/decisions/0004-no-cross-device-anchoring.md`).
- **Emit sample batches, not single samples.** One batch per device callback or
  per WebSocket message.
- **Report health, do not decide.** Anomalies go into the manifest and from there
  into the quality report; the adapter does not silently correct them.
- **Stopping must be safe at any time**, including mid-batch and while
  disconnected.

`StreamEpochs` maps each stream to its absolute epoch in UTC seconds, or `None`
if the epoch must be derived post-hoc (Tobii). `StopInfo` carries stop wall-clock
time, sample counts and anomalies. Both have an `info` field that is merged into the
manifest's `device_info`: in `StreamEpochs` what must survive a crash of the app, written as
soon as `start()` returns (ADR 0019), in `StopInfo` what is known only after the capture.

---

## BITalino

Bluetooth, PLUX Python SDK.

**Vendored binaries.** The PLUX API ships compiled extension modules per OS,
architecture, and Python minor version, with no PyPI distribution. Vendor only
the folders for Python 3.10 on the platforms actually used — `Win64_310` for the
lab machine and one Mac folder (`M1_310` or `MacOS/Intel310`) for development —
into `src/physiosync/vendor/PLUX-API-Python3/`. Do not vendor the full upstream
set; folders that cannot run are noise in the repo and in the wheel. Add a
`README.md` alongside them recording the upstream source and commit.

Windows coverage upstream is 37, 38, 39, 310, 313 only. This is what forces the
project to Python 3.10 (see `CLAUDE.md`).

**Binary loader.** Port the logic from `bitalino-mvp`, but with two changes.
Resolve the vendor directory from the package root rather than by traversing
parent directories with `os.pardir`, so it survives a file move — use
`importlib.resources.files("physiosync") / "vendor" / "PLUX-API-Python3"`. And
fail loudly: if the resolved platform folder does not exist, raise with the
expected path and the detected platform in the message. A bare
`ModuleNotFoundError: plux` is useless at 9am on a measurement day.

**The device has no clock and does not timestamp samples.** Each frame carries a
sequence number `nSeq` and channel values. Arrival time is unreliable: samples
arrive in Bluetooth bursts, several sharing nearly the same arrival instant, then
a gap. Arrival time reflects packet delivery, not sampling.

Write three columns:

| Column       | How                                 | Role                                                                               |
| ------------ | ----------------------------------- | ---------------------------------------------------------------------------------- |
| `t`          | `t_start + nSeq / f_nominal`        | **Canonical.** Computed at capture time so live display and streaming writes work. |
| `arrival_ts` | `time.time()` on the frame callback | Diagnostic only. Never used for alignment.                                         |
| `nseq`       | as received, unwrapped              | Loss detection, and lets end-anchored `t` be derived later.                        |

`t_start` is host wall-clock captured immediately before the start command is
sent. It is a host timestamp; there is no device-side anchor and none is
sought. If the first `nSeq` is not 0, the stream is restarted before the take begins,
up to 3 times (ADR 0016).

**End-anchored timestamps are not written at capture time.** The variant
`t_start + nSeq · (t_end − t_start)/(N−1)` is derived in the post-stop job into
the Parquet file as `t_endanchored`, so the accuracy comparison runs off archived
recordings rather than needing fresh captures. It corrects the rate; `t_corrected`, also
derived there, corrects the start (`docs/plan.md`, Phase 3).

**Sequence continuity.** `nSeq` must increase by exactly 1 per frame. Every other
step is recorded as an `nseq_gap` anomaly with its size. The SDK's counter does not
wrap: the 2026-12-31 capture reaches 100,714 with every step equal to 1
(`docs/measurements/2026-12-31-joint-capture.md`), so the adapter unwraps nothing.
**Still open:** whether the SDK itself unwraps a 4-bit field sent by the device. If
it does, losing an exact multiple of 16 samples leaves no gap in `nSeq`. A
continuous `nSeq` therefore does not prove that nothing was lost; compare the
sample count with elapsed time as well.

**Anomaly kinds:** `stream_restarted`, `nseq_first` (still not 0 after the restarts),
`nseq_gap`, `no_data` (no frame within the receive
timeout: 1 s, or 2 s at 1 Hz), `connection_lost`, `callback_error`, `stop_timeout`.

Default sampling rate 100 Hz. The configured channels are chosen by the operator.

**Measured on the device, 2027-01-01** (MacBook with Apple Silicon, `M1_310`
binary, one channel; not yet repeated on the Windows lab PC). Takes are named by the
start of their UUID.

| Check | Take | Result |
| --- | --- | --- |
| 60 s at 100 Hz | `a09049db` | 6,006 samples, no gaps. Delivery lagged by up to 754 ms and caught up. |
| 5 min at 100 Hz | `b48675a9` | 29,989 samples, 99.9999 Hz. Opened with `nSeq` 12, then 17; no gaps after that. |
| 30 min at 100 Hz, pulse sensor worn | `87315c92` | 180,001 samples, no gaps, no anomalies, 100.0003 Hz. The earliest arrivals moved by about 7 ms over the take. Pulse readable in every minute. |
| 70 s at 1000 Hz | `98fbb88f` | 69,974 samples, no gaps, 1000.02 Hz. |
| Five immediate restarts | `80097231`, `b0f0643d`, `c86f417c`, `b117e3ac`, `a70a096a` | All connected, each after 3 refusals, 24-31 s per run including 3 s of recording. `c86f417c` opened with 12, 17. |
| About 4 m away, closed door and a thicker wall | `49ed0863` | Connection held: 23,999 samples in 4 min, no gaps. |
| Carried outside and back | `8783d9e1` | Stalls of up to 1.8 s with nothing missing, then silence. Noticed after 1 s. No data again by the end of the take, about 2 min after returning. |
| Switched off mid-capture | `61038595` | Noticed after 1 s, all 1,314 received samples saved, manifest complete. |
| Switched off again, stop limit now 10 s | `88314cc5` | Same, and `stop()` finished by itself in about 7 s. |
| Stalled live client (ADR 0013), 60 s each | `2b50420a` without a client, `533b01ee` with | 6,002 samples both times, no gaps, longest arrival gap 124 and 127 ms. The client that stopped reading missed 8,797 frames. Live feed sped up from 10 to about 200 frames a second so that the client really stalls. |

- **`nSeq` does not show a lost connection**: it runs without a gap and then stops.
- **The SDK reports neither loss**, by exception or disconnect event.
- **After a loss the device reconnects** without being switched off and on
  (`d5c5004c`), but only in a new take. Reconnecting within a take is Phase 6.
- `8783d9e1` and `61038595` carry a `stop_timeout` because the limit was then 5 s.
- The automatic restart after a bad first `nSeq` works on the device: `09bd024c` opened
  with 12, was restarted once, and then ran from 0 with normal arrival times. In all,
  3 of the 31 takes that day opened with 12.
- Reconnecting right after a take is not always refused: 13 short takes in a row,
  `2e968fbb` to `09bd024c`, all connected at the first attempt, about 6.5 s per run.
- Rates compare the least delayed samples near each end of the take. A fit over all
  samples is skewed by delivery lag on short takes.

---

## Tobii Pro Glasses 3

Network (Ethernet, lab WiFi, or the glasses' own access point). HTTP + WebSocket
API on the recording unit, accessed through **g3pylib**, pinned by commit to the
lab's fork (see `CLAUDE.md`). Not the `tobii-research` package, which is for
screen-based trackers.

g3pylib passes on the raw `[timestamp, data]` array of a signal; the first element is
the relative device timestamp described here.

Support discovery via Zeroconf
(`_tobii-g3api._tcp`), mDNS (`<serial>.local`), the AP-mode fixed address
`192.168.75.51`, and manual entry. Build the REST base path from the Zeroconf
`path` property rather than hardcoding `/rest/`.

**Stream timestamps are relative, not absolute.** All streams share one physical
clock and never drift against each other, but each API object computes its own
zero at creation time, and the live stream can restart from zero during a take.

**Four streams** (ADR 0017): `tobii.gaze`, `tobii.imu` (accelerometer, gyroscope),
`tobii.mag` and `tobii.clock`. All carry:

| Column      | How                                                                          |
| ----------- | ---------------------------------------------------------------------------- |
| `device_ts` | the stream's own timestamp. **Canonical, together with `segment`.**            |
| `local_ts`  | `time.time()` on message arrival. Diagnostic only: it includes the live delay. |
| `segment`   | 0, then one more each time the live stream restarts from zero.                 |

**Epoch derivation (post-stop job), ADR 0018.** From time events, per segment. The
adapter sends a `host-clock` event at the start, every 10 s, at once after a restart
and before stopping. `tobii.clock` has one row per event that came back live: its
`device_ts`, and `host_before` and `host_after` around the request. The epoch of a
segment is fitted from those pairs. The same events in `eventdata.gz` place the SD
recording on host time. `min(local_ts − device_ts)` is superseded: it includes the
live delay, which changes between takes.

**Live delay and zero, all takes so far.** "Live to SD" is what must be added to live
`device_ts` to get the SD recording's time. Delay is the median for gaze, measured with
the time events.

| Date | Take or recording | Segment | Gaze delay | Live to SD |
| --- | --- | --- | --- | --- |
| 2026-12-31 | glasses `0e1735e9` (prototype) | 0 | 1.032 s | 0 s |
| | | 1 | 0.114 s | 270.328 s |
| 2027-01-01 | glasses `689c5601` (probe) | 0 | 1.045 s | 0 s |
| | | 1 | 0.113 s | 26.629 s |
| 2027-01-01 | take `b5afeb13` | 0 | 1.024 s | 0 s |
| 2027-01-01 | take `706c5b51` | 0 | 0.079 s | 1.063 s |
| 2027-01-01 | take `497e7774` (12 s) | 0 | 1.039 s | 0 s |
| 2027-01-01 | take `2e79b7a0` | 0 | 1.043 s | 0 s |
| 2027-01-01 | take `39675397` (30 min) | 0 | 0.080 s | 1.048 s |
| 2027-01-01 | take `3c73370e` | 0 | 0.078 s | 1.057 s |
| 2027-01-01 | take `622679db` | 0 | 0.080 s | 1.040 s |
| 2027-01-01 | take `125fb5b5` | 0 | 0.081 s | 1.090 s |
| 2027-01-01 | take `c28a5da8` | 0 | 0.081 s | 1.046 s |
| 2027-01-01 | take `69d237ce` | 0 | 0.081 s | 1.048 s |
| 2027-01-01 | take `31470160` (cable out) | 0 | 1.046 s | 0 s |
| | | 1 | 0.082 s | 51.088 s |
| | | 2 | 0.086 s | 120.926 s |
| 2027-01-01 | take `bcc13cdc` (cable out) | 0 | 1.076 s | 0 s |
| 2027-01-01 | take `23ab83cd` (switched off) | 0 | 1.020 s | 0 s |

- Neither value may be assumed: both differ between takes without any restart.
- So far the delay is about 1 s when both share a zero and about 0.1 s when they do
  not. The cause is unknown.

**Keepalive.** One `rudimentary!keepalive` keeps the signals flowing for 6 s. When the
probe withheld it, the samples stopped about 6.5 s after the last one, without any
error, and restarted from zero when it was sent again. The adapter sends one every 2 s
without waiting for the reply, with at most 3 unanswered.

**Deadlines.** Never put `asyncio.wait_for` around a g3pylib request: a reply that
arrives afterwards ends the library's receiver, and every later call hangs. Only the
live signals and the keepalive use g3pylib; the rest is plain HTTP with a socket timeout.

**Measured on the glasses, 2027-01-01** (firmware 2.3.4, Ethernet, Mac):

| Check | Take | Result |
| --- | --- | --- |
| 60 s, not worn | `b5afeb13` | Gaze 99.82 Hz, IMU 121.08 Hz, magnetometer 9.75 Hz. No anomalies. |
| 5 min, worn | `706c5b51` | Gaze 99.82 Hz, IMU 121.04 Hz, magnetometer 9.76 Hz. No anomalies. Gaze values in 96.4% of rows. |
| 90 s with BITalino, five taps of the PPG clip on the frame at the start and five later | `2e79b7a0` | No anomalies, nothing missing from either device. All ten taps show in the accelerometer. In nine the PPG reaches 0 within 75 ms of it, 75 ms before to 10 ms after, median 35 ms before; in the other, 249 ms after. |
| **30 min with BITalino**, worn, five taps at the start and five at the end | `39675397` | Nothing missing from either device, one segment. Gaze 99.82 Hz, values in 98.1% of rows. One stall: 1.13 s without gaze at 190 s, after which all of it arrived. |
| Four takes of 60 s with BITalino and taps, BITalino restarted each time | `3c73370e`, `622679db`, `125fb5b5`, `c28a5da8` | No anomalies, nothing missing. |
| Live against SD | all takes of the day | Every live sample is on the SD card with the same values, and none is missing within a segment. |
| Ethernet cable out at the recording unit for 5, 15 and 60 s | `31470160` | **5 s**: no data for 14.3 s, then a restart (segment 1). **15 s**: no data for 28.8 s, then a restart (segment 2). **60 s**: live connection lost for the rest of the take, reported 49 s after the last sample. The SD recording has no gap. Every live sample is on it, and all three segments were placed by time events. |
| Ethernet cable out at about 0:48 and left out | `bcc13cdc` | `no_data` after 1 s, then at stop `connection_lost` and `recorder_still_running`, both correct. The glasses recorded on until `tobii-files` stopped them at 187 s, without a gap. All live samples are on the SD card. `stop()` took 20.3 s, over its 10 s limit, because closing the connection waited for an answer; fixed since. |
| Glasses switched off with the power button, about 0:39 | `23ab83cd` | `connection_lost` at once, `recorder_still_running` at stop: the adapter cannot ask glasses that are off. `stop()` took 6.5 s. **The SD recording survives**: after switching on it is complete, 38.1 s long, and ends 0.2 s after the last live gaze sample. |
| 2 min with the debug log of g3pylib and HTTP (`--g3-log`) | `69d237ce` | No anomalies, nothing missing. The log is the basis for a fake server. |
| App killed with `kill -9` after 30 s | `1cdc397b` | The glasses recorded on. The manifest holds the recording's UUID, and the live files are readable up to the last second before the kill. `tobii-files`, 13 s after the kill, stopped the recording at 44.4 s and downloaded it. All 2,992 live gaze samples are on the SD card. |
| Keepalive withheld for 12 s | glasses `689c5601` | Restart as on 2026-12-31. Events sent meanwhile reached only the SD recording. |

- After the cable is back, data takes about 10 s more to return, and single requests can
  still take seconds. In `31470160` the reply to `recorder!stop` came too late although the
  recording had ended, and was wrongly reported as `recorder_still_running`. Since then the
  adapter asks the glasses before reporting it.
- No tested fault lost anything the glasses had recorded: the SD files fill every gap of the
  live stream.

**Taps of the PPG clip on the frame**, placed by the time events (Tobii) and `nSeq` (BITalino).
Offset is when the PPG first reaches 0, relative to the accelerometer passing 1 m/s² per
sample; negative means the PPG is earlier.

BITalino `t` is a lower bound: `t_start` is taken before the start command is sent, so the
first sample is taken later. `min(arrival_ts − nSeq / f)`, over the first 60 s, is an upper
bound for the time of the first sample, since no sample arrives before it is taken. The true
offset lies between the two columns. `t` is written as the lower bound.

| Take | Live delay | Taps | Distance between bounds | Median, lower bound | Median, upper bound |
| --- | --- | --- | --- | --- | --- |
| `2e79b7a0` | 1.043 s | 9 of 10 | 41.6 ms | −35 ms (−75 to +10) | +6 ms (−34 to +52) |
| `39675397`, start | 0.080 s | 5 of 5 | 45.9 ms | −54 ms (−68 to +11) | −8 ms (−22 to +57) |
| `39675397`, 29 min later | 0.080 s | 5 of 5 | 45.9 ms | −44 ms (−63 to +12) | +2 ms (−18 to +58) |
| `3c73370e` | 0.078 s | 6 of 10 | 58.5 ms | −47 ms (−60 to +8) | +11 ms (−2 to +67) |
| `622679db` | 0.080 s | 8 of 10 | 68.5 ms | −69 ms (−78 to −58) | −1 ms (−10 to +10) |
| `125fb5b5` | 0.081 s | 10 of 10 | 44.8 ms | −47 ms (−64 to −3) | −2 ms (−19 to +42) |
| `c28a5da8` | 0.081 s | 8 of 10 | 49.1 ms | −36 ms (−64 to +59) | +13 ms (−15 to +109) |

- **The +10 ms of the 2026-12-31 capture used the upper bound.** Compare it with the last
  column only, not with the lower bound.
- **The spread between takes favours the upper bound, not conclusive**: the standard
  deviation of the six take medians is 7.0 ms, against 12.2 ms for the lower bound. It is
  smaller in 89 to 100% of resamplings, depending on the detection settings, but not
  without `622679db` (7.4 against 6.7 ms).
- Settings, every excluded tap and the full output:
  `docs/measurements/2027-01-01-tap-offsets.md`.
- The minimum is taken over the first 60 s of arrivals, so that it does not depend on take
  length or clock drift. Over the whole of `39675397` it would be 39.6 ms, not 45.9 ms.
- The tenth tap in `2e79b7a0` is at +249 ms, with no clear PPG drop at contact.
- The live delay differs by almost 1 s between these takes, the tap offset by about 15 ms.
  The time events remove the delay.
- The PPG reacts to light and can drop before the clip touches the frame, so this shows
  agreement within tens of milliseconds, not better.

**Clock fit over 30 min** (`39675397`): the time events took 12.6 ms to answer (median), up
to 162 ms. Fitting the 83 fastest gives a drift of 8.6 ppm (15.5 ms over the take) with a
residual of 1.1 ms. Fitting all 181 gives 10.3 ppm and 10.3 ms, because a slow answer is
not delayed equally both ways. Phase 3 should fit the fast ones and may not treat the
epoch as constant.

- Gaps of up to 0.406 s in the magnetometer are in the SD files too: they come from the
  device.
- Gaze rows arrive without values when nobody wears the glasses.

**Anomaly kinds:** `stream_restarted`, `no_data` (no gaze or IMU for more than 1 s),
`connection_lost`, `clock_events_missing`, `recorder_still_running`, `callback_error`.

**At connect:** read `system.ntp-is-synchronized`. If false, surface a prominent
warning in the UI and tag the recording. Do not block, but do not let it pass
silently. Also read `system.time` at start and again at stop and store both; this
gives an independent measurement of host-vs-glasses clock offset and its drift
across the session, which is evaluation material.

**Device-side recording.** Also call `recorder!start` / `recorder!stop`. After
stopping, download the small files over HTTP (`recording.g3`, `gazedata.gz`,
`imudata.gz`, `eventdata.gz`) via `recordings/<uuid>.http-path`. These are full-rate,
written device-side and immune to network loss. `created` in `recording.g3` is not a
safe epoch: it was 1.033 s early on 2026-12-31. `python -m physiosync.devcheck
tobii-files --take <uuid>` repeats a failed download and compares both recordings. It also
recovers a take whose app crashed: it stops the recording on the glasses if it is this take's.

**The scene video mp4 is deliberately not downloaded yet** (~1.2 GB for 30 min);
it is deferred to the playback phase. Everything else about this path is built now.

Live scene video is WebRTC for operator monitoring only, never stored. Call
`webrtc/<uuid>!keep-alive` at least every 5 s or the session terminates at 20 s.

Gaze runs 50 or 100 Hz (configurable on 100 Hz units); IMU accelerometer and
gyroscope ~100 Hz nominal (measured ~121 Hz); magnetometer ~10 Hz. Values the glasses
could not measure are nulls; the row is never dropped.

---

## SCANeR

Specifics are not yet available from the lab, but a real export exists at
`../EDA-Bitalino-Tobii-Example-2/datalogger/` and should be inspected before this
adapter is designed. Its observed shape:

```
user_95_scenario_99923_repeat_1/
├── user_95_scenario_99923_repeat_1.csv        # the telemetry stream
├── user_95_scenario_99923_repeat_1_info.csv   # run metadata
├── objectsLookupTable.json                    # id → object name mapping
└── record/
    ├── criterionResults.csv
    └── simulation.result.db                   # SQLite
```

Note that the folder name already encodes user, scenario, and repeat — the same
hierarchy as this platform's Participant × Scenario × Take. Whether the platform
should parse that naming, or write it, is worth deciding rather than defaulting.

The adapter supports three acquisition modes behind the same interface; build
them in this order.

1. **Post-hoc import.** Nothing captured live. After stopping, read the run's
   export folder and import the telemetry CSV as a stream. Works today with no
   cooperation from the lab. Sufficient, because synchronisation is offline
   anyway.
2. **Log tailing.** Follow the file as it is written, emit new lines as samples.
   Adds live display. Beware flush buffering; arrival timing is not meaningful,
   only the log's own timestamp column is.
3. **REST.** If and when the lab's extension exists.

**Open question to resolve with the lab before this is built:** what the log's
timestamp column actually is — wall clock, seconds since simulation start, or a
frame counter — and whether it is anchored to anything absolute. This determines
how SCANeR ties to the other clocks. Sample data shows median 10 ms spacing with
labels in whole milliseconds and irregular gaps (~60% land exactly on 10 ms), so
the reference axis is the simulator's actual marks, never a synthetic 100 Hz grid.

---

## Replay adapter

Reads a recorded fixture from `fixtures/` and emits it at the correct rates as if
it were live hardware, including burst structure for BITalino. Implements the
same interface. This is what makes the whole pipeline developable and testable
with no hardware attached, and what the sync tests run against.

Supports a speed multiplier (`1.0` for realistic timing, higher for fast tests)
and a seek offset. Implemented in `adapters/replay.py`; the choices below are
recorded in `docs/decisions/0009-replay-per-device-rebasing.md`.

**One adapter per device, emitting the live stream ids.** `replay:bitalino` reads
`bitalino.csv` and emits `bitalino.main`; `replay:tobii` reads `tobii_gaze.csv`
and `tobii_imu.csv` and emits `tobii.gaze`, `tobii.imu` and `tobii.mag`, with
`segment` always 0 (ADR 0017). File names are fixed;
`configure({"dir": ...})` points it at another directory of the same shape.
Downstream code cannot tell replay from live.

**Columns match the live adapters above.** `Sequence` → `nseq`, `Timestamp` →
`arrival_ts`, `DeviceTS` → `device_ts`, `LocalTS` → `local_ts`, `A1 (RAW) Port1`
→ `A1`, other headers lowercased (`Gaze2D_X` → `gaze2d_x`). Empty cells are
`None`. BITalino `t` is computed exactly as live: `t_start + (nseq − nseq_first)/100`.

**Rebasing.** Pacing runs on `Timestamp` for BITalino (never the nominal 100 Hz,
so the Bluetooth arrival pattern is reproduced) and on `DeviceTS` for Tobii. Each
device has one origin, the earliest pacing timestamp across its files, so gaze
and IMU keep their real offset on their shared clock. Relative columns (`nseq`,
`device_ts`) pass through unchanged. Absolute host columns (`arrival_ts`,
`local_ts`) are the **recorded** values plus one constant shift per device, so
they land on the replay's wall clock while keeping burst structure and the
`local_ts − device_ts` jitter the Tobii epoch derivation depends on. They are not
`time.time()`, so output is deterministic and identical at every speed.

**Batching.** Each wake-up emits every sample that is due, one batch per stream.
Batch sizes therefore follow host timer resolution (~1 ms macOS, ~15 ms Windows)
and speed; arrival timing follows the recording. Out-of-order timestamps are
emitted as soon as they are due, never reordered or dropped. At end of file the
adapter goes idle until stopped.

---

## Reference stream

The sync module takes a `reference_stream` identifier from configuration.
Everything else is aligned onto that stream's timestamps. **Nothing in the sync
module names a specific device.**

SCANeR is the intended reference. Until the SCANeR adapter exists, Tobii is the
interim reference — a legitimate choice, since it is NTP-synced and carries
per-sample timestamps. Swapping is a config change plus a re-run of the post-stop
job. The chosen reference is recorded in each take's manifest so recordings are
self-describing.

The reference axis must never be assumed regular. Both candidate references are
irregular.
