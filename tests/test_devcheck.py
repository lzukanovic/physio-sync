"""devcheck's operator cues, on replayed devices, and its messages when the glasses are gone."""

import asyncio
import socket

import pytest

from physiosync import devcheck
from physiosync.adapters import tobii


@pytest.mark.parametrize("seconds, last, waits", [(0.4, 0.1, [0.3, 0.1]), (0.2, 60.0, [0.1, 0.1])])
def test_cues_to_tap(monkeypatch, tmp_path, capsys, seconds, last, waits):
    monkeypatch.setenv("PHYSIOSYNC_DATA", str(tmp_path))
    monkeypatch.setattr(devcheck, "LAST_TAPS_S", last)
    slept, sleep = [], asyncio.sleep

    async def spy(s):
        slept.append(s)
        await sleep(s)

    monkeypatch.setattr(devcheck.asyncio, "sleep", spy)
    configs = {"replay:bitalino": {}, "replay:tobii": {}}
    asyncio.run(devcheck.run(configs, seconds, taps=True))
    out = capsys.readouterr().out
    assert out.count("\a") == 3
    assert out.index("TAP NOW") < out.index("TAP AGAIN NOW") < out.index("Recording finished")
    first = next(i for i, s in enumerate(slept) if s == pytest.approx(waits[0]))
    assert any(s == pytest.approx(waits[1]) for s in slept[first + 1 :])


def test_calibration_is_retried_then_refuses_to_record(monkeypatch):
    monkeypatch.setattr(devcheck.time, "sleep", lambda s: None)
    results = [False, True]
    monkeypatch.setattr(devcheck, "calibrate", lambda host: results.pop(0))
    devcheck.run_calibration("g")
    monkeypatch.setattr(devcheck, "calibrate", lambda host: False)
    with pytest.raises(SystemExit, match="nothing was recorded"):
        devcheck.run_calibration("g")


def test_unreachable_glasses_name_the_cable_first(monkeypatch):
    with socket.socket() as s:  # a port nobody listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    connection = tobii.http.client.HTTPConnection
    monkeypatch.setattr(
        tobii.http.client,
        "HTTPConnection",
        lambda ip, timeout: connection(ip, port, timeout=timeout),
    )
    with pytest.raises(OSError, match="Check the Ethernet cable first"):
        tobii.rest("127.0.0.1", "GET", "system.version")

    def unknown(*args, **kwargs):
        raise socket.gaierror(8, "nodename nor servname provided")

    monkeypatch.setattr(tobii.socket, "getaddrinfo", unknown)

    async def probe():
        a = tobii.TobiiAdapter()
        await a.configure({"host": "nowhere.local"})
        return await a.probe()

    status = asyncio.run(probe())
    assert not status.connected and "Check the Ethernet cable first" in status.detail
