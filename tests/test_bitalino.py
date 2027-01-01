"""BITalino adapter against a fake ``plux`` module, through the real session manager. No hardware."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from helpers import read_jsonl

from physiosync.adapters import bitalino
from physiosync.adapters.base import DeviceStatus, StopInfo, StreamSpec
from physiosync.adapters.bitalino import BitalinoAdapter
from physiosync.capture.session import SessionError, SessionManager
from physiosync.store.manifest import read_manifest

CFG = {"address": "98:D3:C1:FD:ED:B7", "channels": [3, 1], "hz": 100}


class Script:
    """What the fake device does: the frames it sends, then how ``loop`` goes on."""

    def __init__(self, nseqs=range(10), then="idle", connect_error=None, refusals=0, bad=0):
        self.nseqs, self.then, self.connect_error = nseqs, then, connect_error
        self.refusals = refusals  # connection attempts refused before one succeeds
        self.bad = bad  # streams that open with the stray frame before a good one
        self.calls = []


def fake_plux(script):
    class BITalinoDev:
        def __init__(address):  # the SDK's convention: called with the address only
            script.calls.append("open")
            script.refusals -= 1
            if script.refusals >= 0:
                raise RuntimeError("The device could not be found.")
            if script.connect_error:
                raise RuntimeError(script.connect_error)

        def setTimeout(self, ms):
            self.ms = ms

        def getBattery(self):
            return 86.979

        def start(self, hz, channels, bits):
            script.calls.append(("start", hz, channels))

        def loop(self):
            script.bad -= 1
            for n in [12, 17, 18] if script.bad >= 0 else script.nseqs:
                if self.onRawFrame(n, (n, 500)):
                    return
            if script.then == "raise":
                raise RuntimeError("The communication with the device was lost.")
            if script.then == "hang":
                time.sleep(1.0)
                return
            if script.then == "idle":  # stop() comes before the first receive timeout
                time.sleep(0.3)
            while not self.onTimeout():  # silent: only the receive timeout fires
                time.sleep(0.02)

        def stop(self):
            script.calls.append("stop")

        def close(self):
            script.calls.append("close")

    return SimpleNamespace(BITalinoDev=BITalinoDev)


def capture(monkeypatch, tmp_path, script, extra=None):
    monkeypatch.setattr(bitalino, "load_plux", lambda: fake_plux(script))

    async def go():
        mgr = SessionManager(tmp_path, "x", {"bitalino": BitalinoAdapter, **(extra or {})})
        take = await mgr.start({"bitalino": CFG, **{k: {} for k in extra or {}}})
        await asyncio.sleep(0.1)
        return take, await mgr.stop()

    take, m = asyncio.run(go())
    assert read_manifest(take / "manifest.json") == m  # anomalies included
    assert script.calls[-1] == "close"
    return read_jsonl(take, "bitalino.main"), m


def kinds(m):
    return [(a.kind, a.magnitude) for a in m.anomalies]


def test_normal_run(monkeypatch, tmp_path):
    script = Script(range(50))
    rows, m = capture(monkeypatch, tmp_path, script)
    info = m.streams["bitalino.main"]
    assert list(rows[0]) == ["t", "arrival_ts", "nseq", "A1", "A3"]  # data arrives in port order
    assert ("start", 100, [1, 3]) in script.calls
    assert [(r["nseq"], r["A1"], r["A3"]) for r in rows] == [(n, n, 500) for n in range(50)]
    assert [r["t"] for r in rows] == [info.epoch_utc + n / 100 for n in range(50)]
    assert (info.n_samples, info.epoch_method, info.source) == (50, "host:t_start", "bitalino")
    assert m.device_info["bitalino"]["battery_percent"] == 87.0
    assert m.warnings == [] and kinds(m) == []


def test_bad_start_is_restarted_before_the_take(monkeypatch, tmp_path):
    script = Script(bad=2)
    rows, m = capture(monkeypatch, tmp_path, script)
    assert [r["nseq"] for r in rows] == list(range(10))  # nothing from the bad streams
    assert rows[0]["t"] == m.streams["bitalino.main"].epoch_utc  # t_start of the good one
    assert kinds(m) == [("stream_restarted", 12)] * 2
    starts = [c if isinstance(c, str) else c[0] for c in script.calls]
    assert starts == ["open", "start", "stop", "start", "stop", "start", "stop", "close"]


def test_gap_and_persistent_bad_start_are_reported_not_corrected(monkeypatch, tmp_path):
    rows, m = capture(monkeypatch, tmp_path, Script([12, 17, 18]))
    epoch = m.streams["bitalino.main"].epoch_utc
    assert [r["nseq"] for r in rows] == [12, 17, 18]
    assert rows[0]["t"] == epoch + 0.12  # t_start + nSeq / f, as in docs/adapters.md
    assert kinds(m) == [("stream_restarted", 12)] * 3 + [("nseq_first", 12), ("nseq_gap", 5)]


def test_connection_lost_mid_capture_keeps_the_take(monkeypatch, tmp_path):
    rows, m = capture(monkeypatch, tmp_path, Script(then="raise"))
    assert len(rows) == 10
    assert kinds(m) == [("connection_lost", None)]


def test_silent_device_still_stops_and_is_reported_once(monkeypatch, tmp_path):
    script = Script(then="silent")
    rows, m = capture(monkeypatch, tmp_path, script)
    assert len(rows) == 10
    assert [a.kind for a in m.anomalies] == ["no_data", "connection_lost"]
    assert 0 < m.anomalies[1].magnitude < 1  # seconds without data at the end of the take
    assert "stop" not in script.calls  # it could not reach a device that is gone


def test_stop_gives_up_on_a_stuck_sdk(monkeypatch, tmp_path):
    monkeypatch.setattr(bitalino, "STOP_S", 0.1)
    script = Script(then="hang")
    script.calls.append("close")  # the thread is still in loop() when capture() checks
    monkeypatch.setattr(bitalino, "load_plux", lambda: fake_plux(script))

    async def go():
        mgr = SessionManager(tmp_path, "x", {"bitalino": BitalinoAdapter})
        await mgr.start({"bitalino": CFG})
        t = time.monotonic()
        m = await mgr.stop()
        return time.monotonic() - t, m

    took, m = asyncio.run(go())
    assert took < 0.8
    assert m.streams["bitalino.main"].n_samples == 10
    assert ("stop_timeout", 0.1) in kinds(m)


def test_stop_before_start(monkeypatch):
    script = Script()
    monkeypatch.setattr(bitalino, "load_plux", lambda: fake_plux(script))

    async def go():
        assert (await BitalinoAdapter().stop()).n_samples == {}  # never even configured
        a = BitalinoAdapter()
        await a.configure(CFG)
        assert (await a.probe()).connected
        return await a.stop()

    assert asyncio.run(go()).n_samples == {"bitalino.main": 0}
    assert script.calls == ["open", "close"]


@pytest.mark.parametrize(
    "script, message",
    [
        (Script(connect_error="The device could not be found."), "could not be found"),
        (Script(nseqs=(), then="raise"), "no data arrived"),
    ],
)
def test_failed_start_tells_the_operator_and_leaves_nothing(monkeypatch, tmp_path, script, message):
    monkeypatch.setattr(bitalino, "RETRY_S", 0.0)
    with pytest.raises(SessionError, match=message):
        capture(monkeypatch, tmp_path, script)
    assert list(tmp_path.glob("takes/*")) == []


def test_refused_connection_is_retried(monkeypatch, tmp_path):
    """The device refuses connections for a while after the previous take closed."""
    script = Script(refusals=1)
    rows, _ = capture(monkeypatch, tmp_path, script)
    assert len(rows) == 10 and script.calls[:2] == ["open", "open"]


def test_later_adapter_failing_closes_the_probed_connection(monkeypatch, tmp_path):
    class Absent:
        id, streams = "absent", [StreamSpec(id="absent.x", columns=("t",), time_column="t")]

        async def configure(self, cfg):
            pass

        async def probe(self):
            return DeviceStatus(connected=False, detail="nobody home")

        async def stop(self):
            return StopInfo(0.0, {})

    script = Script()
    with pytest.raises(SessionError, match="nobody home"):
        capture(monkeypatch, tmp_path, script, {"absent": Absent})
    assert script.calls == ["open", "close"]
    assert list(tmp_path.glob("takes/*")) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"address": "nope"},
        {"channels": []},
        {"channels": [0]},
        {"channels": [1, 1]},
        {"channels": [True]},
        {"hz": 50},
        {"rate": 100},
    ],
)
def test_bad_configuration_is_refused(bad):
    with pytest.raises(ValueError):
        asyncio.run(BitalinoAdapter().configure({**CFG, **bad}))


def test_loader_names_the_platform_and_path_it_wanted(monkeypatch):
    monkeypatch.setattr(bitalino.platform, "machine", lambda: "riscv")
    with pytest.raises(ImportError, match="riscv.*PLUX-API-Python3"):
        bitalino.load_plux()
