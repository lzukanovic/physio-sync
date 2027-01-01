# Task 02b — Tobii Pro Glasses 3 adapter

Branch: `task/02b-tobii`, from `main` after Task 02a is merged.

Read `CLAUDE.md`, `docs/adapters.md` ("Contract" and "Tobii"),
`docs/measurements/2026-12-31-joint-capture.md`, `docs/decisions/0009`, `0012`,
`0015` and `0016`, `src/physiosync/adapters/bitalino.py` as the model for lifecycle
and anomalies, `src/physiosync/capture/`, and outside the repo
`../Tobii/tobii-mvp/services/acquisition_service.py` and `../Tobii/tobii_sync_log.py`.

**The glasses are on loan until about 4 January 2027.** Steps 1–5 need them. Get a
real take on disk first, then harden.

## Environment

`conda activate physio_sync_env`. Glasses on Ethernet, cable plugged in before they
are switched on so the clock syncs. Close `tobii-mvp` before running anything here.

## Known before starting

Measured on 2026-12-31 unless marked otherwise.

- **Live samples arrive late by a constant that `min(local_ts − device_ts)` cannot
  see**: 1.032 s, then 0.114 s after a restart. That epoch method is superseded.
- **The live stream can restart by itself mid-take.** `device_ts` returned to about
  zero, 2.94 s of gaze were lost, and the library reported nothing.
- **`recorder!send-event` ties the clocks together**: residual 0.8 ms over 99 events.
- **Accelerometer/gyroscope and magnetometer are two streams in one signal.** Each
  has strictly increasing timestamps alone (124,944 and 10,040 rows in the SD file,
  no inversions). Interleaved, they run backwards 1,255 times. No row carries both.
- **The live feed freezes after a restart** (from reading the code):
  `LiveFeed._decimate` compares each time with the last one kept, so after a jump
  from 267 to 0 it keeps nothing until 267 is reached again.
- **g3pylib can hang** (from reading the code). If its receiver task ends, pending
  requests never complete, including the keepalive. Put a deadline on every call.
- **The prototype's order works**: `recorder!start`, then subscribe, then keepalive.

## Scope

1. **Streams.** Split by sensor, so every stream stays strictly increasing and
   nothing is reordered:

   | Stream | Content |
   | --- | --- |
   | `tobii.gaze` | the prototype's gaze columns, in `replay:tobii` naming |
   | `tobii.imu` | accelerometer and gyroscope |
   | `tobii.mag` | magnetometer |
   | `tobii.clock` | one row per time event, see 3 |

   Each carries `device_ts`, `local_ts` and `segment`. Make `replay:tobii` emit the
   same gaze, IMU and magnetometer streams from the existing fixture files. Record
   the split in an ADR; it settles the IMU ordering item in `docs/plan.md`.

2. **Restarts.** When a stream's `device_ts` goes backwards, increment `segment` and
   record a `stream_restarted` anomaly with the last and first values. The take
   continues. `segment` starts at 0. Epochs are per segment and are derived in
   Phase 3; the manifest epoch stays `null`. Decide what `coverage_local` means when
   a stream has several segments, and document it.

3. **Time events.** Every 10 s, and at once after a start or a restart, send a
   `host-clock` event with the host time. Subscribe to the live event signal and
   write the event's `device_ts` with `host_before`, `host_after` and a counter, as
   measured around the request. This relates live time to host time within each
   segment; the same events in `eventdata.gz` do so for the SD recording. It uses
   only the Tobii API (ADR 0004). Verify that live events share the gaze time base
   and still arrive after a restart. Supersede the epoch rule in `docs/adapters.md`
   with an ADR.

4. **Adapter** `src/physiosync/adapters/tobii.py`, id `tobii`, on the app's event loop.
   - Configuration: `host` (name or IP), `gaze_hz` (50 or 100, default 100).
   - `probe()` connects and reports serial, firmware, battery, SD-card state, gaze
     frequencies and NTP state. Tag `tobii.ntp_not_synchronized` if false. Refuse if
     the glasses are already recording; never stop a recording this app did not start.
   - `start()` starts the SD recording, then the streams, and returns on the first
     gaze sample or fails with a message the operator can act on. If it fails after
     `recorder!start`, it stops that recording.
   - `stop()` returns within 10 s with the cable unplugged. If the SD recording
     could not be stopped, record `recorder_still_running`: it keeps recording.
   - Record a stall of more than 1 s as `no_data`, as BITalino does.
   - Keep the recording's UUID in the manifest. `StopInfo` needs a field for it.

5. **Device files.** After stop, `devcheck` downloads `recording.g3` and the gaze,
   IMU and event files named in it into `<take>/tobii_device/`. Use a new connection
   per request: the glasses close it after serving a file. Skip the scene video. A
   failed download never harms the take and can be repeated by take UUID.

6. **Live feed.** When a stream's time goes backwards, clear that stream's last-kept
   times and buffer, with a test.

7. **`devcheck tobii`** with `--host`, `--gaze-hz`, `--seconds`, `--calibrate`, and
   `devcheck both` for the two devices in one take. Report per stream: count, rate,
   segments, gaps, and live samples missing compared with the SD files.

8. **Tests without hardware**, using a fake `g3pylib` connection: normal run, restart,
   stall, keepalive that never returns, disconnect before `stop()`, failure after
   `recorder!start`, NTP not synchronized, glasses already recording.

## Out of scope

WebRTC live view, calibration screen, discovery, automatic reconnection, the
frontend, Parquet, epoch fitting, resampling.

## Hardware checks

Write the results into `docs/adapters.md` with date and take UUID. All eight are done
(2027-01-01).

1. 60 seconds, then 5 minutes: no unexplained gaps, device files downloaded.
2. First a 90 s rehearsal of `devcheck both`, with taps and download; fix what fails.
   Then `devcheck both`, 30 minutes, with **exactly five** one-second taps of the PPG clip
   on the frame at the start and five at the end. Main evaluation recording.
3. Four takes of 60 s with both devices and five taps per cue, instead of two of 5 minutes,
   because each restarts the BITalino. Done on 2027-01-01
   (`docs/measurements/2027-01-01-tap-offsets.md`).
4. Withhold the keepalive: done with a probe on 2027-01-01, the stream restarts.
5. Unplug the cable for 5 s, 15 s and 60 s (15 s should cause a restart): what the take, the
   SD recording and `stop()` do.
6. Switch the glasses off mid-take: `stop()` still finalises the take.
7. One 2-minute take with g3pylib's debug log saved to a file, as the basis for a fake
   server once the glasses are gone.
8. Kill the app with `kill -9` mid-take, then `tobii-files` on that take (ADR 0019).

Keep every take from these checks and back them up. They cannot be repeated later.

## Done when

- `python -m physiosync.devcheck both` records 30 minutes, finalises the manifest and
  downloads the device files.
- Hardware checks 1, 2, 5 and 6 are run and written into `docs/adapters.md`.
- `pytest` passes with no hardware attached.

## Watch for

**A restart that looks like normal data.** The prototype recorded straight through one
and nobody noticed. Every consumer of `device_ts` must know about segments.

**Blocking the event loop.** Samples are stamped with `local_ts` on it. Downloads and
name lookups must not run there during a take.
