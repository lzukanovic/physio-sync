"""BITalino adapter: PLUX SDK over Bluetooth. Timing rules in docs/adapters.md → BITalino.

One daemon thread per take owns every SDK call, from connect to close, because ``loop()`` blocks.
The async methods only wait on that thread, each with a deadline, so a device that stops answering
costs a timeout and never the take (docs/decisions/0016-adapter-lifecycle-and-anomalies.md).
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import platform
import re
import sys
import threading
import time
from importlib.resources import files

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

STREAM = "bitalino.main"
RATES = (1, 10, 100, 1000)
# Measured 2027-01-01: connecting takes 6-16 s, first frame 30-160 ms after start.
# After a close the device can refuse connections ("could not be found", 3.4 s per attempt) for 13 s or
# more; one measured reconnect was up 33 s after the close. So new attempts start for RETRY_S, and
# CONNECT_S leaves room for the last one to finish.
RETRY_S = 32.0
CONNECT_S = 50.0
FIRST_FRAME_S = 5.0
# Some streams open with a stray frame (nSeq 12, then 17), which puts t about 170 ms late.
MAX_RESTARTS = 3
# close() takes 2 s, but 7 s once the device is gone, plus up to 1 s for the loop to end.
STOP_S = 10.0


def load_plux():
    """Import the vendored PLUX module for this platform. Raises ImportError saying what is missing."""
    v = f"{sys.version_info.major}{sys.version_info.minor}"
    system, machine = platform.system(), platform.machine().lower()
    name = {
        ("Darwin", "arm64"): f"M1_{v}",
        ("Darwin", "x86_64"): f"MacOS/Intel{v}",
        ("Windows", "amd64"): f"Win64_{v}",
    }.get((system, machine), f"<none for {system} {machine}>")
    folder = files("physiosync") / "vendor" / "PLUX-API-Python3" / name
    if not folder.is_dir():
        raise ImportError(
            f"no PLUX binary for {system} {machine}, Python {platform.python_version()}: "
            f"expected {folder}"
        )
    # The SDK spawns this helper; without the mode bit it only says "communication port could not
    # be initialized".
    helper = folder / "bth_macprocess"
    if system == "Darwin" and not os.access(helper, os.X_OK):
        raise ImportError(f"PLUX Bluetooth helper is not executable, run: chmod +x '{helper}'")
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))
    return importlib.import_module("plux")


class BitalinoAdapter:
    id = "bitalino"

    def __init__(self) -> None:
        self.streams: list[StreamSpec] = []  # the channels define the columns: see configure()
        self._address: str | None = None
        self._channels: tuple[int, ...] = ()
        self._hz = 100
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()  # connected, or failed
        self._go = threading.Event()  # start, or stop
        self._first = threading.Event()  # first frame, or the thread ended
        self._done = threading.Event()  # thread ended, connection closed
        self._lock = threading.Lock()  # a frame and stop() never interleave
        self._stopping = False
        self._error: BaseException | None = None
        self._info: dict = {}
        self._sink: SampleSink | None = None
        self._t_start = 0.0
        self._n = 0
        self._last: int | None = None
        self._last_arrival = 0.0
        self._silent = False
        self._restarts = 0
        self._restart = False  # the running loop ended only to start the stream again
        self._anomalies: list[Anomaly] = []

    async def configure(self, cfg: dict) -> None:
        """Keys: ``address`` (MAC), ``channels`` (subset of 1-6), ``hz`` (1, 10, 100, 1000)."""
        unknown = set(cfg) - {"address", "channels", "hz"}
        if unknown:
            raise ValueError(f"unknown BITalino settings: {sorted(unknown)}")
        address, channels, hz = cfg.get("address"), cfg.get("channels"), cfg.get("hz", 100)
        if not isinstance(address, str) or not re.fullmatch(
            r"([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", address
        ):
            raise ValueError(f"address must look like 98:D3:C1:FD:ED:B7, got {address!r}")
        # type() not isinstance(): True is an int and would pass as channel 1.
        if (
            not isinstance(channels, (list, tuple))
            or not channels
            or any(type(c) is not int or not 1 <= c <= 6 for c in channels)
            or len(set(channels)) != len(channels)
        ):
            raise ValueError(f"channels must be distinct numbers from 1 to 6, got {channels!r}")
        if type(hz) is not int or hz not in RATES:
            raise ValueError(f"hz must be one of {RATES}, got {hz!r}")
        self._address, self._channels, self._hz = address.upper(), tuple(sorted(channels)), hz
        names = tuple(f"A{c}" for c in self._channels)
        self.streams = [
            StreamSpec(
                id=STREAM,
                columns=("t", "arrival_ts", "nseq", *names),
                channels=names,
                nominal_hz=float(hz),
                time_column="t",
                time_is_utc=True,
            )
        ]

    async def probe(self) -> DeviceStatus:
        """Connect and read the battery. The connection stays open for ``start``."""
        if self._address is None:
            return DeviceStatus(connected=False, detail="not configured")
        self._thread = threading.Thread(target=self._run, name="bitalino", daemon=True)
        self._thread.start()
        if not await asyncio.to_thread(self._ready.wait, CONNECT_S):
            return DeviceStatus(False, f"{self._address} did not answer within {CONNECT_S:.0f} s")
        if self._error is not None:
            return DeviceStatus(
                False,
                f"{self._address}: {self._error} Check that the device is switched on and paired, "
                "and that no other program is using it.",
            )
        return DeviceStatus(connected=True, detail=self._address, info=dict(self._info))

    async def start(self, sink: SampleSink) -> StreamEpochs:
        """The SDK's start() confirms nothing (returns in 0.1 ms), so wait for the first frame."""
        self._sink = sink
        self._go.set()
        await asyncio.to_thread(self._first.wait, FIRST_FRAME_S)
        if self._n == 0:
            raise RuntimeError(
                f"connected to {self._address} but no data arrived ({self._error or 'no error given'}). "
                "Switch the device off and on, then start again."
            )
        return StreamEpochs({STREAM: self._t_start}, {STREAM: "host:t_start"})

    async def stop(self) -> StopInfo:
        stopped = time.time()
        with self._lock:  # nothing is emitted once this is set
            self._stopping = True
        if self._silent:  # still no data when the take ended
            silence = stopped - self._last_arrival
            self._anomaly(
                "connection_lost",
                f"no data for the last {silence:.1f} s, after nSeq {self._last}",
                silence,
                self._last_arrival,
            )
        self._go.set()
        # The loop ends at the next frame, or at the receive timeout if none comes. interrupt() is
        # not used: on a silent device it took 3.3 s to act, longer than that timeout.
        if self._thread is not None and not await asyncio.to_thread(self._done.wait, STOP_S):
            log.error("bitalino: SDK still busy %.0f s after stop; thread abandoned", STOP_S)
            self._anomaly("stop_timeout", f"SDK did not return within {STOP_S:.0f} s", STOP_S)
        return StopInfo(
            stopped_utc=stopped,
            n_samples={s.id: self._n for s in self.streams},
            anomalies=tuple(self._anomalies),
        )

    def _anomaly(
        self, kind: str, detail: str, magnitude: float | None = None, t: float | None = None
    ) -> None:
        self._anomalies.append(
            Anomaly(STREAM, kind, detail, magnitude, time.time() if t is None else t)
        )

    def _run(self) -> None:
        dev = None
        try:
            dev = self._connect()
            if dev is None:
                return
            dev.setTimeout(2000 if self._hz == 1 else 1000)  # bounds stop() on a silent device
            self._info = {"address": self._address, "battery_percent": round(dev.getBattery(), 1)}
            self._ready.set()
            self._go.wait()
            if self._stopping:
                return
            while True:
                self._restart = False
                self._t_start = time.time()
                dev.start(self._hz, list(self._channels), 16)  # 16 bits: ignored for BITalino
                dev.loop()
                if not self._restart or self._stopping:
                    break
                dev.stop()
            if not self._stopping:
                self._anomaly("connection_lost", "the SDK loop ended by itself")
        except Exception as e:
            log.exception("bitalino: %s", self._address)
            self._error = e
            if self._n and not self._stopping:
                self._anomaly("connection_lost", str(e))
        finally:
            if dev is not None:
                # No stop command to a device that went silent: it could not arrive, and close()
                # alone already takes 7 s there.
                streaming = self._t_start and not self._silent
                for call in (dev.stop, dev.close) if streaming else (dev.close,):
                    try:
                        call()
                    except Exception:  # expected after a disconnect
                        log.warning("bitalino: %s failed", call.__name__, exc_info=True)
            for event in (self._done, self._ready, self._first):
                event.set()

    def _connect(self):
        """Open the device, retrying while it refuses. None if stopped meanwhile."""
        deadline = time.monotonic() + RETRY_S
        while not self._stopping:
            try:
                return self._open()
            except RuntimeError as e:  # the SDK's only connection error type
                if time.monotonic() >= deadline:
                    raise
                log.warning("bitalino: %s: %s Retrying.", self._address, e)
                self._go.wait(1.0)  # cut short by stop()
        return None

    def _open(self):
        plux = load_plux()
        adapter = self

        class Device(plux.BITalinoDev):
            def __init__(self, address):
                plux.BITalinoDev.__init__(address)  # the SDK's own calling convention

            # Returning True ends loop(). An exception must never escape into the SDK.
            def onRawFrame(self, nSeq, data):
                try:
                    return adapter._frame(nSeq, data)
                except Exception as e:
                    log.exception("bitalino: frame callback failed")
                    adapter._anomaly("callback_error", repr(e))
                    return adapter._stopping

            def onTimeout(self):
                if not adapter._silent and not adapter._stopping:
                    adapter._silent = True
                    adapter._anomaly("no_data", f"no frames since nSeq {adapter._last}")
                return adapter._stopping

            def onEvent(self, event):
                if type(event).__name__ == "Disconnect" and not adapter._stopping:
                    adapter._anomaly(
                        "connection_lost", f"disconnect event: {getattr(event, 'reason', '')}"
                    )
                return adapter._stopping

        return Device(self._address)

    def _frame(self, nseq: int, data) -> bool:
        arrival = time.time()
        with self._lock:
            if self._stopping:
                return True
            t = self._t_start + nseq / self._hz
            if self._last is None:
                if nseq != 0 and self._restarts < MAX_RESTARTS:
                    # Before the take's first sample, so nothing recorded is lost (ADR 0016).
                    self._restarts += 1
                    self._restart = True
                    self._anomaly("stream_restarted", f"first nSeq was {nseq}", nseq, t)
                    return True
                if nseq != 0:
                    self._anomaly("nseq_first", f"first nSeq is {nseq}", nseq, t)
            elif nseq - self._last != 1:
                self._anomaly("nseq_gap", f"{self._last} -> {nseq}", nseq - self._last, t)
            self._last, self._last_arrival, self._silent = nseq, arrival, False
            values = {f"A{c}": [data[i]] for i, c in enumerate(self._channels)}
            self._sink(
                SampleBatch(STREAM, {"t": [t], "arrival_ts": [arrival], "nseq": [nseq], **values})
            )
            self._n += 1
        self._first.set()
        return False
