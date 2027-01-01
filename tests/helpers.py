"""Shared test helpers for fixtures/live-capture/. Imported by the test modules; no tests here."""

import csv
import gzip
import json
from itertools import pairwise
from pathlib import Path

from physiosync.adapters.replay import _column
from physiosync.capture.writer import raw_path

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "live-capture"
FILES = {
    "bitalino.main": "bitalino.csv",
    "tobii.gaze": "tobii_gaze.csv",
    "tobii.imu": "tobii_imu.csv",
    "tobii.mag": "tobii_imu.csv",
}
COUNTS = {"bitalino.main": 18000, "tobii.gaze": 17878, "tobii.imu": 21708, "tobii.mag": 1773}
BOTH = ("replay:bitalino", "replay:tobii")
ABSOLUTE = {"arrival_ts", "local_ts"}  # recorded value + one constant shift per device (ADR 0009)


def fixture_csv(name: str) -> tuple[list[str], list[list[str]]]:
    """Header (in emitted column names) and raw string rows of one fixture file."""
    with open(FIXTURE / name, newline="") as f:
        rows = list(csv.reader(line for line in f if line.strip() and not line.startswith("#")))
    return [_column(h) for h in rows[0]], rows[1:]


def fixture_stream(sid: str) -> tuple[list[str], list[list[str]]]:
    """``fixture_csv`` for one stream: the IMU file holds two, told apart by their empty cells."""
    names, rows = fixture_csv(FILES[sid])
    if sid in ("tobii.imu", "tobii.mag"):
        mag = sid == "tobii.mag"
        keep = [j for j, n in enumerate(names) if j < 2 or n.startswith("mag_") == mag]
        rows = [[r[j] for j in keep] for r in rows if bool(r[-1]) == mag]
        names = [names[j] for j in keep]
    return names, rows


def read_jsonl(take: Path, sid: str) -> list[dict]:
    with gzip.open(raw_path(take / "raw", sid), "rt") as f:  # raises if the gzip is incomplete
        return [json.loads(line) for line in f]


def strictly_increasing(xs) -> bool:
    return all(a < b for a, b in pairwise(xs))
