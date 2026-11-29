import re

from fastapi.testclient import TestClient

from rp1_monitor.logging_setup import configure
from rp1_monitor.station import create_station_app, rotate_startup_log


def test_maintenance_failure_has_private_diagnostic(tmp_path, monkeypatch):
    station = tmp_path / "station"
    app = create_station_app(station)
    hub = configure("station", tmp_path / "log")
    cursor = hub.seq
    def fail(_):
        raise RuntimeError("boom secret=abc123")
    monkeypatch.setattr(app.state.station, "motor_parameters", fail)
    resp = TestClient(app, base_url="http://127.0.0.1:18980").post(
        "/api/v1/station/motor-parameters",
        headers={"Authorization": "Bearer " + (station / "viewer-token.txt").read_text().strip(),
                 "X-RP1-Station-Token": (station / "station-token.txt").read_text().strip()},
        json={"robot_id":"RP1-TEST","relay_url":"http://127.0.0.1:9124","request":{},"sudo_password":"demo-pass"})
    assert resp.status_code == 503
    incident = re.search(r"诊断编号 ([0-9a-f]{8})", resp.json()["detail"])[1]
    row, = hub.since(cursor, text=incident)
    assert row["exc_type"] == "RuntimeError" and "abc123" not in str(row)


def test_rotate_startup_before_open(tmp_path):
    path = tmp_path / "station.log"
    for n in range(7):
        path.write_text(str(n)*10)
        rotate_startup_log(path, limit=8)
    assert path.with_suffix(".log.1").read_text() == "6"*10
    assert len(list(tmp_path.iterdir())) == 5
