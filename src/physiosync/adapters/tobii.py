"""Tobii Pro Glasses 3 adapter. Timing rules in docs/adapters.md → Tobii Pro Glasses 3.

g3pylib carries only what needs its WebSocket: the live signals and the keepalive. Everything else
is plain HTTP in a worker thread, where a socket timeout is a safe deadline. In g3pylib it is not:
a reply that arrives after ``asyncio.wait_for`` gave up raises in its receiver task and ends it, and
every later call then waits forever (checked 2027-01-01).
"""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import socket
import time
import uuid

from g3pylib import connect_to_glasses
from g3pylib._utils import _raise_error

from physiosync.adapters.base import (
    Anomaly,
    DeviceStatus,
    SampleBatch,
    SampleSink,
    StopInfo,
    StreamEpochs,
    StreamSpec,
)

log = logging.getLogger(__name__)

GAZE, IMU, MAG, CLOCK = "tobii.gaze", "tobii.imu", "tobii.mag", "tobii.clock"


def _xyz(*names: str) -> tuple[str, ...]:
    return tuple(f"{n}{a}" for n in names for a in "xyz")


GAZE_CHANNELS = (
    "gaze2d_x",
    "gaze2d_y",
    *_xyz("gaze3d_"),
    *_xyz("eyeleft_origin", "eyeleft_dir"),
    "eyeleft_pupildiameter",
    *_xyz("eyeright_origin", "eyeright_dir"),
    "eyeright_pupildiameter",
)
IMU_CHANNELS = _xyz("accel_", "gyro_")
MAG_CHANNELS = _xyz("mag_")
TIMING = ("device_ts", "local_ts", "segment")

CHECK = (
    "Check the Ethernet cable first, then that the glasses are switched on and on the same "
    "network as this computer."
)

# One keepalive lasts 6 s on the glasses; the stream then stops and later restarts from zero. g3pylib
# sends one every 5 s plus the reply time, which a short network stall is enough to miss.
KEEPALIVE_S = 2.0
MAX_UNANSWERED = 3
EVENT_S = 10.0
STALL_S = 1.0
CONNECT_S = 5.0
RECORDER_START_S = 10.0  # measured 2.3 s
FIRST_GAZE_S = 10.0  # measured 1.1 s after recorder!start returned
# stop() has 10 s in all. Worst case, cable unplugged: these add up to 9.
LAST_EVENT_S = 1.5
LAST_EVENT_LIVE_S = 0.5  # live events arrive about 20 ms after they are sent
RECORDER_STOP_S = 3.5
STATUS_S = 1.5  # one reading after recorder!stop: the clock, or whether it is still recording
CLOSE_S = 2.0
# A clock event this far behind the newest sample of any stream is on a new clock. Only for clock
# events, which arrive in about 0.02 s: samples can lag each other by nearly this much without a
# restart (magnetometer up to 2.83 s late on 2026-12-31), or by more in a backlog.
BEHIND_S = 3.0


def _vector(data: dict, key: str, n: int = 3) -> list:
    """The glasses leave out what they could not measure: nulls, never a dropped row."""
    return list(data.get(key) or [None] * n)


def gaze_values(data: dict) -> list:
    """Values in GAZE_CHANNELS order. The live signal and the SD file use the same shape."""
    row = [*_vector(data, "gaze2d", 2), *_vector(data, "gaze3d")]
    for eye in (data.get("eyeleft") or {}, data.get("eyeright") or {}):
        row += [*_vector(eye, "gazeorigin"), *_vector(eye, "gazedirection")]
        row.append(eye.get("pupildiameter"))
    return row


def imu_values(data: dict) -> list[tuple[str, list]]:
    """(stream, values) for each of the two sensor groups the sample carries."""
    out = []
    if data.get("accelerometer") or data.get("gyroscope"):
        out.append((IMU, [*_vector(data, "accelerometer"), *_vector(data, "gyroscope")]))
    if data.get("magnetometer"):
        out.append((MAG, _vector(data, "magnetometer")))
    return out


class Segments:
    """One counter for all streams of the device, so they can never disagree about a segment.

    A stream going backwards opens the next segment and clears what was last seen of every stream;
    the others then join it without counting again, and one that sends nothing cannot fall behind.
    Relies on arrival order: after a restart no stream delivers samples of the old segment.
    """

    def __init__(self) -> None:
        self.current = 0
        self._last: dict[str, float] = {}

    def see(self, stream_id: str, t: float) -> float | None:
        """Register one sample. Returns the last time before a restart if this sample reveals one."""
        before = self._last.get(stream_id)
        if before is not None and t >= before:
            before = None
        if before is None and stream_id == CLOCK:
            # The first clock event after a restart can be later in its segment than the only one
            # before it, so comparing it with itself is not enough.
            newest = max(self._last.values(), default=t)
            before = newest if t < newest - BEHIND_S else None
        if before is not None:
            self.current += 1
            self._last.clear()
        self._last[stream_id] = t
        return before


def _resolve(host: str) -> str:
    """Once, before the take: a slow .local lookup must not land in a measurement. IPv4 if any."""
    try:
        found = socket.getaddrinfo(host, 80, type=socket.SOCK_STREAM)
    except OSError as e:
        raise OSError(f"cannot find {host} ({e}). {CHECK}") from e
    found.sort(key=lambda a: a[0] != socket.AF_INET)
    return found[0][4][0]


def http_request(
    ip: str, method: str, path: str, body=None, timeout: float = 5.0, timing: dict | None = None
) -> bytes:
    """One request on its own connection: the glasses close it after serving a file.

    ``timing`` receives ``before`` and ``after``, host time around the request, connecting excluded.
    """
    conn = http.client.HTTPConnection(ip, timeout=timeout)
    timing = {} if timing is None else timing
    try:
        conn.connect()
        data = None if body is None else json.dumps(body)
        timing["before"] = time.time()
        conn.request(method, path, data, {"Content-Type": "application/json"})
        r = conn.getresponse()
        content = r.read()
        timing["after"] = time.time()
        log.debug(
            "%s %s %s -> %d, %d bytes: %r",
            method,
            path,
            data,
            r.status,
            len(content),
            content[:500],
        )
    except (OSError, http.client.HTTPException) as e:
        raise OSError(f"cannot reach the glasses at {ip} ({e!r}). {CHECK}") from e
    finally:
        conn.close()
    if r.status != 200:
        raise OSError(f"{path}: HTTP {r.status} {content[:200]!r}")
    if error := r.getheader("X-g3-action-error"):
        raise OSError(f"{path}: refused by the glasses ({error})")
    return content


def rest(ip: str, method: str, path: str, body=None, timeout: float = 5.0, timing=None):
    return json.loads(http_request(ip, method, f"/rest/{path}", body, timeout, timing))


def _system_time(ip: str, timeout: float) -> dict:
    """The glasses' own clock, with the host time around the reading."""
    timing: dict = {}
    glasses = rest(ip, "GET", "system.time", timeout=timeout, timing=timing)
    return {"glasses": glasses, "host_before": timing["before"], "host_after": timing["after"]}


def calibrate(host: str) -> bool:
    """One calibration on the marker card. Blocking, outside a take. Holds until the next one."""
    return rest(_resolve(host), "POST", "calibrate!run", [], timeout=30)


class TobiiAdapter:
    id = "tobii"

    def __init__(self) -> None:
        self.streams: list[StreamSpec] = []
        self._host: str | None = None
        self._ip: str | None = None
        self._hz = 100
        self._sink: SampleSink | None = None
        self._n: dict[str, int] = {}
        self._anomalies: list[Anomaly] = []
        self._info: dict = {}
        self._segments = Segments()
        self._g3 = None
        self._signals: dict = {}  # signal id -> handler
        self._tasks: list[asyncio.Task] = []
        self._keepalives: set[asyncio.Task] = set()
        self._arrival: dict[str, float] = {}  # gaze and IMU: monotonic time of the last sample
        self._silent: set[str] = set()
        self._run = uuid.uuid4().hex  # tells our time events from those of another program
        self._events: dict[int, dict] = {}
        self._event_now: asyncio.Event | None = None
        self._first_gaze: asyncio.Event | None = None
        self._lost = False
        self._started = False
        self._may_record = False  # a recorder!start was sent: stop() must end that recording
        self._recording: str | None = None
        self._stopping = False

    async def configure(self, cfg: dict) -> None:
        """Keys: ``host`` (name or IP address), ``gaze_hz`` (50 or 100, default 100)."""
        unknown = set(cfg) - {"host", "gaze_hz"}
        if unknown:
            raise ValueError(f"unknown Tobii settings: {sorted(unknown)}")
        host, hz = cfg.get("host"), cfg.get("gaze_hz", 100)
        if not isinstance(host, str) or not host.strip():
            raise ValueError(f"host must be a name or an IP address, got {host!r}")
        if type(hz) is not int or hz not in (50, 100):
            raise ValueError(f"gaze_hz must be 50 or 100, got {hz!r}")
        self._host, self._hz = host.strip(), hz
        self.streams = [
            StreamSpec(
                id=sid,
                columns=(*TIMING, *channels),
                channels=channels,
                nominal_hz=nominal,
                time_column="device_ts",
            )
            for sid, channels, nominal in (
                (GAZE, GAZE_CHANNELS, float(hz)),
                (IMU, IMU_CHANNELS, 100.0),
                (MAG, MAG_CHANNELS, 10.0),
            )
        ]
        self.streams.append(
            StreamSpec(
                id=CLOCK,
                columns=(*TIMING, "n", "host_before", "host_after"),
                time_column="device_ts",
            )
        )
        self._n = {s.id: 0 for s in self.streams}

    async def probe(self) -> DeviceStatus:
        """Read the state of the glasses over HTTP. Refuses if they could not record."""
        if self._host is None:
            return DeviceStatus(connected=False, detail="not configured")
        try:
            self._ip = await asyncio.to_thread(_resolve, self._host)
            info = await asyncio.to_thread(self._read_status)
        except OSError as e:
            return DeviceStatus(False, str(e))
        problem = None
        if info["recording"] is not None:
            problem = (
                f"already recording ({info['recording']}), not started by this take. Stop it at "
                f"http://{self._ip} first."
            )
        elif info["card_state"] != "available":
            problem = f"the SD card is {info['card_state']}"
        elif self._hz not in info["gaze_frequencies"]:
            problem = f"no {self._hz} Hz gaze on these glasses, only {info['gaze_frequencies']}"
        if problem:
            return DeviceStatus(False, f"{self._host}: {problem}")
        del info["recording"]
        warnings = () if info["ntp_synchronized"] else ("tobii.ntp_not_synchronized",)
        return DeviceStatus(True, self._host, warnings, info)

    def _read_status(self) -> dict:
        ip = self._ip

        def get(path):
            return rest(ip, "GET", path, timeout=CONNECT_S)

        return {
            "host": self._host,
            "ip": ip,
            "serial": get("system.recording-unit-serial"),
            "head_unit_serial": get("system.head-unit-serial"),
            "firmware": get("system.version"),
            "battery_percent": round(get("system/battery.level") * 100, 1),
            "charging": get("system/battery.charging"),
            "card_state": get("system/storage.card-state"),
            "card_remaining_s": get("system/storage.remaining-time"),
            "gaze_frequencies": rest(
                ip, "POST", "system!available-gaze-frequencies", [], timeout=CONNECT_S
            ),
            "ntp_synchronized": get("system.ntp-is-synchronized"),
            "system_time": _system_time(ip, CONNECT_S),
            "recording": get("recorder.uuid"),
        }

    async def start(self, sink: SampleSink) -> StreamEpochs:
        """SD recording first, then the live signals. Returns on the first gaze sample.

        On failure the session calls ``stop()``, which ends the SD recording started here.
        """
        self._sink = sink
        self._first_gaze, self._event_now = asyncio.Event(), asyncio.Event()
        await asyncio.to_thread(self._start_recorder)
        await self._open_live()
        self._spawn(self._keep_alive())
        try:
            await asyncio.wait_for(self._first_gaze.wait(), FIRST_GAZE_S)
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"{self._host} is connected but sent no gaze data within {FIRST_GAZE_S:.0f} s. "
                "Check the cable between the glasses and the recording unit, then start again."
            ) from None
        if self._lost:
            raise RuntimeError(f"{self._host}: the connection closed before any gaze data arrived")
        self._started = True
        self._arrival.setdefault(IMU, time.monotonic())
        self._spawn(self._watch())
        self._spawn(self._send_events())
        # In the manifest from now on: after a crash it is the only link to the SD recording.
        info = {"recording_uuid": self._recording}
        return StreamEpochs({s.id: None for s in self.streams}, info=info)

    def _start_recorder(self) -> None:
        ip = self._ip
        # Again, as in probe(): another adapter may have taken a minute to connect since.
        if (other := rest(ip, "GET", "recorder.uuid")) is not None:
            raise RuntimeError(f"the glasses are already recording ({other})")
        if rest(ip, "GET", "settings.gaze-frequency") != self._hz:
            rest(ip, "POST", "settings.gaze-frequency", self._hz)
        self._may_record = True  # before the request: its reply may be what gets lost
        if not rest(ip, "POST", "recorder!start", [], timeout=RECORDER_START_S):
            self._may_record = False
            raise RuntimeError("the glasses refused to start recording. Check card and battery.")
        self._recording = rest(ip, "GET", "recorder.uuid")
        log.info("tobii: recording %s on the glasses", self._recording)

    async def _open_live(self) -> None:
        try:
            self._g3 = await asyncio.wait_for(connect_to_glasses.with_hostname(self._ip), CONNECT_S)
        except (OSError, asyncio.TimeoutError) as e:
            raise RuntimeError(f"no live connection to {self._host} ({e!r}). {CHECK}") from e
        conn = self._g3._connection
        # g3pylib would put each signal in its own queue, which loses the order between signals
        # when a burst arrives, and segments depend on it. This also stamps local_ts on receipt.
        conn._receive_signal = self._on_signal
        # Reported as connection_lost instead of a traceback in the terminal.
        conn._receiver_task.remove_done_callback(_raise_error)
        conn._receiver_task.add_done_callback(self._on_receiver_done)
        for name, handler in (("gaze", self._gaze), ("imu", self._imu), ("event", self._event)):
            # asyncio.wait leaves the request alone when time runs out; wait_for would cancel it.
            request = asyncio.create_task(conn.require_post(f"/rudimentary:{name}", None))
            self._keepalives.add(request)  # so that stop() cleans it up
            done, _ = await asyncio.wait({request}, timeout=CONNECT_S)
            if not done:
                raise RuntimeError(f"{self._host} did not answer the {name} subscription")
            self._keepalives.discard(request)
            self._signals[request.result()] = handler

    def _spawn(self, coro) -> None:
        self._tasks.append(asyncio.create_task(coro))

    async def _keep_alive(self) -> None:
        """Every KEEPALIVE_S, without waiting for the reply to the previous one."""
        while not self._lost:
            if len(self._keepalives) < MAX_UNANSWERED:
                task = asyncio.create_task(self._g3.rudimentary.keepalive())
                self._keepalives.add(task)
                task.add_done_callback(self._keepalive_done)
            await asyncio.sleep(KEEPALIVE_S)

    def _keepalive_done(self, task: asyncio.Task) -> None:
        self._keepalives.discard(task)
        if not task.cancelled() and (task.exception() or not task.result()):
            log.warning("tobii: keepalive failed: %r", task.exception() or "refused")

    async def _watch(self) -> None:
        """Report a stall once. Not the magnetometer: it comes in the IMU signal, in 1 s batches."""
        while not self._lost:
            await asyncio.sleep(STALL_S / 4)
            for sid, seen in self._arrival.items():
                if sid not in self._silent and time.monotonic() - seen > STALL_S:
                    self._silent.add(sid)
                    self._anomaly(sid, "no_data", f"no samples for more than {STALL_S:g} s")

    async def _send_events(self) -> None:
        """A time event now, every EVENT_S, and at once after a restart."""
        while True:
            self._event_now.clear()
            await self._send_event(5.0)
            try:
                await asyncio.wait_for(self._event_now.wait(), EVENT_S)
            except asyncio.TimeoutError:
                pass

    async def _send_event(self, timeout: float) -> dict:
        """Stored in the SD recording too, so it goes on when the live connection is lost."""
        n = len(self._events)
        rec = self._events[n] = {"timing": {}, "replied": False, "live": None, "written": False}
        body = ["host-clock", {"run": self._run, "n": n, "host": time.time()}]
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    rest, self._ip, "POST", "recorder!send-event", body, timeout, rec["timing"]
                ),
                timeout,
            )
        except (OSError, ValueError, asyncio.TimeoutError) as e:
            log.warning("tobii: time event %d failed: %r", n, e)
        rec["replied"] = True
        self._write_clock(n)
        return rec

    def _write_clock(self, n: int) -> None:
        """One row once both the reply and the live event are in. No live event, no row."""
        rec = self._events[n]
        if rec["written"] or not rec["replied"] or rec["live"] is None:
            return
        rec["written"] = True
        timing = rec["timing"]
        self._emit(CLOCK, *rec["live"], (n, timing.get("before"), timing.get("after")))

    def _on_signal(self, signal_id, body) -> None:
        """In g3pylib's receiver task, in arrival order. An exception here would end that task."""
        local = time.time()
        try:
            handler = self._signals.get(signal_id)
            if handler is not None and not self._stopping:
                handler(body[0], local, body[1] or {})
        except Exception as e:
            log.exception("tobii: bad signal")
            if not any(a.kind == "callback_error" for a in self._anomalies):
                self._anomaly(GAZE, "callback_error", repr(e))

    def _gaze(self, t: float, local: float, data: dict) -> None:
        self._sample(GAZE, t, local, gaze_values(data))
        self._first_gaze.set()

    def _imu(self, t: float, local: float, data: dict) -> None:
        for sid, values in imu_values(data):
            self._sample(sid, t, local, values)

    def _event(self, t: float, local: float, data: dict) -> None:
        sent = data.get("object")
        if data.get("tag") != "host-clock" or not isinstance(sent, dict):
            return
        if sent.get("run") != self._run or sent.get("n") not in self._events:
            return
        self._see(CLOCK, t, local)
        self._events[sent["n"]]["live"] = (t, local, self._segments.current)
        self._write_clock(sent["n"])

    def _sample(self, sid: str, t: float, local: float, values) -> None:
        self._see(sid, t, local)
        if sid != MAG:
            self._arrival[sid] = time.monotonic()
            self._silent.discard(sid)
        self._emit(sid, t, local, self._segments.current, values)

    def _see(self, sid: str, t: float, local: float) -> None:
        before = self._segments.see(sid, t)
        if before is not None:
            detail = f"segment {self._segments.current}: device_ts {before:.3f} -> {t:.3f}"
            self._anomaly(sid, "stream_restarted", detail, before - t, local)
            self._event_now.set()

    def _emit(self, sid: str, t: float, local: float, segment: int, values) -> None:
        columns = next(s.columns for s in self.streams if s.id == sid)
        row = (t, local, segment, *values)
        self._sink(SampleBatch(sid, {c: [v] for c, v in zip(columns, row)}))
        self._n[sid] += 1

    def _on_receiver_done(self, task: asyncio.Task) -> None:
        """The live connection is gone for this take; the glasses keep recording."""
        if self._stopping:
            return
        self._lost = True
        error = None if task.cancelled() else task.exception()
        self._anomaly(GAZE, "connection_lost", f"live connection closed: {error!r}")
        self._first_gaze.set()  # so that start() fails now, not at its deadline

    def _anomaly(
        self, sid: str, kind: str, detail: str, magnitude: float | None = None, t=None
    ) -> None:
        self._anomalies.append(Anomaly(sid, kind, detail, magnitude, t or time.time()))

    async def stop(self) -> StopInfo:
        stopped = time.time()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self._started and not self._stopping:
            await self._finish_events()
            if not self._lost and GAZE in self._silent:
                silence = time.monotonic() - self._arrival[GAZE]
                detail = f"no data for the last {silence:.1f} s"
                self._anomaly(GAZE, "connection_lost", detail, silence, stopped - silence)
        self._stopping = True  # nothing is emitted from here on
        if self._may_record:
            self._may_record = False
            await self._stop_recorder()
        await self._close_live()
        return StopInfo(stopped, dict(self._n), tuple(self._anomalies), dict(self._info))

    async def _finish_events(self) -> None:
        for n, rec in self._events.items():  # a request cut short by the cancel above
            rec["replied"] = True
            self._write_clock(n)
        last = await self._send_event(LAST_EVENT_S)
        deadline = time.monotonic() + LAST_EVENT_LIVE_S
        reached = "after" in last["timing"] and not self._lost
        while reached and not last["written"] and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        missing = sum(not rec["written"] for rec in self._events.values())
        if missing:
            detail = f"{missing} of {len(self._events)} time events never arrived live"
            self._anomaly(CLOCK, "clock_events_missing", detail, missing)

    async def _stop_recorder(self) -> None:
        async def call(timeout, f, *args):
            # Safe here, unlike in g3pylib: giving up leaves a thread to its own socket timeout.
            return await asyncio.wait_for(asyncio.to_thread(f, *args), timeout)

        try:
            ok = await call(
                RECORDER_STOP_S, rest, self._ip, "POST", "recorder!stop", [], RECORDER_STOP_S
            )
            error = "the glasses answered false"
        except (OSError, ValueError, asyncio.TimeoutError) as e:
            ok, error = False, repr(e)
        if not ok:
            # Ask before reporting: after a network fault the reply can be late although the
            # recording ended (take 31470160).
            try:
                running = await call(
                    STATUS_S, lambda: rest(self._ip, "GET", "recorder.uuid", timeout=STATUS_S)
                )
            except (OSError, ValueError, asyncio.TimeoutError):
                running = self._recording  # unreachable: assume the worst
            if running is None or running != self._recording:
                log.warning("tobii: recording stopped, but without a clear reply: %s", error)
                return
            detail = f"could not confirm that recording {self._recording} stopped: {error}"
            self._anomaly(GAZE, "recorder_still_running", detail)
            return
        try:
            self._info["system_time_at_stop"] = await call(
                STATUS_S, _system_time, self._ip, STATUS_S
            )
        except (OSError, ValueError, asyncio.TimeoutError) as e:
            log.warning("tobii: no clock reading at stop: %r", e)

    async def _close_live(self) -> None:
        if self._g3 is None:
            return
        conn, self._g3 = self._g3._connection, None
        if self._lost:  # close() would only raise the error already reported
            conn.transport.abort()
        else:
            # Not wait_for: it waits for the cancelled close() to end, which takes websockets
            # 20 s when the glasses do not answer (take bcc13cdc). Cutting the socket ends it.
            closing = asyncio.create_task(conn.close())
            done, _ = await asyncio.wait({closing}, timeout=CLOSE_S)
            if not done:
                conn.transport.abort()
                await asyncio.wait({closing}, timeout=CLOSE_S)
            if not closing.done():
                closing.cancel()
            elif not closing.cancelled() and closing.exception() is not None:
                log.warning("tobii: closing the live connection: %r", closing.exception())
        # Requests without an answer never end by themselves once the socket is closed.
        pending = list(self._keepalives)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
