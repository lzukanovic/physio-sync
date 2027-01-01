"""Tobii adapter against fake glasses, through the real session manager. No hardware."""

import asyncio
import base64
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import websockets
from helpers import read_jsonl

from physiosync.adapters import tobii
from physiosync.adapters.tobii import CLOCK, GAZE, IMU, MAG, Segments, TobiiAdapter
from physiosync.adapters.tobii_files import _live_lines
from physiosync.capture.session import SessionError, SessionManager
from physiosync.capture.writer import raw_path
from physiosync.store.manifest import read_manifest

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
        self.live_events = self.stop_works = True
        self.stop_reply_lost = self.event_reply_lost = self.silent = False
        self.ntp = True
        self.keepalives = self.unanswered = self.most_unanswered = 0
        self.receiver = None
        self.transport = SimpleNamespace(abort=lambda: None)

    def rest(self, ip, method, path, body=None, timeout=5.0, timing=None):
        self.calls.append(path)
        if timing is not None:
            timing["before"] = time.time()
        try:
            if path == "recorder!start":
                self.recording = "rec-1"
                return True
            if path == "recorder!stop":
                if self.stop_works:
                    self.recording = None
                if self.stop_reply_lost:
                    raise OSError("timed out")
                return True
            if path == "recorder!send-event":
                if self.live_events and not self._receiver_task.done():
                    event = {"tag": body[0], "object": body[1]}
                    self.loop.call_soon_threadsafe(self.send, "event", event)
                if self.event_reply_lost:
                    raise OSError("timed out")
                return True
            return {
                "recorder.uuid": self.recording,
                "system/battery.level": 0.5,
                "system/storage.card-state": "available",
                "system!available-gaze-frequencies": [50, 100],
                "settings.gaze-frequency": 100,
                "system.ntp-is-synchronized": self.ntp,
            }.get(path, "x")
        finally:
            if timing is not None and not self.event_reply_lost:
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
            if self.silent:
                continue
            self.send("gaze", {"gaze2d": [0.5, 0.4], "eyeleft": {"pupildiameter": 3.5}})
            self.send("imu", {"accelerometer": [1, 2, 3], "gyroscope": [4, 5, 6]})
            self.send("imu", {"magnetometer": [7, 8, 9]})


def install(g, setattr=setattr):
    setattr(tobii, "connect_to_glasses", g)
    setattr(tobii, "rest", g.rest)
    setattr(tobii, "_resolve", lambda host: "10.0.0.1")
    setattr(tobii, "_system_time", lambda ip, timeout: {"glasses": "x"})
    setattr(tobii, "KEEPALIVE_S", 0.02)
    return g


@pytest.fixture
def glasses(monkeypatch):
    return install(Glasses(), monkeypatch.setattr)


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


@pytest.mark.parametrize("stops, expected", [(True, []), (False, ["recorder_still_running"])])
def test_lost_reply_to_recorder_stop_is_checked_before_it_is_reported(
    glasses, tmp_path, stops, expected
):
    glasses.stop_reply_lost, glasses.stop_works = True, stops
    _, m = capture(tmp_path)
    assert [a.kind for a in m.anomalies] == expected
    assert m.device_info["tobii"]["recording_uuid"] == "rec-1"


def test_closing_is_bounded_when_the_glasses_no_longer_answer(monkeypatch):
    """Real g3pylib against a server that goes silent: with the cable out, stop() took 20 s."""
    monkeypatch.setattr(tobii, "CLOSE_S", 0.3)

    async def silent_server(reader, writer):
        request = (await reader.readuntil(b"\r\n\r\n")).decode()
        key = next(
            x.split(": ")[1] for x in request.split("\r\n") if "sec-websocket-key" in x.lower()
        )
        digest = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        writer.write(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Protocol: g3api\r\nSec-WebSocket-Accept: "
            + base64.b64encode(digest)
            + b"\r\n\r\n"
        )
        await asyncio.sleep(60)  # answers nothing, not even the closing handshake

    async def go():
        server = await asyncio.start_server(silent_server, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        a = TobiiAdapter()
        a._g3 = await tobii.connect_to_glasses.with_url(f"ws://127.0.0.1:{port}/websocket")
        for _ in range(3):
            a._keepalives.add(asyncio.create_task(a._g3.rudimentary.keepalive()))
        await asyncio.sleep(0.05)
        a._stopping = True
        t = time.monotonic()
        await a._close_live()
        server.close()
        return time.monotonic() - t

    assert asyncio.run(go()) < 1.0


@pytest.mark.parametrize("returns", [True, False])
def test_stall_is_reported_once_per_stream(glasses, tmp_path, monkeypatch, returns):
    monkeypatch.setattr(tobii, "STALL_S", 0.1)

    async def stall(adapter):
        glasses.silent = True
        await asyncio.sleep(0.3)
        glasses.silent = not returns
        await asyncio.sleep(0.05)

    _, m = capture(tmp_path, stall)
    lost = [] if returns else [(GAZE, "connection_lost")]
    assert sorted(kinds(m)) == sorted([(GAZE, "no_data"), (IMU, "no_data"), *lost])


@pytest.mark.parametrize("fault, message", [("no gaze", "sent no gaze"), ("no live", "Ethernet")])
def test_failure_after_recorder_start_stops_that_recording(
    glasses, tmp_path, monkeypatch, fault, message
):
    monkeypatch.setattr(tobii, "FIRST_GAZE_S", 0.1)
    glasses.silent = fault == "no gaze"
    if fault == "no live":

        async def refuse():
            raise OSError("refused")

        glasses.with_hostname = lambda ip: refuse()
    with pytest.raises(SessionError, match=message):
        capture(tmp_path)
    assert "recorder!start" in glasses.calls and glasses.recording is None
    assert list((tmp_path / "takes").iterdir()) == []


def test_clock_not_synchronized_is_a_warning_not_a_refusal(glasses, tmp_path):
    glasses.ntp = False
    _, m = capture(tmp_path)
    assert m.warnings == ["tobii.ntp_not_synchronized"] and m.streams[GAZE].n_samples > 5


@pytest.mark.parametrize("since", ["before the probe", "after the probe"])
def test_someone_elses_recording_is_refused_and_left_running(glasses, tmp_path, since):
    async def go():
        a = TobiiAdapter()
        await a.configure({"host": "g"})
        if since == "after the probe":
            assert (await a.probe()).connected
        glasses.recording = "other"
        if since == "before the probe":
            status = await a.probe()
            assert not status.connected and "already recording (other)" in status.detail
        else:
            with pytest.raises(RuntimeError, match="already recording"):
                await a.start(lambda batch: None)
        await a.stop()

    asyncio.run(go())
    assert glasses.recording == "other" and "recorder!stop" not in glasses.calls


def test_time_event_whose_reply_is_lost_keeps_its_row_without_host_after(glasses, tmp_path):
    glasses.event_reply_lost = True
    take, m = capture(tmp_path)
    assert [r["host_after"] for r in read_jsonl(take, CLOCK)] == [None, None] and kinds(m) == []


def test_late_replies_to_the_keepalive_do_not_end_the_live_stream(glasses, tmp_path, monkeypatch):
    """Real g3pylib: after asyncio.wait_for gave up, a late reply would end its receiver."""
    glasses.live_events = False
    late = []

    async def serve(ws):
        async def answer(request):
            if request["path"].endswith("keepalive"):
                await asyncio.sleep(0.1)  # five times KEEPALIVE_S
                late.append(request["id"])
            await ws.send(json.dumps({"id": request["id"], "body": request["path"]}))

        async def gaze():
            for i in range(1000):
                await ws.send(json.dumps({"signal": "/rudimentary:gaze", "body": [i / 100, {}]}))
                await asyncio.sleep(0.01)

        tasks = [asyncio.create_task(gaze())]
        try:
            async for message in ws:
                tasks.append(asyncio.create_task(answer(json.loads(message))))
        finally:
            for task in tasks:
                task.cancel()

    async def connect():
        server = await websockets.serve(serve, "127.0.0.1", 0, subprotocols=["g3api"])
        port = server.sockets[0].getsockname()[1]
        return await real.with_url(f"ws://127.0.0.1:{port}/websocket")

    async def after_late_replies(adapter):
        await asyncio.sleep(0.2)
        before = adapter._n[GAZE]
        await asyncio.sleep(0.2)
        assert len(late) >= 2 and adapter._n[GAZE] > before

    from g3pylib import connect_to_glasses as real

    glasses._receiver_task = SimpleNamespace(done=lambda: True)
    monkeypatch.setattr(
        tobii, "connect_to_glasses", SimpleNamespace(with_hostname=lambda ip: connect())
    )
    _, m = capture(tmp_path, after_late_replies)
    assert kinds(m) == [(CLOCK, "clock_events_missing")]


def test_killed_app_leaves_the_recording_uuid_and_readable_files(tmp_path):
    code = (
        "import asyncio, sys; from pathlib import Path; import test_tobii as t\n"
        "t.install(t.Glasses())\n"
        "async def go():\n"
        "    m = t.SessionManager(Path(sys.argv[1]), t.GAZE, {'tobii': t.TobiiAdapter})\n"
        "    print(await m.start({'tobii': {'host': 'g'}}), flush=True)\n"
        "    await asyncio.sleep(60)\n"
        "asyncio.run(go())"
    )
    app = subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path)],
        cwd=Path(__file__).parent, stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        take = Path(app.stdout.readline().strip())
        uuid = read_manifest(take / "manifest.json").device_info["tobii"]["recording_uuid"]
        time.sleep(1.5)  # the writer flushes every second
    finally:
        app.kill()  # SIGKILL: no cleanup of any kind
        app.communicate()
    m = read_manifest(take / "manifest.json")
    assert uuid == "rec-1" and m.stopped_utc is None
    for sid in STREAMS:
        rows, complete = _live_lines(raw_path(take / "raw", sid))
        assert rows and not complete
