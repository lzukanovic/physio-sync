"""Run one capture end to end from the command line and print what landed on disk.

python -m physiosync.devcheck replay --seconds 30 [--speed 1]
python -m physiosync.devcheck bitalino --address 98:D3:C1:FD:ED:B7 --channels 1 --seconds 60
python -m physiosync.devcheck tobii --host tg03b-080203110741.local --seconds 60
python -m physiosync.devcheck both --host ... --address ... --channels 1 --seconds 1800 [--calibrate]
python -m physiosync.devcheck tobii-files --take b5afeb13   # repeat a failed download
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import time
from itertools import pairwise
from statistics import median

from physiosync import config
from physiosync.adapters.tobii import calibrate
from physiosync.adapters.tobii_files import compare, fetch_recording
from physiosync.capture.session import SessionError, SessionManager
from physiosync.capture.writer import raw_path

LAST_TAPS_S = 60.0  # before the end


def cue(text: str) -> None:
    """Tell the operator to act now, and ring the terminal bell."""
    print(f"\a\n>>> {time.strftime('%H:%M:%S')} {text}\n", flush=True)


async def run(configs: dict[str, dict], seconds: float, taps: bool = False):
    settings = config.load()
    manager = SessionManager(settings.data_root, settings.reference_stream)
    take = await manager.start(configs)
    print(f"recording {seconds:g} s", flush=True)
    try:
        if taps:  # start() returned, so every device has delivered its first sample
            cue("BOTH DEVICES ARE RECORDING. TAP NOW: five taps, hold each for one second.")
            left = min(LAST_TAPS_S, seconds / 2)
            await asyncio.sleep(seconds - left)
            cue(f"TAP AGAIN NOW: five taps, hold each for one second. {left:.0f} s left.")
            await asyncio.sleep(left)
        else:
            await asyncio.sleep(seconds)
    finally:  # Ctrl-C ends the capture early but keeps the take
        manifest = await manager.stop()
        if taps:
            cue("Recording finished. Keep the glasses connected until the files are downloaded.")
        report(take, manifest)
    return take


def run_calibration(host: str, attempts: int = 3) -> None:
    for i in range(1, attempts + 1):
        cue(f"CALIBRATION {i}/{attempts}: look at the centre of the marker card, 50-100 cm away.")
        time.sleep(5)
        if calibrate(host):
            cue("Calibration succeeded.")
            return
    raise SystemExit("physiosync: calibration failed, nothing was recorded")


def log_to_file(path: str) -> None:
    """Everything exchanged with the glasses, as the basis for a fake server."""
    console = logging.StreamHandler()
    console.setLevel(logging.WARNING)
    file = logging.FileHandler(path, mode="x", encoding="utf-8")
    file.setFormatter(logging.Formatter("%(created).6f %(name)s %(message)s"))
    logging.getLogger().addHandler(console)
    for name in ("g3pylib", "websockets", "physiosync.adapters.tobii"):
        logging.getLogger(name).setLevel(logging.DEBUG)
        logging.getLogger(name).addHandler(file)


def report(take, manifest) -> None:
    print(take)
    for aid, info in manifest.device_info.items():
        print(f"  {aid}: {info}")
    epochs: dict[int, float] = {}  # Tobii segment -> host time of its zero, from the time events
    clock = raw_path(take / "raw", "tobii.clock")
    if clock.exists():
        with gzip.open(clock, "rt") as f:
            events = [e for e in map(json.loads, f) if e["host_after"] is not None]
        for seg in {e["segment"] for e in events}:
            epochs[seg] = median(
                (e["host_before"] + e["host_after"]) / 2 - e["device_ts"]
                for e in events
                if e["segment"] == seg
            )
    for sid, info in manifest.streams.items():
        with gzip.open(raw_path(take / "raw", sid), "rt") as f:
            rows = [json.loads(line) for line in f]
        print(f"  {sid:<15} lines={len(rows):<7} manifest n_samples={info.n_samples}")
        if len(rows) > 1 and "nseq" in rows[0]:
            nseq, arrival = [r["nseq"] for r in rows], [r["arrival_ts"] for r in rows]
            # Rate between the least delayed samples near each end. Bluetooth can lag by 750 ms and
            # catch up, which skews a fit over all samples (100.20 Hz on a 60 s take) but not these.
            delay = [a - n / info.nominal_hz for a, n in zip(arrival, nseq)]
            quarter = max(1, len(rows) // 4)
            i = min(range(quarter), key=delay.__getitem__)
            j = min(range(len(rows) - quarter, len(rows)), key=delay.__getitem__)
            hz = (nseq[j] - nseq[i]) / (arrival[j] - arrival[i])
            missing = nseq[-1] - nseq[0] + 1 - len(nseq)
            print(
                f"    nseq {nseq[0]}..{nseq[-1]}, missing {missing}; "
                f"{hz:.4f} Hz against the host clock (nominal {info.nominal_hz:g}); "
                f"longest arrival gap {max(b - a for a, b in pairwise(arrival)):.3f} s"
            )
        if rows and "segment" in rows[0]:
            report_segments(rows, info, epochs)
    for w in manifest.warnings:
        print(f"  warning: {w}")
    print(f"  anomalies: {len(manifest.anomalies)}")
    for a in manifest.anomalies[:20]:
        print(f"    {a.kind} {a.stream_id}: {a.detail}")


def report_segments(rows: list[dict], info, epochs: dict[int, float]) -> None:
    for s in info.segments:
        seg = [r for r in rows if r["segment"] == s.segment]
        t = [r["device_ts"] for r in seg]
        line = f"    segment {s.segment}: {len(t)} samples, device_ts {t[0]:.3f}..{t[-1]:.3f}"
        if len(t) > 1:
            steps = [b - a for a, b in pairwise(t)]
            typical = median(steps)
            line += f", longest step {max(steps):.3f} s, backwards {sum(d <= 0 for d in steps)}"
            if info.channels:
                line += f", {(len(t) - 1) / (t[-1] - t[0]):.3f} Hz"
                line += f", gaps {sum(d > 2.5 * typical for d in steps)}"
        if info.channels:
            arrival = [r["local_ts"] for r in seg]
            gap = max((b - a for a, b in pairwise(arrival)), default=0.0)
            empty = sum(all(r[c] is None for c in info.channels) for r in seg)
            line += f", longest arrival gap {gap:.3f} s, rows without values {empty}"
            if s.segment in epochs:
                late = median(a - x for a, x in zip(arrival, t)) - epochs[s.segment]
                line += f", arrives {late:.3f} s late (median)"
        print(line)


def device_files(take) -> bool:
    """Download the SD files of a Tobii take and compare. A failure never touches the take."""
    try:
        print(f"SD files: {fetch_recording(take)}")
    except (OSError, ValueError) as e:
        print(f"SD files not downloaded: {e}")
        print(f"Try again: python -m physiosync.devcheck tobii-files --take {take.name}")
        return False
    result = compare(take)
    if result["cut_off"]:
        print(f"  live files without a proper ending, read as far as possible: {result['cut_off']}")
    for seg, s in result["shift"].items():
        print(
            f"  segment {seg}: SD time = device_ts + {s['shift_s']:.6f} s, "
            f"from {s['events']} events within {s['spread_s'] * 1e6:.0f} us"
        )
    for sid, r in result["streams"].items():
        print(f"  {sid:<15} " + ", ".join(f"{k} {v}" for k, v in r.items()))
    return True


def find_take(data_root, name: str):
    found = [p for p in (data_root / "takes").iterdir() if p.name.startswith(name)]
    if len(found) != 1:
        raise SystemExit(f"physiosync: {len(found)} takes start with {name!r}")
    return found[0]


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m physiosync.devcheck")
    sub = p.add_subparsers(dest="device", required=True)
    replay = sub.add_parser("replay")
    replay.add_argument("--speed", type=float, default=1.0)
    bitalino = sub.add_parser("bitalino")
    tobii = sub.add_parser("tobii")
    both = sub.add_parser("both", help="BITalino and Tobii in one take, with cues to tap")
    for s in (bitalino, both):
        s.add_argument("--address", required=True)
        s.add_argument("--channels", type=int, nargs="+", required=True, metavar="1-6")
        s.add_argument("--hz", type=int, default=100)
    for s in (tobii, both):
        s.add_argument("--host", required=True, help="name or IP address of the glasses")
        s.add_argument("--gaze-hz", type=int, default=100, choices=(50, 100))
        s.add_argument("--calibrate", action="store_true", help="calibrate before the take")
        s.add_argument("--g3-log", metavar="FILE", help="save all traffic with the glasses")
    for s in (replay, bitalino, tobii, both):
        s.add_argument("--seconds", type=float, default=10.0)
    again = sub.add_parser("tobii-files")
    again.add_argument("--take", required=True, help="take UUID, or the start of it")
    a = p.parse_args()
    if a.device == "tobii-files":
        try:
            root = config.load().data_root
        except config.ConfigError as e:
            raise SystemExit(f"physiosync: configuration error: {e}") from None
        raise SystemExit(0 if device_files(find_take(root, a.take)) else 1)
    if a.device == "replay":
        configs = {aid: {"speed": a.speed} for aid in ("replay:bitalino", "replay:tobii")}
    else:
        configs = {}
        if a.device in ("bitalino", "both"):  # first: it can take a minute to connect
            configs["bitalino"] = {"address": a.address, "channels": a.channels, "hz": a.hz}
        if a.device in ("tobii", "both"):
            configs["tobii"] = {"host": a.host, "gaze_hz": a.gaze_hz}
    try:
        if "tobii" in configs:
            if a.g3_log:
                log_to_file(a.g3_log)
            if a.calibrate:
                run_calibration(a.host)
        take = asyncio.run(run(configs, a.seconds, taps=a.device == "both"))
        if "tobii" in configs and not device_files(take):
            raise SystemExit(1)
    except config.ConfigError as e:
        raise SystemExit(f"physiosync: configuration error: {e}") from None
    except (SessionError, ValueError, OSError) as e:
        raise SystemExit(f"physiosync: {e}") from None


if __name__ == "__main__":
    main()
