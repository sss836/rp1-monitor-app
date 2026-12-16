"""Simulated IMU frames only. No connection to a robot."""
import math
import os
from datetime import datetime, timezone
from time import monotonic

import pytest
from rp1_monitor.imu_attitude import ATTITUDE, QUATERNION, UNKNOWN, attitude_degrees


def frame(q):
    return dict(robot_id="SIM-IMU", source_kind="simulated", stream_id="simulated",
                sampled_at=datetime.now(timezone.utc).isoformat(), values=dict(zip(QUATERNION, q)),
                ages_ms=dict.fromkeys(QUATERNION, 10.), catalog=[])


def test_attitude_axis_order_and_normalization():
    assert attitude_degrees(frame([1, 0, 0, 0])) == (0, 0, 0)
    assert attitude_degrees(frame([1, 0, 0, 1])) == pytest.approx((90, 0, 0))
    assert attitude_degrees(frame([-1, 1, 0, 0])) == pytest.approx((0, -90, 0))
    assert attitude_degrees(frame([1, 0, 1, 0])) == (None, None, 90)
    assert attitude_degrees(frame([1, 0, -1, 0])) == (None, None, -90)
    # Z=30°, Y=20°, X=10°.
    assert attitude_degrees(frame([.95154852464, .03813457647, .18930785741, .23929833774])) == pytest.approx((30, 10, 20))


def test_attitude_invalid_or_expired():
    for q in ([0]*4, [1, 0, 0], [0, 0, 0, None], [0, math.nan, 1, 0], [True, 0, 0, 0]):
        assert attitude_degrees(frame(q)) == UNKNOWN
    data = frame([1, 0, 0, 0])
    assert attitude_degrees(data, 991) == UNKNOWN
    assert attitude_degrees(dict(data, upload={"collector_connected": False})) == UNKNOWN
    data["ages_ms"][QUATERNION[1]] = 42
    assert attitude_degrees(data) == UNKNOWN
    data["ages_ms"].clear()
    assert attitude_degrees(data) == UNKNOWN


def test_live_readouts_and_curves(monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from rp1_monitor.desktop import MonitorWindow
    app = QApplication.instance() or QApplication([])
    window = MonitorWindow("http://127.0.0.1:1")
    monkeypatch.setattr(window.joint_inspection_panel, "set_frame", lambda _: None)
    monkeypatch.setattr(window.operations_panel, "set_frame", lambda _: None)
    monkeypatch.setattr(window, "render_health", lambda *_args, **_kwargs: None)
    group = window.group.findText("IMU姿态角 / °")
    assert group >= 0 and window.group.findText("IMU四元数") >= 0
    window.group.setCurrentIndex(group)
    data = frame([1, 0, 0, 1])
    window.on_frame(data)
    assert not ATTITUDE.keys() & data["values"].keys()
    assert window.metric_list.count() == 3
    assert set(window.curves) == set(ATTITUDE)
    assert "90.00°" in window.attitude_labels["imu.euler.yaw"].text()
    assert "0.00°" in window.attitude_labels["imu.euler.roll"].text()
    window.last_received = monotonic() - 1.1
    with monkeypatch.context() as m:
        m.setattr(window, "reader", object())
        window.check_stale()
    assert all("—" in label.text() for label in window.attitude_labels.values())
    window.on_frame(frame([1, 0, 0, 10]))
    window.on_frame(frame([1, 0, 0, -10]))
    assert math.isnan(window.buffers["imu.euler.yaw"][-2][1])
    window.on_frame(frame([0, 0, 0, 0]))
    assert all(math.isnan(window.buffers[key][-1][1]) for key in ATTITUDE)
    window.close()
    app.processEvents()
