import logging

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from rp1_monitor.logging_setup import configure
from rp1_monitor.station import create_station_app


def test_history_authentication_origin_and_live(tmp_path):
    directory = tmp_path / "station"
    app = create_station_app(directory)
    hub = configure("station", tmp_path / "log")
    token = (directory / "viewer-token.txt").read_text().strip()
    client = TestClient(app, base_url="http://127.0.0.1:18980")
    cursor = hub.seq
    log = logging.getLogger("rp1.station")
    log.error("station.example", extra={"robot_id": "demo"})
    path = "/api/v1/station/logs"
    assert client.get(path).status_code == 401
    data = client.get(path, headers={"Authorization": f"Bearer {token}"},
                      params={"since": cursor, "level": "ERROR", "robot_id": "demo"}).json()
    assert [r["event"] for r in data["items"]] == ["station.example"]
    url = "ws://127.0.0.1:18980" + path + "/stream"
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(url, headers={"Origin": ""}):
        pass
    with client.websocket_connect(url) as ws:
        ws.send_json({"token": "wrong"})
        assert ws.receive()["code"] == 1008
    with client.websocket_connect(url) as ws:
        ws.send_json({"token": token, "since": cursor})
        assert ws.receive_json()["event"] == "station.example"
        log.info("station.next")
        assert ws.receive_json()["event"] == "station.next"
