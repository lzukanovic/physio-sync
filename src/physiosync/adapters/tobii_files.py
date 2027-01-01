"""The recording on the glasses' SD card: download its small files and compare the live capture.

Blocking: run it after the take, never on the event loop during one.
"""

from __future__ import annotations

import gzip
import json
import math
import os
import time
import zlib
from bisect import bisect_left
from pathlib import Path
from statistics import median

from physiosync.adapters.tobii import (
    CLOCK,
    GAZE,
    IMU,
    MAG,
    _resolve,
    gaze_values,
    http_request,
    imu_values,
    rest,
)
from physiosync.capture.writer import raw_path
from physiosync.store.manifest import read_manifest

MATCH_S = 0.002  # samples are at least 8 ms apart, and the files round to a microsecond
STILL_WRITING_S = 10.0  # a running take writes to disk every second


def fetch_recording(take: Path) -> Path:
    """Download recording.g3 and the gaze, IMU and event files into ``<take>/tobii_device/``.

    Safe to repeat: complete files are kept, a partial one is never left under its real name.
    Skips the scene video. Raises OSError with a message for the operator.
    """
    manifest = read_manifest(take / "manifest.json")
    if manifest.stopped_utc is None:  # crashed, or still running: then it must not be stopped
        age = time.time() - max(f.stat().st_mtime for f in (take / "raw").iterdir())
        if age < STILL_WRITING_S:
            raise OSError(
                "this take was written to a moment ago and may still be recording. If the app "
                f"crashed, wait {STILL_WRITING_S:.0f} s and try again"
            )
    info = manifest.device_info.get("tobii", {})
    uuid = info.get("recording_uuid")
    if not uuid:
        raise OSError("this take has no recording on the glasses")
    ip = _resolve(info["host"])
    # Left running because stop() could not reach the glasses. Only ever this take's own.
    if rest(ip, "GET", "recorder.uuid") == uuid and not rest(ip, "POST", "recorder!stop", []):
        raise OSError(f"recording {uuid} is still running and could not be stopped")
    dest = take / "tobii_device"
    dest.mkdir(exist_ok=True)
    base = rest(ip, "GET", f"recordings/{uuid}.http-path")
    content = http_request(ip, "GET", base, timeout=30)
    meta = json.loads(content)
    for kind in ("gaze", "imu", "events"):
        name = (meta.get(kind) or {}).get("file")
        if not name:
            raise OSError(f"recording {uuid} has no {kind} file")
        target = dest / Path(name).name  # the name comes from the device: never leave dest
        if not target.exists():
            data = http_request(ip, "GET", f"{base}/{name}", timeout=30)
            try:
                gzip.decompress(data)
            except (OSError, EOFError) as e:
                raise OSError(f"{name} arrived damaged: {e!r}") from e
            _save(target, data)
    _save(dest / "recording.g3", content)  # last: its presence means the folder is complete
    return dest


def _save(path: Path, data: bytes) -> None:
    part = path.with_name(path.name + ".part")
    part.write_bytes(data)
    os.replace(part, path)


def _lines(path: Path) -> list[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def _live_lines(path: Path) -> tuple[list[dict], bool]:
    """Rows of a live capture file, and whether it is complete. After a crash of the app it has no
    proper ending; everything up to the first unreadable byte or line is used."""
    d, text, data = zlib.decompressobj(wbits=31), b"", path.read_bytes()
    try:
        for i in range(0, len(data), 1024):  # in pieces: an error loses only its own piece
            text += d.decompress(data[i : i + 1024])
    except zlib.error:
        return _rows(text)[0], False
    rows, clean = _rows(text)
    return rows, clean and d.eof


def _rows(text: bytes) -> tuple[list[dict], bool]:
    *lines, rest = text.split(b"\n")
    rows = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            return rows, False
    return rows, not rest


def _same(a, b) -> bool:
    if a is None or b is None:
        return a is b
    return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)


def compare(take: Path) -> dict:
    """Match every live sample to the SD files by time, then compare the values.

    The time events, present on both sides, give the shift from each live segment to the SD
    recording's time. ``missing`` counts SD samples between the first and last live one that never
    arrived. ``after`` counts those recorded after the last live one: the live stream runs late.
    ``cut_off`` names the live files without a proper ending, left by a crash.
    """
    dev = take / "tobii_device"
    meta = json.loads((dev / "recording.g3").read_bytes())

    def files(kind):
        return _lines(dev / Path(meta[kind]["file"]).name)

    live_files = {sid: _live_lines(raw_path(take / "raw", sid)) for sid in (GAZE, IMU, MAG, CLOCK)}

    sent = {}  # (n, host time) identifies an event; another program may send the same tag
    for e in files("events"):
        data = e["data"]
        if e["type"] == "event" and data.get("tag") == "host-clock":
            sent.setdefault(data["object"].get("n"), []).append((data["object"], e["timestamp"]))
    shifts: dict[int, list[float]] = {}
    for row in live_files[CLOCK][0]:
        for obj, t in sent.get(row["n"], ()):
            if row["host_before"] is not None and abs(obj["host"] - row["host_before"]) < 5:
                shifts.setdefault(row["segment"], []).append(t - row["device_ts"])
    shift = {seg: median(v) for seg, v in shifts.items()}

    sd: dict[str, list] = {GAZE: [], IMU: [], MAG: []}
    for e in files("gaze"):
        sd[GAZE].append((e["timestamp"], gaze_values(e["data"])))
    for e in files("imu"):
        for sid, values in imu_values(e["data"]):
            sd[sid].append((e["timestamp"], values))

    streams = {}
    channels = {k: s.channels for k, s in read_manifest(take / "manifest.json").streams.items()}
    for sid, reference in sd.items():
        times = [t for t, _ in reference]
        live = live_files[sid][0]
        r = {"live": len(live), "sd": len(times), "unplaced": 0, "not_on_sd": 0, "different": 0}
        matched = set()
        for row in live:
            if row["segment"] not in shift:
                r["unplaced"] += 1  # a segment without a time event
                continue
            t = row["device_ts"] + shift[row["segment"]]
            i = bisect_left(times, t - MATCH_S)
            if i == len(times) or times[i] > t + MATCH_S:
                r["not_on_sd"] += 1
                continue
            matched.add(i)
            if not all(_same(row[c], v) for c, v in zip(channels[sid], reference[i][1])):
                r["different"] += 1
        r["matched"] = len(matched)
        if matched:
            first, last = min(matched), max(matched)
            r["before"], r["after"] = first, len(times) - 1 - last
            r["missing"] = last - first + 1 - len(matched)
        streams[sid] = r
    return {
        "shift": {
            seg: {"events": len(v), "shift_s": shift[seg], "spread_s": max(v) - min(v)}
            for seg, v in shifts.items()
        },
        "streams": streams,
        "cut_off": [sid for sid, (_, complete) in live_files.items() if not complete],
    }
