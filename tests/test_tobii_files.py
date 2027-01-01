"""Downloading the SD recording and comparing the live capture with it. Fake glasses."""

import gzip
import json
import os
import time

import pytest

from physiosync.adapters import tobii_files
from physiosync.adapters.tobii import CLOCK, GAZE, IMU, MAG
from physiosync.adapters.tobii_files import compare, fetch_recording
from physiosync.capture.writer import raw_path
from physiosync.store.manifest import Manifest, StreamInfo, read_manifest, write_manifest

CHANNELS = {GAZE: ["gaze2d_x", "gaze2d_y"], IMU: ["accel_x"], MAG: ["mag_x"], CLOCK: []}


def _gz(rows):
    return gzip.compress("".join(json.dumps(r) + "\n" for r in rows).encode())


def _sample(kind, t, data):
    return {"type": kind, "timestamp": t, "data": data}


def _event(t, n, host):
    obj = {"run": "r", "n": n, "host": host}
    return _sample("event", t, {"tag": "host-clock", "object": obj})


@pytest.fixture
def take(tmp_path, monkeypatch):
    """SD: gaze at 0.00..0.99. Live: 0.10..0.39, then restarted at SD time 0.50, up to 0.89."""
    sd_gaze = [_sample("gaze", i / 100, {"gaze2d": [i, 0.5]}) for i in range(100)]
    events = [_event(0.2, 0, 1000.0), _event(0.6, 1, 1010.0), _event(0.7, 1, 5000.0)]
    served = {
        "/rec": json.dumps({k: {"file": f"{k}.gz"} for k in ("gaze", "imu", "events")}).encode(),
        "/rec/gaze.gz": _gz(sd_gaze),
        "/rec/imu.gz": _gz([_sample("imu", 0.3, {"accelerometer": [1, 2, 3]})]),
        "/rec/events.gz": _gz(events),
    }
    state = {"uuid": None, "stopped": 0, "served": served}

    def rest(ip, method, path, body=None):
        if path == "recorder!stop":
            state["stopped"] += 1
            return True
        return state["uuid"] if path == "recorder.uuid" else "/rec"

    monkeypatch.setattr(tobii_files, "_resolve", lambda host: "10.0.0.1")
    monkeypatch.setattr(tobii_files, "rest", rest)
    monkeypatch.setattr(
        tobii_files, "http_request", lambda ip, method, path, timeout: state["served"][path]
    )
    (tmp_path / "raw").mkdir()
    gaze = [(i / 100, 0, i) for i in range(10, 40)] + [
        ((i - 45) / 100, 1, i) for i in range(50, 90)
    ]
    rows = {
        GAZE: [{"device_ts": t, "segment": s, "gaze2d_x": x, "gaze2d_y": 0.5} for t, s, x in gaze],
        IMU: [{"device_ts": 0.3, "segment": 0, "accel_x": 1}],
        MAG: [],
        CLOCK: [
            {"device_ts": 0.2, "segment": 0, "n": 0, "host_before": 1000.1},
            {"device_ts": 0.15, "segment": 1, "n": 1, "host_before": 1010.1},
        ],
    }
    for sid, r in rows.items():
        raw_path(tmp_path / "raw", sid).write_bytes(_gz(r))
    manifest = Manifest(
        uuid="t",
        app_version="0",
        created_utc=0.0,
        stopped_utc=1.0,
        reference_stream=GAZE,
        streams={sid: StreamInfo(channels=c) for sid, c in CHANNELS.items()},
        device_info={"tobii": {"host": "g", "recording_uuid": "rec-1"}},
    )
    write_manifest(tmp_path / "manifest.json", manifest)
    return tmp_path, state


def test_compare_across_a_restart(take):
    path, _ = take
    fetch_recording(path)
    r = compare(path)
    assert r["shift"][0]["shift_s"] == pytest.approx(0) and r["shift"][1][
        "shift_s"
    ] == pytest.approx(0.45)
    assert r["streams"][GAZE] == {
        "live": 70, "sd": 100, "unplaced": 0, "not_on_sd": 0, "different": 0,
        "matched": 70, "before": 10, "after": 10, "missing": 10,
    }  # fmt: skip
    assert r["streams"][IMU]["matched"] == 1 and r["streams"][MAG]["live"] == 0


def test_damaged_download_leaves_no_file_and_can_be_repeated(take):
    path, state = take
    good = dict(state["served"])
    state["served"]["/rec/imu.gz"] = good["/rec/imu.gz"][:-9]
    with pytest.raises(OSError, match="damaged"):
        fetch_recording(path)
    assert [p.name for p in (path / "tobii_device").iterdir()] == ["gaze.gz"]
    state["served"] = good
    names = sorted(p.name for p in fetch_recording(path).iterdir())
    assert names == ["events.gz", "gaze.gz", "imu.gz", "recording.g3"]


@pytest.mark.parametrize("running, stops", [("rec-1", 1), ("someone-else", 0), (None, 0)])
def test_only_this_takes_own_recording_is_stopped(take, running, stops):
    path, state = take
    state["uuid"] = running
    fetch_recording(path)
    assert state["stopped"] == stops


def _crash(path, age):
    """As after kill -9: no end in the manifest, and a live file cut off inside its last line."""
    m = read_manifest(path / "manifest.json")
    m.stopped_utc = None
    write_manifest(path / "manifest.json", m)
    gaze = raw_path(path / "raw", GAZE)
    text = gzip.decompress(gaze.read_bytes())
    with gzip.open(gaze, "wb") as f:
        f.write(text[:-10])
        f.flush()
        readable = gaze.stat().st_size
    os.truncate(gaze, readable)
    for f in (path / "raw").iterdir():
        os.utime(f, (time.time() - age,) * 2)


def test_crashed_take_is_stopped_downloaded_and_compared(take):
    path, state = take
    _crash(path, age=60)
    state["uuid"] = "rec-1"
    fetch_recording(path)
    assert state["stopped"] == 1
    r = compare(path)
    assert r["cut_off"] == [GAZE]
    assert {k: r["streams"][GAZE][k] for k in ("live", "matched", "after", "missing")} == {
        "live": 69, "matched": 69, "after": 11, "missing": 10,
    }  # fmt: skip


def test_take_that_may_still_be_running_is_left_alone(take):
    path, state = take
    _crash(path, age=0)
    state["uuid"] = "rec-1"
    with pytest.raises(OSError, match="may still be recording"):
        fetch_recording(path)
    assert state["stopped"] == 0


@pytest.mark.parametrize("damage", [b"", b"\x00" * 5000, b"\xff" * 5000])
def test_unreadable_end_of_a_live_file_keeps_what_comes_before(tmp_path, damage):
    rows = [{"i": i, "x": i * 0.123} for i in range(5000)]
    path = tmp_path / "x.gz"
    with gzip.open(path, "wb") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows).encode())
        f.flush()
        size = path.stat().st_size
    path.write_bytes(path.read_bytes()[:size] + damage)
    read, complete = tobii_files._live_lines(path)
    assert not complete and read == rows[: len(read)] and len(read) > 4500
