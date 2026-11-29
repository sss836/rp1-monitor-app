"""Exercise the encoder monitor UI with a synthetic worker and no SSH or CAN."""

import threading
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from rp1_monitor import desktop_joint_angle_monitor as monitor
from rp1_monitor.joint_display import joint_profile
from rp1_monitor.desktop_joints import JointInspectionPanel


class FakeWorker(QObject):
    received = Signal(dict)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, connection, password, dof, session_id, parent):
        super().__init__(parent)
        self.connection = connection
        self.dof = dof
        self.session_id = session_id
        self.cancel_event = threading.Event()

    def start(self):
        pass

    def send(self, kind, **fields):
        self.received.emit(dict(type=kind, session_id=self.session_id, **fields))


@pytest.fixture
def setup(monkeypatch, tmp_path):
    app = QApplication.instance() or QApplication([])
    known_hosts = tmp_path / "known_hosts"
    known_hosts.touch()
    binding = dict(robot_id="RP1-A", target="robo@192.168.137.250", connected=True, known_hosts=known_hosts)
    status = dict(robot_id="RP1-A", stream_id="stream-A", source_kind="ros2", connected=True,
                  can_preflight=True, configured_dof=24)
    clock = SimpleNamespace(monotonic=lambda: 30.0)
    monkeypatch.setattr(monitor, "time", clock)
    monkeypatch.setattr(monitor, "JointAngleWorker", FakeWorker)
    panel = JointInspectionPanel(lambda: binding)
    panel.calibration_context = lambda: status
    panel.resize(820, 700)
    panel.show()
    panel.monitor_source.setCurrentIndex(panel.monitor_source.findData("encoder"))
    app.processEvents()
    try:
        yield panel, binding, status, clock
    finally:
        reader = panel.joint_angle_monitor
        if reader.worker:
            reader.worker.finished.emit()
        panel.close()
        panel.deleteLater()
        app.processEvents()


def start_reader(panel):
    reader = panel.joint_angle_monitor
    reader.password.setText("synthetic test password")
    reader.start.click()
    assert reader.worker is not None
    return reader


def test_encoder_reading_is_explicit_and_expires_missing_or_old_rows(setup):
    panel, _, _, clock = setup
    assert panel.monitor_source.count() == 3
    assert panel.joint_angle_monitor.worker is None
    reader = start_reader(panel)
    worker = reader.worker
    assert reader.password.text() == ""
    assert worker.dof == 24
    worker.send("metadata", dof=24, joint_names=joint_profile(24)[0]["joint_names"])
    worker.send("frame", positions_deg=[-12.5] + [None] * 23, rx_monotonic_ns=[9_000_000_000] + [None] * 23,
                frame_monotonic_ns=10_000_000_000, sweep_s=1.15)
    assert reader.table.item(0, 0).text() == "right_hip_pitch_joint"
    assert reader.table.item(0, 1).text() == "-12.50"
    assert reader.table.item(1, 1).text() == "未知"
    assert reader.table.item(1, 3).text() == "缺失"
    clock.monotonic = lambda: 32.0
    reader.refresh()
    assert reader.table.item(0, 1).text() == "未知"
    assert reader.table.item(0, 3).text() == "过期"


@pytest.mark.parametrize("dof", [24, 28])
def test_ankles_show_each_shaft_even_when_joint_angle_is_unavailable(setup, dof):
    panel, _, status, clock = setup
    status["configured_dof"] = dof
    reader = start_reader(panel)
    binding = joint_profile(dof)[0]
    reader.worker.send("metadata", dof=dof, joint_names=binding["joint_names"])
    left, right = binding["closed_chain_pairs"]
    raw, stamps, positions, joint_stamps = ([None] * dof for _ in range(4))
    l6, l7 = left["motor_indices"]
    r6, r7 = right["motor_indices"]
    raw[l6], raw[l7], raw[r6], raw[r7] = 51.5, -42.0, -80.0, 89.0
    stamps[l6], stamps[l7], stamps[r6], stamps[r7] = (9_000_000_000, 9_040_000_000,
                                                        9_200_000_000, 9_350_000_000)
    def send():
        reader.worker.send("frame", positions_deg=positions, rx_monotonic_ns=joint_stamps,
                           raw_angles_deg=raw, raw_rx_monotonic_ns=stamps,
                           frame_monotonic_ns=10_000_000_000, sweep_s=1.2)
    send()
    for pair, reason, shaft_text in (
        (left, "关节角未解出", "can1/6 +51.50°  ·  can1/7 -42.00°"),
        (right, "回包相差 150 ms", "can2/6 -80.00°  ·  can2/7 +89.00°"),
    ):
        for i in (pair["pitch_index"], pair["roll_index"]):
            assert reader.table.item(i, 1).text() == reason
            assert reader.table.item(i, 4).text() == shaft_text
    assert "踝部电机有效反馈 4/4" in reader.status.text()
    raw[r6] = stamps[r6] = None
    for i in (left["pitch_index"], left["roll_index"]):
        positions[i], joint_stamps[i] = 1.25, stamps[l6]
    send()
    assert reader.table.item(left["pitch_index"], 1).text() == "+1.25"
    assert "can2/6 无有效回包" in reader.table.item(right["pitch_index"], 4).text()
    assert "can2/7 +89.00°" in reader.table.item(right["roll_index"], 4).text()
    assert "踝部电机有效反馈 3/4" in reader.status.text()
    clock.monotonic = lambda: 40.0
    reader.refresh()
    assert "can1/6 过期" in reader.table.item(left["pitch_index"], 4).text()
    assert "踝部电机有效反馈 0/4" in reader.status.text()
    panel.mark_disconnected()
    assert reader.table.item(right["pitch_index"], 4).text() == "—"


@pytest.mark.parametrize("change", ["source", "stream", "binding", "disconnect", "hide"])
def test_encoder_stops_on_navigation_or_robot_change(setup, change):
    panel, binding, status, _ = setup
    reader = start_reader(panel)
    worker = reader.worker
    if change == "source":
        panel.monitor_source.setCurrentIndex(panel.monitor_source.findData("reported"))
    elif change == "stream":
        status["stream_id"] = "new-stream"
        reader.refresh()
    elif change == "binding":
        binding["generation"] = 2
        reader.refresh()
    elif change == "disconnect":
        panel.mark_disconnected()
    else:
        panel.hide()
    assert worker.cancel_event.is_set()
    worker.send("metadata", dof=24, joint_names=joint_profile(24)[0]["joint_names"])
    assert reader.table.rowCount() == 0


def test_raw_query_and_control_cannot_overlap_encoder_session(setup):
    panel, _, _, _ = setup
    reader = start_reader(panel)
    panel.open_motor_control()
    assert panel.motor_control_dialog is None
    panel.monitor_source.setCurrentIndex(panel.monitor_source.findData("motor"))
    assert reader.worker.cancel_event.is_set()
    assert not panel.postzero_dialog.isEnabled()
    reader.worker.finished.emit()
    assert panel.postzero_dialog.isEnabled()


def test_raw_page_shows_only_fresh_shaft_angles_and_keeps_joint_limits_separate(setup):
    from rp1_monitor.postzero import CONFIGURATION_SHA256, LiveMotorAngles
    import struct
    import time
    from uuid import uuid4

    panel, _, _, _ = setup
    panel.monitor_source.setCurrentIndex(panel.monitor_source.findData("motor"))
    dialog = panel.postzero_dialog
    dof, sid = 24, str(uuid4())
    dialog.session = LiveMotorAngles(sid, dof, "RP1-A")
    dialog.on_event(dict(type="metadata", schema="rp1.postzero.v1", session_id=sid, dof=dof,
                         motors=joint_profile(dof)[0]["motors"], configuration_sha256=CONFIGURATION_SHA256[dof],
                         position_basis="motor_output_raw_deg", source_kind="lro_position_query", affinity=[1],
                         timestamp_basis="kernel_so_timestampns", started_monotonic_ns=1,
                         protocol_evidence="local_v1.02_and_upstream_query", firmware109_verified=False))
    def sample(sequence, angle):
        sent = sequence * 10 + 2
        return dict(type="sample", session_id=sid, index=sequence % dof, round=sequence // dof + 1,
                    query_sent_monotonic_ns=sent, rx_monotonic_ns=sent+1, emitted_monotonic_ns=sent+2,
                    status="fresh", kernel_rx_timestamp=True, received_at="2026-11-26T00:00:00Z", fault=0,
                    raw_hex=(b"\xa0\x01"+struct.pack(">f", angle)).hex(), angle_deg=angle)
    for seq in range(4 * dof):
        dialog.on_event(sample(seq, 100.0 + seq // dof))
    dialog.refresh()
    assert "left_knee_joint · can1 / 5" == dialog.table.item(3, 0).text()
    assert dialog.table.item(3, 1).text() == "+103.00"
    assert dialog.table.item(3, 2).text() == "-162.15 ～ +3.44"
    assert "left_ankle_pitch_joint / left_ankle_roll_joint（联动）" in dialog.table.item(4, 0).text()
    stale = sample(4 * dof, 123.0)
    dialog.on_event({**stale, "pc_received_ns": time.monotonic_ns() - 4_000_000_000})
    dialog.refresh()
    assert dialog.table.item(0, 1).text() == "—" and dialog.table.item(0, 4).text() == "过期"
    panel.mark_disconnected()
    assert dialog.table.item(3, 1).text() == "—"
    assert dialog._snapshot["rows"][3]["angle_deg"] == 103.0
