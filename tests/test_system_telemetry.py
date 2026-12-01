from itertools import count
from types import SimpleNamespace
from unittest.mock import Mock

from openagent_server.gateway.api import system


async def test_periodic_telemetry_reuses_host_scans_and_rest_refreshes_them(monkeypatch):
    clock = SimpleNamespace(seconds=0.0)
    monkeypatch.setattr(system, "time", SimpleNamespace(
        monotonic=lambda: clock.seconds,
        time=lambda: 1_000_000 + clock.seconds,
    ))
    monkeypatch.setattr(system, "_prime_cpu", lambda: None)
    monkeypatch.setattr(system, "_collect_host", dict)
    monkeypatch.setattr(system, "_collect_memory", dict)
    monkeypatch.setattr(system, "_collect_swap", dict)
    monkeypatch.setattr(system, "_collect_disks", list)
    monkeypatch.setattr(system, "_primary_interface", lambda: ("", "", ""))
    cpu_samples = count()
    monkeypatch.setattr(system, "_collect_cpu", lambda: {"sample": next(cpu_samples)})
    processes = Mock(side_effect=[[{"pid": 123}], [{"pid": 456}], [{"pid": 789}]])
    sockets = Mock(side_effect=[4, 6, 8])
    monkeypatch.setattr(system, "_collect_processes", processes)
    monkeypatch.setattr(system, "_safe_connection_count", sockets)
    telemetry = system.SystemTelemetry()

    for sample, seconds in enumerate(range(0, 10, 2)):
        clock.seconds = seconds
        snapshot = await telemetry.snapshot(refresh_details=False)
        assert snapshot["cpu"] == {"sample": sample}
        assert snapshot["processes"] == [{"pid": 123}]
        assert snapshot["network"]["connections"] == 4
    assert processes.call_count == sockets.call_count == 1

    clock.seconds = 10
    expired = await telemetry.snapshot(refresh_details=False)
    assert expired["processes"] == [{"pid": 456}]
    assert expired["network"]["connections"] == 6

    clock.seconds = 11
    rest = await telemetry.snapshot()
    assert rest["processes"] == [{"pid": 789}]
    assert rest["network"]["connections"] == 8

    clock.seconds = 12
    broadcast = await telemetry.snapshot(refresh_details=False)
    assert broadcast["processes"] == rest["processes"]
    assert broadcast["network"]["connections"] == rest["network"]["connections"]
    assert processes.call_count == sockets.call_count == 3
