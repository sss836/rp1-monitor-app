"""Simulated native zero inspection. No SDK, SSH or CAN."""
import json
import math
import queue
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest

from rp1_monitor import calibration_mapping as mapping
from rp1_monitor import motor_control_runtime as runtime
from rp1_monitor import motor_control_transport as transport
from rp1_monitor import postzero_reader as reader
from rp1_monitor.software_zero import SoftwareZero, SPEED_DEG_S, HOLD_S


def simulated(dof, digest=None):
    digest = digest or reader.HIP_ZERO[dof]
    binding = mapping.version_bound_mapping(dof, configuration_sha256=digest)
    binding["source_verified"] = True
    logical = [0.] * dof
    logical[0], logical[2], logical[4], logical[-1] = .04, -.08, .025, -.03
    positions = mapping.logical_to_motor(logical, binding)
    return binding, positions


@pytest.mark.parametrize("dof", [24, 28])
@pytest.mark.parametrize("digests", [reader.HIP_ZERO, reader.RP134_ZERO, reader.LEGACY_ZERO])
def test_bounded_software_zero(dof, digests):
    digest = digests[dof]
    b, pos = simulated(dof, digest)
    torque = [0.] * dof
    zero = SoftwareZero(b, digest, pos, torque, 0, .2)
    first, kp, kd = zero.step(0, pos, torque)
    assert first == pytest.approx(pos, abs=1e-6) and kp == [0.] * dof and kd == [.2] * dof
    phases = set()
    old = zero.start
    for i in range(1, 161):
        pos, kp, kd = zero.step(i * .1, pos, torque)
        angles, _ = mapping.motor_to_logical(pos, torque, b)
        assert max(abs(x-y) for x, y in zip(angles, old)) <= math.radians(.1*SPEED_DEG_S) + 1e-6
        old = angles
        phases.add(zero.phase)
    assert phases == {"approach", "settle", "hold"}
    assert max(map(abs, old)) < 1e-6
    assert abs(pos[4]) > .001 and abs(pos[5]) > .001
    assert pos[2] == pos[9] == 0 and b["motors"][2]["software_offset_rad"] != 0
    assert len(kp) == len(kd) == dof and min(kp) > 0 and min(kd) > 0
    assert zero.holding_since >= zero.duration + 3
    with pytest.raises(ValueError, match="目视"):
        zero.step(16.1, [pos[0]+.04, *pos[1:]], torque)


def test_no_false_arrival_or_unverified_mapping():
    b, pos = simulated(24)
    digest = reader.HIP_ZERO[24]
    torque = [0.] * 24
    with pytest.raises(ValueError):
        SoftwareZero(dict(b, source_verified=False), digest, pos, torque, 0, 0)
    with pytest.raises(ValueError):
        SoftwareZero(b, reader.RP134_ZERO[24], pos, torque, 0, 0)
    zero = SoftwareZero(b, digest, pos, torque, 0, 0)
    with pytest.raises(ValueError, match="周期"):
        zero.step(.2, pos, torque)
    with pytest.raises(ValueError, match="时限"):
        for i in range(180):
            zero.step(i * .1, pos, torque)
    assert zero.holding_since is None
    zero = SoftwareZero(b, digest, pos, torque, 0, 0)
    with pytest.raises(ValueError, match="偏差"):
        zero.step(.1, [pos[0]+.15, *pos[1:]], torque)


@pytest.mark.parametrize("abort", [True, False])
def test_session_requires_confirmation_and_disables(monkeypatch, abort):
    b, pos = simulated(28)
    clock, events, sent = [5.], [], []
    session_id = str(uuid4())
    control = runtime.InputPump(None, session_id)
    def command(target, **kwargs):
        pos[:] = target
        sent.append(list(target))
    driver = SimpleNamespace(feedback=SimpleNamespace(snapshot=lambda: (list(pos), [0.]*28)),
                             command=command, disable=lambda: True, close=lambda: None)
    session = runtime.ControlSession(b["motors"], 28, control, events.append, driver=driver, clock=lambda: clock[0])
    session.digest = reader.HIP_ZERO[28]
    session.inspection_mapping = b
    monkeypatch.setattr(reader, "load_configuration", lambda *a, **k: (b["motors"], session.digest))
    monkeypatch.setattr(runtime, "validate_driver_sources", lambda root: None)
    original = mapping.version_bound_mapping
    monkeypatch.setattr(mapping, "version_bound_mapping",
                        lambda *a, **k: b if k.get("root") else original(*a, **k))
    cmd = dict(command="software_zero", confirmed=True, digest=session.digest, session_id=session_id,
               start=list(pos), feedback_time=clock[0])
    with pytest.raises(ValueError):
        session.handle(cmd)
    session.enabled = True
    for change in [dict(confirmed=False), dict(confirmed=1), dict(digest="other"), dict(feedback_time=2),
                   dict(start=[1]*28), dict(target=[1]*28)]:
        with pytest.raises(ValueError):
            session.handle({**cmd, **change})
    assert not sent
    session.handle(cmd)
    assert events[-1]["state"] == "zeroing"
    with pytest.raises(ValueError):
        session.handle(cmd)
    for i in range(500):
        if abort and i == 35:
            control.disable_requested.set()
        clock[0] += .1
        session.tick()
        if not session.enabled:
            break
    assert session.disable_sent and session.zero is None and events[-1]["state"] == "disabled"
    if abort:
        assert len(sent) == 35
    else:
        assert clock[0] > HOLD_S + 5
        data = [e for e in events if e["type"] == "software_zero"]
        assert data[-1]["phase"] == "hold" and max(map(abs, data[-1]["angles_deg"])) < 1e-6
        packet = dict(data[-1], session_id=session_id, source_kind="hardware")
        assert transport.validate_event(json.dumps(packet), session_id, 28) == packet
        with pytest.raises(transport.MotorControlError):
            transport.validate_event(json.dumps(dict(packet, angles_deg=[])), session_id, 28)


def test_ssh_bootstrap_is_self_contained():
    import subprocess
    import sys
    source = transport.helper_source().split("raise SystemExit(namespace['main']())")[0]
    subprocess.run([sys.executable, "-B", "-"], input=source, text=True, check=True)
    assert len(transport.build_remote_command(24, str(uuid4()))) < 96*1024


def test_native_confirmation_and_stop(monkeypatch, tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication, QMessageBox
    from rp1_monitor.desktop_manual_check import ManualCalibrationDialog
    app = QApplication.instance() or QApplication([])
    context = dict(robot_id="simulated", source_kind="simulated", configured_dof=24)
    dialog = ManualCalibrationDialog(lambda: context, lambda: context, directory=tmp_path)
    assert not dialog.zero_button.isEnabled()
    monkeypatch.setattr(dialog, "launch_context", lambda: context)
    worker = SimpleNamespace(commands=queue.Queue(), isRunning=lambda: True, cancel_event=threading.Event())
    worker.stop = worker.cancel_event.set
    dialog.worker = worker
    dialog.session_id = str(uuid4())
    def event(kind, **fields):
        dialog.on_event(dict(type=kind, session_id=dialog.session_id, **fields))
    b, pos = simulated(24)
    event("metadata", motors=b["motors"], dof=24, position_basis="motor_output_sdk_rad",
          calibration_check_ready=True, configuration_sha256=reader.HIP_ZERO[24])
    event("state", state="enabled")
    event("feedback", enabled=True, positions_rad=pos, torques_nm=[0.]*24, feedback_time=1.)
    assert not dialog.zero_button.isEnabled()
    dialog.site_ready.setChecked(True)
    assert dialog.zero_button.isEnabled()
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
    dialog.zero_button.click()
    assert worker.commands.empty()
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    dialog.zero_button.click()
    cmd = worker.commands.get_nowait()
    assert cmd["command"] == "software_zero" and cmd["confirmed"] is True
    assert not dialog.zero_button.isEnabled()
    event("state", state="zeroing")
    event("software_zero", phase="hold", angles_deg=[.2]*24, progress=1., remaining_s=25)
    assert dialog.zero_table.rowCount() == 24 and '目视' in dialog.status.text()
    assert dialog.report is None and not dialog.start_button.isEnabled()
    dialog.stop_button.click()
    assert worker.cancel_event.is_set() and dialog.state == "stopping"
    dialog.worker = None
    dialog.close()
    app.processEvents()
