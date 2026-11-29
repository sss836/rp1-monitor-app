from types import SimpleNamespace as Obj
from unittest.mock import Mock

from rp1_monitor.update_preflight import preflight


def test_read_only_blockers_and_idle(monkeypatch):
    workers = []
    monkeypatch.setattr("rp1_monitor.update_preflight.pending_desktop_workers", lambda: workers)
    worker = Obj(isRunning=lambda: True)
    dialog = Obj(worker=worker, shutdown=Mock(side_effect=AssertionError))
    joints = Obj(**dict.fromkeys(["motor_control_dialog", "postzero_dialog", "joint_angle_monitor", "zero_reference_dialog"], dialog))
    execution = Obj(_running=lambda: True)
    joints.limit_analysis = Obj(execution_panel=execution)
    factory = Obj(busy=False, board_queue=[], result_summary=Obj(busy=False), _motion_worker=None)
    win = Obj(joint_inspection_panel=joints, factory_panel=factory, motor_maintenance_panel=Obj(busy=True),
              platform_worker=None, station_url=None, station_token_file=None)
    win.collector_dialog = Obj(worker=worker)
    factory.board_queue.append("fixture")
    workers.append(worker)
    assert len(preflight(win)) == 9
    assert not dialog.shutdown.called and factory.board_queue == ["fixture"]
    win.collector_dialog.worker = None
    workers.clear()
    factory.board_queue.clear()
    dialog.worker = None
    execution._running = lambda: False
    win.motor_maintenance_panel.busy = False
    assert preflight(win) == []


def test_station_busy_endpoint_reads_maintenance_lock(tmp_path):
    from threading import Lock

    from fastapi.testclient import TestClient

    from rp1_monitor.station import create_station_app

    directory = tmp_path / "station"
    app = create_station_app(directory)
    token = (directory / "viewer-token.txt").read_text().strip()
    client = TestClient(app, base_url="http://127.0.0.1:18980")
    path = "/api/v1/station/busy"
    assert client.get(path).status_code == 401
    headers = {"Authorization": f"Bearer {token}"}
    lock = Lock()
    app.state.station.connections["fixture"] = Obj(deploy_lock=lock)
    for busy in (False, True):
        if busy:
            lock.acquire()
        assert client.get(path, headers=headers).json() == {"connections": [{"robot_id": "fixture", "busy": busy}]}
        assert lock.locked() == busy
