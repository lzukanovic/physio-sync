# 0019 — Recovering the SD recording of a take left open by a crash

Amends ADR 0017, which stored the UUID of the recording on the glasses at stop.

**Context.** If the app crashes during a take, `stop()` never runs. The glasses keep
recording, and without the UUID nothing links the take to that recording.

**Decision.**

- `StreamEpochs` has an `info` field, like `StopInfo`. The manifest is written after each
  adapter starts, not after the last one: the next device can take a minute to connect.
- `devcheck tobii-files` accepts a take without an end. It stops the recording if the UUID is
  this take's, downloads the files, and compares them with the live files as far as those can
  be read. It names the live files that have no proper ending.
- **It refuses a take whose files were written to in the last 10 s.** A crashed take and a
  running one look the same in the manifest, and stopping the recording of a running take
  would lose data. The writer writes every second while data arrives.
- It changes neither the manifest nor the live files. Finalising such a take is Phase 6.

**Consequences.** A crash while the adapter is still starting, about 3 s, leaves no UUID; the
recording must then be stopped on the glasses by hand. The 10 s check does not recognise a
running take that has received nothing for that long. Checked on the glasses in take
`1cdc397b` with `kill -9`.
