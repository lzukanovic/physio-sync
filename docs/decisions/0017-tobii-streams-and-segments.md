# 0017 — Tobii streams per sensor, segments, and the recording on the glasses

Amends ADR 0009 (replay streams) and ADR 0012 (`coverage_local`).

**Context.** The IMU signal mixes accelerometer/gyroscope and magnetometer samples. Each
is strictly increasing in `device_ts` alone; interleaved they run backwards at every
magnetometer batch. The live stream can also restart from zero in the middle of a take:
it did on 2026-12-31, and a probe on 2027-01-01 (glasses recording `689c5601`) reproduced
it by withholding the keepalive. g3pylib reports nothing in either case.

**Decision.**

- **One stream per sensor**: `tobii.gaze`, `tobii.imu` (accelerometer, gyroscope) and
  `tobii.mag`, plus `tobii.clock` for the time events. Nothing is reordered. Replay emits
  the same three sensor streams from the unchanged fixture files.
- **Every row carries `segment`**, starting at 0. One counter is shared by all four
  streams, since separate counters drift apart when a slow stream has no samples in a
  short segment. When a stream goes backwards, the counter goes up, what was last seen of
  all four is cleared, and a `stream_restarted` anomaly is recorded. The take continues.
- **Gaze, IMU and magnetometer are compared only with themselves.** Their samples can lag
  each other by seconds without a restart. A clock event, which arrives in about 0.02 s,
  also counts as a restart if it is more than 3 s behind the newest sample of any stream.
- **Signals are handled in arrival order**, in g3pylib's receiver. Its separate queues lose
  the order between signals when a burst arrives. This overrides a private method of the
  pinned g3pylib commit. In both known restarts the last old sample arrived at least 2.1 s
  before the first new one.
- **`coverage_local` is null for a stream with several segments.** Each segment has its own
  zero, so one interval across them would look valid and be wrong. `segments` in the
  manifest holds the interval and sample count of each.
- **The adapter records on the SD card during every take** and stops only a recording it
  started. Its UUID is stored in `device_info`, through a new `info` field of `StopInfo`.
- **Cancelling a take does not delete its recording from the SD card.** The take folder is
  deleted, and with it the UUID that links the two. The recording is stopped and kept: a
  cancel by mistake then loses nothing measured by the glasses, and this app never
  deletes from the card. The operator must be told, since they will expect it to be gone
  (`docs/ui-notes.md`).

**Consequences.** Every consumer of `device_ts` must use it together with `segment`. Cancelled
takes fill the card until someone deletes them on the glasses. If a stream had no samples at
all in one segment and is also the first to arrive in the next, those first samples get the
previous segment's number until another stream reveals the restart. This has not been seen.
