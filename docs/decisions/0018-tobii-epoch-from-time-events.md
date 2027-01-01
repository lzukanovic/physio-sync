# 0018 — The Tobii epoch comes from time events, per segment

Replaces the epoch rule `min(local_ts − device_ts)` in `docs/adapters.md`.

**Context.** Live samples arrive late by an amount that differs between takes: 1.024 s in
take `b5afeb13` and 0.079 s in `706c5b51`, one after the other on the same setup, and it
changes again when the stream restarts. `min(local_ts − device_ts)` puts that delay into
the epoch and nothing in the data reveals it. The live stream and the SD recording do not
always share a zero either (they differ by 1.063 s in `706c5b51`).

**Decision.** During a take the adapter sends the glasses a `host-clock` event at the
start, every 10 s, at once after a restart, and before stopping. The glasses stamp it on
the live stream's clock and, in the SD recording, on that recording's clock. Host time is
taken around the request, connecting excluded.

- The epoch of each live segment is fitted from the events in `tobii.clock`, using those
  answered fastest: slow answers skew the fit (`docs/adapters.md`, take `39675397`).
- The SD recording gets its own epoch from the same events in `eventdata.gz`.
- An event that never arrives live gets no row and is counted in `clock_events_missing`.
- The manifest epoch stays null until the post-stop job (Phase 3) derives it.

This uses only the glasses' own interface and involves no other device, so it does not
conflict with ADR 0004.

**Consequences.** On 2026-12-31, 99 events over 17 minutes gave a residual of 0.8 ms and a
drift of 5.5 ppm. In both takes above, live and SD stamps of the same event agree within
1 µs. A segment without any time event cannot be placed through the events alone. Takes
recorded with the prototypes have no live events, so their live files cannot be corrected
this way.
