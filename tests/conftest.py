"""Shared test isolation. No test reads the real /etc/rp1-monitor/station.toml."""

import pytest


@pytest.fixture(autouse=True)
def _isolated_station_config(tmp_path, monkeypatch):
    from rp1_monitor import station_config

    monkeypatch.setattr(station_config, "STATION_CONFIG_PATH", tmp_path / "no-system-config" / "station.toml")
