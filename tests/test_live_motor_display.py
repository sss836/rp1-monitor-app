"""Exercise the live reader through its actual event protocol without a CAN device."""
import io
import struct
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from rp1_monitor import postzero_passive, postzero_reader
from rp1_monitor.joint_display import indexed_joint_name, joint_profile, motor_description, reported_joints
from rp1_monitor.postzero import CONFIGURATION_SHA256, LiveMotorAngles


@pytest.mark.parametrize("mode", ["passive", "query"])
def test_raw_monitor_runs_past_three_rounds_and_expires(monkeypatch, tmp_path, mode):
    reader = postzero_reader
    dof = 24
    sid = str(uuid4())
    motors = joint_profile(dof)[0]["motors"]
    emitted = []
    session = LiveMotorAngles(sid, dof, "TEST", capture_mode=mode)
    replies = dict(status="timeout", angle_deg=None, received_at=None, rx_monotonic_ns=None,
                   raw_hex=None, fault=None, kernel_rx_timestamp=False)

    def check():
        if session._next_sample >= dof * 5:
            raise reader.Cancelled()

    control = SimpleNamespace(check=check, pause=lambda _: check())
    def receive(output, event):
        emitted.append(event["type"])
        session.ingest(event)

    monkeypatch.setattr(reader, "restrict_affinity", lambda: [1])
    monkeypatch.setattr(reader, "load_configuration", lambda _, **kwargs: (motors, CONFIGURATION_SHA256[dof]))
    monkeypatch.setattr(reader, "open_can", lambda *args: SimpleNamespace(close=lambda: None, setsockopt=lambda *a: None))
    monkeypatch.setattr(reader, "emit", receive)
    monkeypatch.setattr(reader, "MOTOR_CONTROL_LOCK", str(tmp_path / "reader.lock"))
    if mode == "query":
        def query(sock, motor, ctl, guard):
            sent = time.monotonic_ns()
            if session._next_sample // dof == 4 and session._next_sample % dof == 1:
                return {**replies, "query_sent_monotonic_ns": sent}
            return dict(status="fresh", angle_deg=12.5, received_at="2026-11-25T00:00:00+00:00",
                        query_sent_monotonic_ns=sent, rx_monotonic_ns=sent+1, fault=0,
                        raw_hex=(b"\xa0\x01"+struct.pack(">f",12.5)).hex(), kernel_rx_timestamp=True)
        monkeypatch.setattr(reader, "SessionControl", lambda *args: control)
        monkeypatch.setattr(reader, "WriterGuard", lambda _: SimpleNamespace(check=lambda **kw: check()))
        monkeypatch.setattr(reader, "query_once", query)
        remote = reader
    else:
        remote = postzero_passive
        monkeypatch.setattr(remote, "PassiveControl", lambda *args: control)
        monkeypatch.setattr(remote, "collect_round", lambda *a: (
            time.monotonic_ns(), [{**replies, "enabled": None} for _ in motors]))
    assert remote.run_session(dof, sid, live=True, stdin=io.StringIO(), output=io.StringIO()) == 0
    assert emitted.count("sample") == dof * 5 and emitted[-1] == "complete"
    assert len(session.samples) == dof
    rows = session.report()["rows"]
    assert rows[1]["angle_deg"] is None and rows[1]["status"] == "timeout"
    if mode == "query":
        assert rows[0]["angle_deg"] == 12.5
        clock = time.monotonic_ns() + 3_100_000_000
        monkeypatch.setattr(time, "monotonic_ns", lambda: clock)
        assert session.report()["rows"][0]["angle_deg"] is None
        assert session.report()["rows"][0]["status"] == "stale"


def test_reported_names_use_deploy_order_and_explicit_names_survive_reordering():
    for dof in (24, 28):
        frame = {"source_kind": "ros2", "joint_names": [f"joint_{i+1}" for i in range(dof)]}
        names = reported_joints(frame)
        assert names[3] == "left_knee_joint"
        assert indexed_joint_name(3, names[3], "joint_4") == "left_knee_joint · 03 / joint_4"
        assert indexed_joint_name(3, names[3], names[3]) == "left_knee_joint · 03"
        assert names[19] == ("right_shoulder_pitch_joint" if dof == 24 else "left_wrist_yaw_joint")
        assert motor_description(dof, 3)[0] == "left_knee_joint"
        assert "pitch " in motor_description(dof, 4)[1] and "roll " in motor_description(dof, 5)[1]
        assert reported_joints({**frame, "joint_names": list(reversed(names))}) == names[::-1]
        assert not reported_joints({**frame, "health": {"motor_map": {"dof": 52 - dof}}})
        assert not reported_joints({**frame, "joint_names": ["joint_1"] * dof})
