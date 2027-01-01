"""Run one capture end to end from the command line and print what landed on disk.

python -m physiosync.devcheck replay --seconds 30 [--speed 1]
python -m physiosync.devcheck bitalino --address 98:D3:C1:FD:ED:B7 --channels 1 --seconds 60
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
from itertools import pairwise

from physiosync import config
from physiosync.capture.session import SessionError, SessionManager
from physiosync.capture.writer import raw_path


async def run(configs: dict[str, dict], seconds: float) -> None:
    settings = config.load()
    manager = SessionManager(settings.data_root, settings.reference_stream)
    take = await manager.start(configs)
    print(f"recording {seconds:g} s", flush=True)
    try:
        await asyncio.sleep(seconds)
    finally:  # Ctrl-C ends the capture early but keeps the take
        manifest = await manager.stop()
        report(take, manifest)


def report(take, manifest) -> None:
    print(take)
    for aid, info in manifest.device_info.items():
        print(f"  {aid}: {info}")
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
    for w in manifest.warnings:
        print(f"  warning: {w}")
    print(f"  anomalies: {len(manifest.anomalies)}")
    for a in manifest.anomalies[:20]:
        print(f"    {a.kind} {a.stream_id}: {a.detail}")


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m physiosync.devcheck")
    sub = p.add_subparsers(dest="device", required=True)
    replay = sub.add_parser("replay")
    replay.add_argument("--speed", type=float, default=1.0)
    bitalino = sub.add_parser("bitalino")
    bitalino.add_argument("--address", required=True)
    bitalino.add_argument("--channels", type=int, nargs="+", required=True, metavar="1-6")
    bitalino.add_argument("--hz", type=int, default=100)
    for s in (replay, bitalino):
        s.add_argument("--seconds", type=float, default=10.0)
    a = p.parse_args()
    if a.device == "replay":
        configs = {aid: {"speed": a.speed} for aid in ("replay:bitalino", "replay:tobii")}
    else:
        configs = {"bitalino": {"address": a.address, "channels": a.channels, "hz": a.hz}}
    try:
        asyncio.run(run(configs, a.seconds))
    except config.ConfigError as e:
        raise SystemExit(f"physiosync: configuration error: {e}") from None
    except (SessionError, ValueError) as e:
        raise SystemExit(f"physiosync: {e}") from None


if __name__ == "__main__":
    main()
