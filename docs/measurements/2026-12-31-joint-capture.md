# First joint capture, 2026-12-31

BITalino and Tobii Glasses 3 recorded together on one Mac with the two prototypes,
glasses on Ethernet. Measured results; analysis done once, not yet in code.

## Files

| What | Where (relative to the thesis `Code/` directory) |
|---|---|
| BITalino | `Bitalino/bitalino-mvp/recordings/recording_20261231_195130.csv` |
| Tobii live | `Tobii/tobii-mvp/recordings/tobii_{gaze,imu}_20261231_200828.csv` |
| Tobii SD card | `Tobii/tobii-sync/20261231T185111Z_0e1735e9/` (scene video only on the card) |
| Clock log | `Tobii/tobii-sync/clock_20261231_195140.csv`, written by `Tobii/tobii_sync_log.py` |

## BITalino

- 100,715 samples over 16 min 47 s, every `nSeq` step equal to 1.
- **`nSeq` does not wrap at 16 bits**: it passes 65,536 and ends at 100,714.
- Rate against the host clock 100.0007 Hz (7 ppm), about 7 ms over this take.
- Longest gap between arrivals 160 ms.

## Tobii

- **The live stream restarted mid-capture.** Arrivals stalled for 6.3 s at 257 s.
  At 269 s `device_ts` went from 267.845 back to 0.452 (gaze) and 0.285 (IMU), and
  2.94 s of gaze never arrived. The prototype reported nothing. Cause unknown.
  The SD recording has no gap.
- **One take can therefore contain several epochs per stream.** A single
  `min(local_ts − device_ts)` over the take is wrong after a restart.
- **Live samples arrive late by a constant that changes on restart**: 1.032 s
  (median) before it, 0.114 s after. `min(local_ts − device_ts)` includes this
  delay in the epoch and cannot detect it.
- Before the restart, live `device_ts` equals the SD recording's timestamp exactly
  (the prototype starts `recorder!start` first). After it, the two differ by
  270.328 s.
  **Corrected 2027-01-01:** the shared zero held for this take only. In take `706c5b51`
  live and SD time differ by 1.063 s from the start, without a restart. All takes are
  compared in `docs/adapters.md`.
- All 100,580 valid live gaze samples were found in the SD recording by content.
- IMU timestamps run backwards in the SD file too, so the inversions come from the
  device, not from network delivery.
- `recording.g3` `created` is 1.033 s earlier than the recording's timestamp zero as
  measured with events. It is not a safe epoch.

## Host clock to glasses clock

`recorder!send-event` carrying the host time, every 10 s: 99 of 99 stored, median
round trip about 6 ms. Fitting those pairs gives the host time of the recording's
zero with a residual of 0.8 ms and a drift of 5.5 ppm. This uses only the Tobii API,
so it does not conflict with ADR 0004. Proposed as the epoch method for Task 02b.

## Check against a shared physical event

The PPG clip was tapped on the glasses frame at the start and end. Placing Tobii on
host time with the events, and BITalino by `nSeq`:

- 10 of 17 accelerometer spikes have a PPG drop within 50 ms: median +10 ms,
  range −1 to +32 ms (positive: PPG later).
- One more is 127 ms away. The other six have no PPG drop near them.
- The number of taps was not noted, so unmatched spikes cannot be classified.
- With `min(local_ts − device_ts)` the same taps would be about 1 s apart.

The accelerometer threshold was 1 m/s² per sample; the PPG drop is the signal
reaching 0. The PPG reacts to light, so this measures tens of milliseconds, not less.
