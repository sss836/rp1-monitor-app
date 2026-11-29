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
    factory.board_queue.append("fixture")
    workers.append(worker)
    assert len(preflight(win)) == 8
    assert not dialog.shutdown.called and factory.board_queue == ["fixture"]
    workers.clear()
    factory.board_queue.clear()
    dialog.worker = None
    execution._running = lambda: False
    win.motor_maintenance_panel.busy = False
    assert preflight(win) == []
