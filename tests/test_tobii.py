"""Tobii adapter against fake glasses, through the real session manager. No hardware."""

import asyncio
import time

import pytest
from helpers import read_jsonl

from physiosync.adapters import tobii
from physiosync.adapters.tobii import CLOCK, GAZE, IMU, MAG, Segments, TobiiAdapter
from physiosync.capture.session import SessionManager

STREAMS = (GAZE, IMU, MAG, CLOCK)


def _old_segment(s: Segments) -> None:
    for sid, t in ((GAZE, 20.0), (IMU, 20.0), (MAG, 18.5), (CLOCK, 19.0)):
        assert s.see(sid, t) is None


@pytest.mark.parametrize("first", STREAMS)
def test_any_stream_can_reveal_a_restart_and_it_counts_once(first):
    s = Segments()
    _old_segment(s)
    assert s.see(first, 1.0) is not None
    for sid in STREAMS:
        assert s.see(sid, 1.1) is None
    assert s.current == 1


@pytest.mark.parametrize("absent", STREAMS)
def test_stream_without_samples_in_a_short_segment_stays_in_step(absent):
    s = Segments()
    _old_segment(s)
    for t in (1.0, 7.0):  # segment 1, without the absent stream
        for sid in STREAMS:
            if sid != absent:
                s.see(sid, t)
    for sid in STREAMS:  # segment 2, everyone
        s.see(sid, 1.2)
    assert s.current == 2


def test_clock_event_later_than_the_only_one_before_it_still_reveals_the_restart():
    s = Segments()
    for sid, t in ((CLOCK, 0.5), (GAZE, 8.0), (IMU, 8.0)):
        s.see(sid, t)
    assert s.see(CLOCK, 1.1) == 8.0 and s.current == 1


def test_late_magnetometer_batch_is_not_a_restart():
    s = Segments()
    for sid, t in ((MAG, 10.0), (GAZE, 20.0), (IMU, 20.0), (MAG, 16.0), (GAZE, 20.1)):
        assert s.see(sid, t) is None
    assert s.current == 0


def test_gaze_backlog_behind_the_imu_is_not_a_restart():
    s = Segments()
    for sid, t in ((GAZE, 10.0), (IMU, 20.0), (GAZE, 10.01), (IMU, 20.01), (GAZE, 20.02)):
        assert s.see(sid, t) is None
    assert s.current == 0


class Glasses:
    """Fake g3pylib connection and REST API. Each test bends one attribute."""

    def __init__(self):
        self.calls, self.signals = [], {}
        self.zero = time.monotonic()
        self.recording = None
        self.keepalive_answers = True
        self.live_events = True
        self.keepalives = self.unanswered = self.most_unanswered = 0
        self.receiver = None
        self.transport = None

    def rest(self, ip, method, path, body=None, timeout=5.0, timing=None):
        self.calls.append(path)
        if timing is not None:
            timing["before"] = time.time()
        try:
            if path == "recorder!start":
                self.recording = "rec-1"
                return True
            if path == "recorder!stop":
                self.recording = None
                return True
            if path == "recorder!send-event":
                if self.live_events and not self._receiver_task.done():
                    event = {"tag": body[0], "object": body[1]}
                    self.loop.call_soon_threadsafe(self.send, "event", event)
                return True
            return {
                "recorder.uuid": self.recording,
                "system/battery.level": 0.5,
                "system/storage.card-state": "available",
                "system!available-gaze-frequencies": [50, 100],
                "settings.gaze-frequency": 100,
                "system.ntp-is-synchronized": True,
            }.get(path, "x")
        finally:
            if timing is not None:
                timing["after"] = time.time()

    # g3pylib
    def with_hostname(self, ip):
        async def connect():
            self.loop = asyncio.get_running_loop()
            self._receiver_task = asyncio.create_task(self._stream())
            return self

        return connect()

    @property
    def _connection(self):
        return self

    rudimentary = _connection

    async def require_post(self, uri, body):
        return uri

    async def keepalive(self):
        self.keepalives += 1
        self.unanswered += 1
        self.most_unanswered = max(self.most_unanswered, self.unanswered)
        try:
            if not self.keepalive_answers:
                await asyncio.get_running_loop().create_future()
            return True
        finally:
            self.unanswered -= 1

    async def close(self):
        self._receiver_task.cancel()

    def send(self, name, data):
        self._receive_signal(f"/rudimentary:{name}", [time.monotonic() - self.zero, data])

    async def _stream(self):
        while True:
            await asyncio.sleep(0.01)
            self.send("gaze", {"gaze2d": [0.5, 0.4], "eyeleft": {"pupildiameter": 3.5}})
            self.send("imu", {"accelerometer": [1, 2, 3], "gyroscope": [4, 5, 6]})
            self.send("imu", {"magnetometer": [7, 8, 9]})


@pytest.fixture
def glasses(monkeypatch):
    g = Glasses()
    monkeypatch.setattr(tobii, "connect_to_glasses", g)
    monkeypatch.setattr(tobii, "rest", g.rest)
    monkeypatch.setattr(tobii, "_resolve", lambda host: "10.0.0.1")
    monkeypatch.setattr(tobii, "_system_time", lambda ip, timeout: {"glasses": "x"})
    monkeypatch.setattr(tobii, "KEEPALIVE_S", 0.02)
    return g


def capture(tmp_path, during=None):
    async def go():
        mgr = SessionManager(tmp_path, GAZE, {"tobii": TobiiAdapter})
        take = await mgr.start({"tobii": {"host": "g"}})
        adapter = mgr._adapters[0]
        await asyncio.sleep(0.2)
        if during:
            await during(adapter)
        m = await mgr.stop()
        left = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        assert not [t for t in left if "keepalive" in repr(t.get_coro())]
        return take, m

    return asyncio.run(go())


def kinds(m):
    return [(a.stream_id, a.kind) for a in m.anomalies]


def test_normal_run(glasses, tmp_path):
    take, m = capture(tmp_path)
    gaze, imu, mag, clock = (read_jsonl(take, sid) for sid in STREAMS)
    assert gaze[0]["gaze2d_y"] == 0.4 and gaze[0]["eyeleft_pupildiameter"] == 3.5
    assert gaze[0]["eyeright_dirx"] is None  # not measured: null, and the row is kept
    assert [imu[0][c] for c in ("accel_x", "gyro_z")] == [1, 6] and mag[0]["mag_z"] == 9
    assert [r["n"] for r in clock] == [0, 1]  # one at the start, one from stop()
    assert all(r["host_before"] <= r["host_after"] and r["segment"] == 0 for r in clock)
    last_event = len(glasses.calls) - 1 - glasses.calls[::-1].index("recorder!send-event")
    assert last_event < glasses.calls.index("recorder!stop")
    assert m.device_info["tobii"]["recording_uuid"] == "rec-1" and glasses.recording is None
    assert kinds(m) == [] and m.warnings == []


def test_restart_opens_a_segment_and_sends_an_event_at_once(glasses, tmp_path):
    glasses.zero -= 100

    async def restart(adapter):
        glasses.zero = time.monotonic()
        await asyncio.sleep(0.2)

    take, m = capture(tmp_path, restart)
    assert [a.kind for a in m.anomalies] == ["stream_restarted"]
    assert [s.segment for s in m.streams[GAZE].segments] == [0, 1]
    assert m.streams[GAZE].coverage_local is None
    clock = read_jsonl(take, CLOCK)
    assert [(r["n"], r["segment"]) for r in clock] == [(0, 0), (1, 1), (2, 1)]


def test_events_that_never_arrive_live_write_no_row_and_are_counted(glasses, tmp_path):
    glasses.live_events = False
    take, m = capture(tmp_path)
    assert read_jsonl(take, CLOCK) == []
    assert [(a.kind, a.magnitude) for a in m.anomalies] == [("clock_events_missing", 2)]


def test_unanswered_keepalives_are_limited_and_cleaned_up(glasses, tmp_path):
    glasses.keepalive_answers = False
    _, m = capture(tmp_path)  # also asserts that none is left
    assert glasses.most_unanswered == tobii.MAX_UNANSWERED
    assert glasses.unanswered == 0 and kinds(m) == []


def test_receiver_ending_is_reported_at_once_and_the_take_survives(glasses, tmp_path):
    async def die(adapter):
        glasses._receiver_task.cancel()
        await asyncio.sleep(0.01)
        assert [a.kind for a in adapter._anomalies] == ["connection_lost"]

    take, m = capture(tmp_path, die)
    assert kinds(m) == [(GAZE, "connection_lost"), (CLOCK, "clock_events_missing")]
    assert len(read_jsonl(take, GAZE)) > 5 and glasses.recording is None
