# Task 02a — BITalino adapter

Branch: `task/02a-bitalino`. Requires Task 01 merged.

Read `CLAUDE.md`, `docs/adapters.md` ("Contract" and "BITalino"),
`docs/decisions/0006`, `0010`, `0012` and `0013`, `src/physiosync/adapters/`,
`src/physiosync/capture/session.py`, and in `../Bitalino/bitalino-mvp/`:
`utils/plux_loader.py`, `models/device.py`, `services/acquisition_service.py`.

**The hardware is on loan until about 4 January 2027.** Reach a real capture on
the device early, then harden. Anything that needs the device comes before
anything that does not.

## Environment

`conda activate physio_sync_env` (Python 3.10). The device pairs with code `1234`
and only one program can hold its Bluetooth connection: stop `bitalino-mvp`
before running anything here. Run from the terminal application that already has
macOS Bluetooth permission.

## Known before starting

Found by reading the code and the prototype's recordings on 2026-12-31.

- **The macOS helper is not executable.** `M1_310/bth_macprocess` is committed as
  mode 100644. In `bitalino-mvp`, which works, the `M1_311` copy is 100755 while
  the untouched `M1_310` copy is 100644. The SDK spawns this helper, so expect the
  connection to fail on 3.10 until it is `chmod +x`. Confirm, then commit the mode
  for both Mac folders and note it in the vendor README, which says the folders
  are unmodified.
- **The prototype's loader is wrong for Intel Macs.** It builds `Intel_310`; the
  folder is `MacOS/Intel310`.
- **The session manager calls `probe()` before `configure()`.** The Bluetooth
  address arrives in the configuration, so `probe()` cannot know it.
- **A failed start leaks probed adapters.** `_discard()` stops only adapters that
  were started. If `probe()` holds a connection and a later adapter fails, nothing
  closes it.
- **`StopInfo.anomalies` is discarded.** The session manager reads only
  `n_samples`. A disconnect would leave no trace in the take.
- **`nSeq` does not wrap at 16, 256 or 65,536.** The 2026-12-31 capture reaches
  100,714 with every step equal to 1 (`docs/measurements/2026-12-31-joint-capture.md`).
  Update `docs/adapters.md`, which leaves this open.
- **`nSeq` need not start at 0, and gaps are real.**
  `ecg_recording_20251121_184318.csv` starts at 12 and has one step of 5.

## Scope

1. **Session manager changes**, no more than the adapter needs:
   - call `configure()`, then `probe()`, then `start()`; read `streams` after
     `configure()`, since the channels define the columns;
   - on any failure, `stop()` every adapter created, started or not (the contract
     already requires `stop()` to be safe if never started);
   - keep anomalies: add an `anomalies` list to the manifest, filled at stop.

   Record these in one ADR and update `docs/adapters.md` and `docs/data-model.md`.

2. **Binary loader**, as specified in `docs/adapters.md`. Import `plux` only when
   the adapter is used, so the app and the tests run on a machine without it.

3. **Adapter** `src/physiosync/adapters/bitalino.py`, id `bitalino`, stream
   `bitalino.main`, registered in `ADAPTERS`.
   - Configuration: `address`, `channels` (subset of 1–6), `hz` (1, 10, 100 or
     1000; default 100). Reject anything else with `ValueError`.
   - Columns `t`, `arrival_ts`, `nseq`, then `A1`..`A6` for the chosen channels,
     matching what `replay:bitalino` emits.
   - `loop()` blocks, so it runs on its own thread, and the callback calls the
     sink directly (ADR 0006). An exception must never escape the callback.
   - `probe()` reports battery in `info`.
   - `start()` returns only once the device has accepted the start command, or
     raises with a message the operator can act on. It must time out.
   - `stop()` always returns within a few seconds, including when no more frames
     arrive. The prototype stops by returning `True` from the next frame, which
     never comes after a disconnect. The SDK exposes `interrupt()` and
     `setTimeout()`; establish what they do on the device.
   - Every `nSeq` step other than 1, a first `nSeq` other than 0, and a lost
     connection each become an `Anomaly`. Nothing is corrected.

4. **`t` when the first `nSeq` is not 0.** `docs/adapters.md` gives
   `t_start + nSeq / f` for the live adapter but `(nseq − nseq_first)` for replay.
   Decide which is right for live capture from what the device does, fix the
   document, and say why in the ADR.

5. **`devcheck bitalino`** with `--address`, `--channels`, `--hz` and `--seconds`.
   Prints battery, sample count, measured rate, `nSeq` gaps and anomalies. The
   existing `devcheck replay` keeps working.

6. **Tests without hardware**, using a fake `plux` module: normal run, gap,
   non-zero first `nSeq`, `loop()` raising mid-capture, no more frames before
   `stop()`, `stop()` before `start()`, connection failure, and a second adapter
   failing after this one was probed.

## Out of scope

Automatic reconnection (Phase 6), the frontend, Tobii, Parquet, signal
processing, device discovery UI.

## Hardware checks

Run on the real device, and write the measured results into `docs/adapters.md`
with the date and take UUID.

1. 60 seconds, then 5 minutes, at 100 Hz: no unexplained gaps, valid manifest.
2. 30 minutes at 100 Hz, for the evaluation. Can wait until Tobii is recorded too.
3. 1000 Hz for 70 seconds: `nSeq` stays continuous and the writer keeps up.
4. Stop, then start again at once, five times: the device reconnects each time.
5. Carry the device out of range and back: what the SDK does, how long until it
   notices, and whether `nSeq` shows the loss.
6. Switch the device off mid-capture: `stop()` still finalises the take.
7. The live-feed topology check by wall time (ADR 0013), with a stalled client.

Keep the takes from checks 2, 5 and 6. They are evaluation data and future replay
fixtures, and they cannot be recorded again once the device is returned.

## Done when

- `python -m physiosync.devcheck bitalino --address <MAC> --channels 1 --seconds 300`
  writes a complete take and reports no unexplained gaps.
- Hardware checks 1 and 3–6 are run and their results are in `docs/adapters.md`.
- `pytest` passes with no hardware attached.

## Watch for

**A stop that hangs.** It looks fine whenever the device behaves, and loses the
take on the day it does not. Checks 5 and 6 exist for this.

**Trusting `arrival_ts`.** It records Bluetooth delivery, not sampling. It must
not influence `t`.
