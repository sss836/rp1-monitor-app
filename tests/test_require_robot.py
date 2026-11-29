from unittest.mock import Mock

from fastapi.testclient import TestClient

from rp1_monitor.station import create_station_app


def test_unknown_robot_uses_existence_query(tmp_path):
    app = create_station_app(tmp_path)
    app.state.store.snapshots = Mock(side_effect=AssertionError("materialized all robots"))
    client = TestClient(app, base_url="http://127.0.0.1:18980")
    auth = {"Authorization": "Bearer " + (tmp_path/"viewer-token.txt").read_text().strip()}
    assert client.get("/api/v1/robot-monitors/absent/alerts", headers=auth).status_code == 404
    app.state.store.snapshots.assert_not_called()
