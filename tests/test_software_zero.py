"""Simulated native zero inspection. No SDK, SSH or CAN."""
import hashlib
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
from rp1_monitor.software_zero import HOLD_S, RAMP_S, SPEED_DEG_S, SoftwareZero, load_reset_profile


def simulated_profile(dof):
    return dict(kp=[25.] * dof, kd=[1.] * dof, sha256='a' * 64)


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
    zero = SoftwareZero(b, digest, pos, torque, 0, .2, profile=simulated_profile(dof))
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


@pytest.mark.parametrize("dof", [24, 28])
def test_deploy_turns_stay_fixed_through_reset_and_hold(dof):
    b, _ = simulated(dof)
    torque = [0.]*dof
    pos = mapping.logical_to_motor([0.]*dof, b)
    # Signed hip readings outside one revolution's principal interval.
    pos[2], pos[9] = math.radians(-338.13), math.radians(338.13)
    # Exercise a reversed motor and a coupled ankle as well.
    pos[6] = math.radians(359.)
    pos[4] += math.tau
    original = pos[:]
    zero = SoftwareZero(b, reader.HIP_ZERO[dof], pos, torque, 0, 0, profile=simulated_profile(dof))
    assert zero.start[b["joint_names"].index("left_hip_yaw_joint")] == pytest.approx(math.radians(21.87))
    assert zero.start[b["joint_names"].index("right_hip_yaw_joint")] == pytest.approx(math.radians(-21.87))
    assert zero.start[b["joint_names"].index("waist_yaw_joint")] == pytest.approx(math.radians(1.))
    assert zero.duration == pytest.approx(10.935)
    for step in range(500):
        prev = pos
        pos, _, _ = zero.step(step/10, prev, torque)
        if not step:
            assert pos == pytest.approx(original, abs=1e-6)
        assert max(abs(a-b) for a, b in zip(pos, prev)) <= math.radians(.30001)
        if not zero.remaining:
            break
    assert zero.remaining == 0 and zero.phase == "hold"
    assert zero.actual == pytest.approx([0.]*dof, abs=1e-6)
    assert pos[2] == pytest.approx(-math.tau) and pos[9] == pytest.approx(math.tau)
    assert pos[6] == pytest.approx(math.tau) and pos[4] == pytest.approx(original[4])


def test_deploy_turns_never_mask_limits_or_feedback_discontinuity():
    b, pos = simulated(28)
    torque = [0.]*28
    def start():
        return SoftwareZero(b, reader.HIP_ZERO[28], pos, torque, 0, 0, profile=simulated_profile(28))
    pos[2] = math.radians(-195.)
    with pytest.raises(ValueError, match=r"left_hip_yaw_joint 实测 \+165.00°"):
        start()
    pos[2] = math.radians(-338.13)
    zero = start()
    pos[2] += math.tau
    with pytest.raises(ValueError):
        zero.step(.05, pos, torque)
    pos[2] = 14.
    with pytest.raises(ValueError, match="SDK原始编码范围"):
        start()
    for revision in (reader.LEGACY_ZERO, reader.RP134_ZERO):
        old, pos = simulated(28, revision[28])
        pos[2] = math.radians(-338.13)
        with pytest.raises(ValueError, match="超出模型范围"):
            SoftwareZero(old, revision[28], pos, torque, 0, 0, profile=simulated_profile(28))


@pytest.mark.parametrize("dof", [24, 28])
def test_zero_limits_cover_every_axis_and_report_both_shoulders(dof):
    from rp1_monitor.manual_check_plan import builtin_manual_plan
    from rp1_monitor.software_zero import zero_issues

    b, pos = simulated(dof)
    digest = reader.HIP_ZERO[dof]
    plan = builtin_manual_plan(dof, digest)
    limits = [[-3.14, 3.14] for _ in range(dof)]
    assert not zero_issues(plan, [0.] * dof, limits)
    for i, (lo, hi) in enumerate(plan["original_ranges_rad"]):
        for angle in (lo-.001, hi+.001):
            angles = [0.]*dof
            angles[i] = angle
            issues = zero_issues(plan, angles, limits)
            assert len(issues) == 1 and plan["joint_names"][i] in issues[0]
    for row in b["rows"]:
        if row["name"].endswith("shoulder_pitch_joint"):
            pos[row["motor_index"]] = math.radians(172.82 if row["name"].startswith("left") else -172.82)
    pos[2] = math.radians(-338.13)
    with pytest.raises(ValueError) as exc:
        SoftwareZero(b, digest, pos, [0.]*dof, 0, 0, profile=dict(simulated_profile(dof), limits=limits))
    message = str(exc.value)
    assert "共 2 轴异常" in message and "left_shoulder_pitch_joint" in message and "right_shoulder_pitch_joint" in message
    assert "-187.18°" in message and "+187.18°" in message and "hip_yaw" not in message


def test_limit_error_identifies_stage_joint_feedback_and_range():
    b, pos = simulated(28)
    digest, torque = reader.HIP_ZERO[28], [0.]*28
    zero = SoftwareZero(b, digest, pos, torque, 0, 0, profile=simulated_profile(28))
    actual = zero.start[:]
    actual[b["joint_names"].index("left_knee_joint")] = math.radians(5)
    outside = mapping.logical_to_motor(actual, b)
    with pytest.raises(ValueError) as exc:
        SoftwareZero(b, digest, outside, torque, 0, 0, profile=simulated_profile(28))
    assert "归零前 left_knee_joint 实测 +5.00°" in str(exc.value)
    assert "-162.15° 至 +3.44°，已中止全身归零" in str(exc.value)
    with pytest.raises(ValueError, match="回位中 left_knee_joint"):
        zero.step(.01, outside, torque)


def test_no_false_arrival_or_unverified_mapping():
    b, pos = simulated(24)
    digest = reader.HIP_ZERO[24]
    torque = [0.] * 24
    with pytest.raises(ValueError):
        SoftwareZero(dict(b, source_verified=False), digest, pos, torque, 0, 0, profile=simulated_profile(24))
    with pytest.raises(ValueError):
        SoftwareZero(b, reader.RP134_ZERO[24], pos, torque, 0, 0, profile=simulated_profile(24))
    zero = SoftwareZero(b, digest, pos, torque, 0, 0, profile=simulated_profile(24))
    with pytest.raises(ValueError, match="周期"):
        zero.step(.2, pos, torque)
    with pytest.raises(ValueError, match="时限"):
        for i in range(180):
            zero.step(i * .1, pos, torque)
    assert zero.holding_since is None
    zero = SoftwareZero(b, digest, pos, torque, 0, 0, profile=simulated_profile(24))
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
    session.reset_profile = simulated_profile(28)
    monkeypatch.setattr(runtime, "load_reset_profile", lambda *args: simulated_profile(28))
    monkeypatch.setattr(reader, "load_configuration", lambda *a, **k: (b["motors"], session.digest))
    monkeypatch.setattr(runtime, "validate_driver_sources", lambda root: None)
    original = mapping.version_bound_mapping
    monkeypatch.setattr(mapping, "version_bound_mapping",
                        lambda *a, **k: b if k.get("root") else original(*a, **k))
    cmd = dict(command="software_zero", confirmed=True, digest=session.digest, session_id=session_id,
               start=list(pos), feedback_time=clock[0], reset_sha256='a' * 64)
    with pytest.raises(ValueError):
        session.handle(cmd)
    session.enabled = True
    for change in [dict(confirmed=False), dict(confirmed=1), dict(digest="other"), dict(feedback_time=2),
                   dict(start=[1]*28), dict(target=[1]*28), dict(reset_sha256='b' * 64)]:
        with pytest.raises(ValueError):
            session.handle({**cmd, **change})
    with monkeypatch.context() as changed:
        changed.setattr(runtime, "load_reset_profile", lambda *args: dict(simulated_profile(28), sha256='b' * 64))
        with pytest.raises(ValueError, match="复位配置已改变"):
            session.handle(cmd)
    confirmed = pos[:]
    confirmed[14], pos[14] = math.radians(179.9), math.radians(180.1)
    with pytest.raises(ValueError, match="整圈换算边界"):
        session.handle(dict(cmd, start=confirmed))
    pos[:] = cmd["start"]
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
    assert ("zero_angles_deg" in events[-1]) is not abort
    if abort:
        assert len(sent) == 35
    else:
        receipt = dict(events[-1], session_id=session_id, source_kind="hardware")
        assert transport.validate_event(json.dumps(receipt), session_id, 28) == receipt
        for change in (dict(zero_angles_deg=[]), dict(zero_angles_deg=[2.]*28), dict(disable_sent=False)):
            with pytest.raises(transport.MotorControlError):
                transport.validate_event(json.dumps(dict(receipt, **change)), session_id, 28)
        assert clock[0] > HOLD_S + 5
        data = [e for e in events if e["type"] == "software_zero"]
        assert data[-1]["phase"] == "hold" and max(map(abs, data[-1]["angles_deg"])) < 1e-6
        packet = dict(data[-1], session_id=session_id, source_kind="hardware")
        assert transport.validate_event(json.dumps(packet), session_id, 28) == packet
        with pytest.raises(transport.MotorControlError):
            transport.validate_event(json.dumps(dict(packet, angles_deg=[])), session_id, 28)


@pytest.mark.parametrize("dof", [24, 28])
def test_sys006_receipt_and_review_are_separate_and_bound(tmp_path, dof):
    from rp1_monitor.factory_store import FactoryStore

    store = FactoryStore(tmp_path / "factory")
    store.set_model_dof("S", dof)
    def row():
        return next(r for r in store.report_rows("S") if r["row_key"] == "SYS-006")
    attempt = dict(sn="S", dof=dof, robot_id="QA-robot", source_kind="ros2",
                   configuration_sha256=reader.HIP_ZERO[dof], reset_sha256="a"*64,
                   session_id=str(uuid4()), stream_id=str(uuid4()), run_id=str(uuid4()),
                   hold_seen=True, angles_deg=[.1]*dof, reason="")
    for change in (dict(angles_deg=[.1]), dict(hold_seen=False), dict(source_kind="simulated")):
        with pytest.raises(ValueError):
            store.save_software_zero(dict(attempt, **change))
    pending = store.save_software_zero(attempt)
    assert not pending["completed"] and row()["verdict"] == "待复核"
    assert "待人工核对" in row()["actual_result"]
    with pytest.raises(ValueError, match="SYS-006"):
        store.set_completed("S", 3, True)
    with pytest.raises(ValueError, match="机型"):
        store.set_model_dof("S", 52 - dof)
    passed = store.confirm_software_zero("S", pending["result_id"], "pass")
    assert row()["verdict"] == "通过" and passed["conclusion_source"] == "human"
    interrupted = store.save_software_zero(dict(attempt, run_id=str(uuid4()), angles_deg=None, reason="关节越界"))
    assert "关节越界" in row()["actual_result"] and row()["verdict"] == "待复核"
    with pytest.raises(ValueError, match="记录已变化"):
        store.confirm_software_zero("S", pending["result_id"], "pass")
    with pytest.raises(ValueError, match="中断"):
        store.confirm_software_zero("S", interrupted["result_id"], "pass")
    with pytest.raises(ValueError, match="中断"):
        store.save_report_edits("S", [dict(row_key="SYS-006", source_token=row()["source_token"],
                                           fields={"verdict": "通过"})])
    with pytest.raises(ValueError, match="SYS-006"):
        store.save_result("S", 3, "pass")
    store.confirm_software_zero("S", interrupted["result_id"], "fail")
    assert row()["verdict"] == "不通过"
    assert len(store.results("S")[2]["history"]) == 4
    store.close()


def test_ssh_bootstrap_is_self_contained():
    import subprocess
    import sys
    source = transport.helper_source().split("raise SystemExit(namespace['main']())")[0]
    assert "def _build_runtime" not in source and "def _publish_receipt" not in source
    assert "def _colcon_evidence" in source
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
    pos[2] = math.radians(-338.13)
    event("metadata", motors=b["motors"], dof=24, position_basis="motor_output_sdk_rad",
          calibration_check_ready=True, configuration_sha256=reader.HIP_ZERO[24],
          reset_reason="缺少 default.yaml")
    event("state", state="enabled")
    event("feedback", enabled=True, positions_rad=pos, torques_nm=[0.]*24, feedback_time=1.)
    assert not dialog.zero_button.isEnabled()
    dialog.site_ready.setChecked(True)
    assert not dialog.zero_button.isEnabled() and '缺少 default.yaml' in dialog.readiness.text()
    dialog.metadata.update(reset_sha256='a' * 64, reset_path="rp1_24dof/configs/default.yaml", reset_reason="")
    dialog.refresh()
    assert dialog.zero_button.isEnabled()
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
    dialog.zero_button.click()
    assert worker.commands.empty()
    def confirm(_, title, body, *args):
        assert 'default.yaml' in body and '同步缓动' in body and '3°/s' in body
        assert '左髋' in body and '-338.13° → +21.87°' in body and '10.9 秒' in body
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", confirm)
    dialog.zero_button.click()
    cmd = worker.commands.get_nowait()
    assert cmd["command"] == "software_zero" and cmd["confirmed"] is True
    assert cmd["start"] == pos
    assert cmd["reset_sha256"] == 'a' * 64 and "kp" not in cmd and "kd" not in cmd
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


def deploy_files(root, monkeypatch, dof, revision):
    digest = revision[dof]
    binding, pos = simulated(dof, digest)
    model = "rp1_24dof" if dof == 24 else "rp1"
    src = root / "src/inference/robots" / model
    install = root / "install/roboparty_inference/share/roboparty_inference/robots" / model
    for directory in (src, install):
        (directory / "configs").mkdir(parents=True)
    robot = {key: binding[key] for key in ("motor_sign", "urdf2motor", "close_chain_motor_idx")}
    gains = dict(kp=[10.0 + i / 16 for i in range(dof)], kd=[.5 + i / 128 for i in range(dof)])
    policy = dict(gains, joint_num=dof, joint_default_angle=[.25] * dof,
                  joint_limits=[-3.14, 3.14] * dof)
    if revision == reader.LEGACY_ZERO:
        robot.update(gains)
    else:
        if revision == reader.RP134_ZERO:
            policy = {"inference_node": {"ros__parameters": policy}}
        for directory in (src, install):
            (directory / "configs/default.yaml").write_text(json.dumps(policy))
    raw = json.dumps(dict(robot=robot)).encode()
    for directory in (src, install):
        (directory / "robot.yaml").write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    binding["source_sha256"][f"src/inference/robots/{model}/robot.yaml"] = sha
    if revision != reader.LEGACY_ZERO:
        monkeypatch.setitem(mapping.HIP_ROBOT if revision == reader.HIP_ZERO else mapping.RP134_ROBOT, dof, sha)
    else:
        monkeypatch.setitem(mapping._profile(dof), "robot_config_sha256", sha)
    return binding, pos, gains, src, install


@pytest.mark.parametrize("dof", [24, 28])
@pytest.mark.parametrize("revision", [reader.HIP_ZERO, reader.RP134_ZERO, reader.LEGACY_ZERO])
def test_deploy_gains_and_cubic_zero(tmp_path, monkeypatch, dof, revision):
    b, pos, gains, src, install = deploy_files(tmp_path, monkeypatch, dof, revision)
    profile = load_reset_profile(tmp_path, b)
    order = list(range(dof)) if revision == reader.LEGACY_ZERO else b["urdf2motor"]
    for key in ("kp", "kd"):
        assert [profile[key][motor] for motor in order] == gains[key]
    torque = [0.] * dof
    # Nonzero offsets on every logical axis, including both closed ankle chains.
    from rp1_monitor.manual_check_plan import builtin_manual_plan
    limits = builtin_manual_plan(dof, revision[dof])["original_ranges_rad"]
    start = [.02 if high > .02 else -.02 for _, high in limits]
    start[0] = .4
    pos = mapping.logical_to_motor(start, b)
    zero = SoftwareZero(b, revision[dof], pos, torque, 0, 0, profile=profile)
    assert zero.duration > 4
    for step in range(201):
        now = RAMP_S + zero.duration * step / 200
        if not step:
            for n in range(20):
                pos, _, _ = zero.step(n / 10, pos, torque)
        pos, kp, kd = zero.step(now, pos, torque)
        logical, _ = mapping.motor_to_logical(pos, torque, b)
        t = step / 200
        assert logical == pytest.approx([v * (1 - t*t*(3-2*t)) for v in start], abs=1e-6)
        assert kp == pytest.approx([v / 2.5 for v in profile["kp"]])
        assert kd == pytest.approx(profile["kd"])
    assert max(map(abs, logical)) < 1e-6
    assert zero.phase == "settle" and zero.holding_since is None


@pytest.mark.parametrize("dof", [24, 28])
def test_zero_profile_uses_deploy_joint_indices_and_rejects_bad_limits(tmp_path, monkeypatch, dof):
    b, pos, _, src, install = deploy_files(tmp_path, monkeypatch, dof, reader.HIP_ZERO)
    path = src / "configs/default.yaml"
    policy = json.loads(path.read_text())
    def change(value):
        for folder in (src, install):
            (folder / "configs/default.yaml").write_text(json.dumps(dict(policy, joint_limits=value)))
    pairs = [[-.6-i/100, .6+i/100] for i in range(dof)]
    change(sum(pairs, []))
    profile = load_reset_profile(tmp_path, b)
    assert profile["limits"] == [pairs[b["deploy_joint_names"].index(name)] for name in b["joint_names"]]
    # Within the model span but outside the narrower, non-uniform Deploy limits.
    pos[2] = .7
    with pytest.raises(ValueError, match="left_hip_yaw_joint.*超出 Deploy"):
        SoftwareZero(b, reader.HIP_ZERO[dof], pos, [0.]*dof, 0, 0, profile=profile)
    for bad in ([], None, [-2, 2]*(dof-1), [0., 0.]*dof, [1, 2]*dof,
                [-2, True]*dof, [-2, 10**400]*dof, [-2, float("nan")]*dof):
        change(bad)
        with pytest.raises(ValueError, match="joint_limits"):
            load_reset_profile(tmp_path, b)


def test_deploy_no_fallback_and_no_stale_profile(tmp_path, monkeypatch):
    b, _, _, src, install = deploy_files(tmp_path, monkeypatch, 24, reader.HIP_ZERO)
    a, bfile = (folder / "configs/default.yaml" for folder in (src, install))
    policy = json.loads(a.read_text())
    original = load_reset_profile(tmp_path, b)
    policy["kp"][13] = 23.75
    a.write_text(json.dumps(policy))
    with pytest.raises(ValueError, match="不一致"):
        load_reset_profile(tmp_path, b)
    bfile.unlink()
    with pytest.raises(ValueError, match="缺少"):
        load_reset_profile(tmp_path, b)
    bfile.symlink_to(a)
    updated = load_reset_profile(tmp_path, b)
    assert updated["sha256"] != original["sha256"] and updated["kp"][6] == 23.75
    for change in (dict(kp=[1]*23), dict(joint_num=28), dict(kd=[True]*24),
                   dict(kp=[float('nan')]*24), dict(kp=[999]*24), dict(kd=None)):
        a.write_text(json.dumps({**policy, **change}))
        with pytest.raises(ValueError):
            load_reset_profile(tmp_path, b)
    a.write_text("kp: [1]\nkp: [1]\n")
    with pytest.raises(ValueError, match="重复键"):
        load_reset_profile(tmp_path, b)
    a.unlink()
    outside = tmp_path / "other-model.yaml"
    outside.write_text(json.dumps(policy))
    a.symlink_to(outside)
    with pytest.raises(ValueError, match="无法核对"):
        load_reset_profile(tmp_path, b)


@pytest.mark.parametrize("dof", [24, 28])
def test_scan_rejects_old_samples_wrong_motor_and_stale_replies(dof):
    from rp1_monitor.desktop_angle_check import ZeroPoseScan
    from rp1_monitor.manual_check_plan import builtin_manual_plan
    b, _ = simulated(dof)
    scan = ZeroPoseScan(builtin_manual_plan(dof, reader.HIP_ZERO[dof]), b, None)
    for i, (stamp, delay, wrong_motor) in enumerate([(100, .1, False), (100, .1, False),
                                                     (101, .7, False), (102, .1, True)]):
        query = scan.next_query(i)
        assert scan.next_query(i) is None
        samples = [dict(b["motors"][n], status="fresh", rx_monotonic_ns=stamp)
                   for n in b["rows"][i]["motor_indices"]]
        if wrong_motor:
            samples[0]["motor_id"] += 1
        assert scan.accept(dict(query, samples=samples, position_rad=0.), i + delay)
    assert scan.rows[0] == (0, 0., "")
    assert len(scan.issues) == 3 and all(angle is None for _, angle, _ in scan.issues)


@pytest.mark.parametrize("dof, interrupt", [(24, None), (28, None), (24, "disconnect"), (28, "timeout")])
def test_sys006_read_only_scan_before_enabling_and_rechecks_live_pose(monkeypatch, tmp_path, dof, interrupt):
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication, QMessageBox
    from rp1_monitor.desktop_manual_check import ManualCalibrationDialog
    app = QApplication.instance() or QApplication([])
    context = dict(robot_id="simulated", source_kind="simulated", configured_dof=dof)
    dialog = ManualCalibrationDialog(lambda: context, lambda: context, directory=tmp_path, zero_only=True)
    dialog.bind_sample(lambda: ("simulated", dof))
    monkeypatch.setattr(dialog, "launch_context", lambda: context)
    worker = SimpleNamespace(commands=queue.Queue(), isRunning=lambda: True, cancel_event=threading.Event())
    worker.stop = worker.cancel_event.set
    dialog.worker, dialog.session_id = worker, str(uuid4())
    b, pos = simulated(dof)
    def event(kind, **fields):
        dialog.on_event(dict(type=kind, session_id=dialog.session_id, **fields))
    def read_all(errors):
        for i, row in enumerate(b["rows"]):
            if i:
                dialog.query_zero_axis()
            cmd = worker.commands.get_nowait()
            assert cmd["command"] == "read_joint_encoders" and cmd["joint"] == row["name"]
            assert not dialog.enable_button.isEnabled() and not dialog.zero_button.isEnabled()
            samples = [dict(b["motors"][n], status="fresh", rx_monotonic_ns=100*i+n+1)
                       for n in row["motor_indices"]]
            angle = errors.get(row["name"], 0.)
            reply = dict(request_id=cmd["request_id"], joint=row["name"], samples=samples,
                         position_rad=None if angle is None else math.radians(angle),
                         error="本次未收到反馈" if angle is None else None)
            event("joint_encoder_positions", **dict(reply, request_id=str(uuid4())))
            assert len(dialog.zero_scan.rows) == i
            event("joint_encoder_positions", **reply)
            event("joint_encoder_positions", **reply)
            assert len(dialog.zero_scan.rows) == i + 1
        assert worker.commands.empty()
    try:
        event("metadata", motors=b["motors"], dof=dof, position_basis="motor_output_sdk_rad",
              calibration_check_ready=True, configuration_sha256=reader.HIP_ZERO[dof],
              encoder_observation_ready=True, reset_limits=[[-3.14, 3.14]]*dof,
              reset_sha256="f"*64, reset_path="configs/default.yaml")
        event("state", state="ready")
        if interrupt:
            cmd = worker.commands.get_nowait()
            assert cmd["command"] == "read_joint_encoders"
            if interrupt == "timeout":
                dialog.query_zero_axis()
                assert worker.cancel_event.is_set() and "预检回执超时" in dialog.error_banner.text()
            else:
                dialog.disconnect_session()
            event("joint_encoder_positions", request_id=cmd["request_id"], joint=cmd["joint"],
                  position_rad=None, samples=[], error="late")
            assert not dialog.zero_scan.rows
            dialog.session_finished()
            dialog.query_zero_axis()
            assert dialog.zero_scan is None and not dialog.scan_timer.isActive()
            assert not dialog.enable_button.isEnabled() and not dialog.zero_button.isEnabled()
            assert worker.commands.empty()
            return
        read_all({"left_shoulder_pitch_joint": 172.82, "right_shoulder_pitch_joint": -172.82,
                  "left_hip_yaw_joint": 21.87, "left_ankle_pitch_joint": None})
        dialog.site_ready.setChecked(True)
        assert dialog.scan_table.rowCount() == dof and len(dialog.zero_scan.issues) == 3
        assert "3 轴" in dialog.readiness.text() and not dialog.enable_button.isEnabled()
        assert sum("方向冲突" in dialog.scan_table.item(i, 4).text() for i in range(3)) == 2
        dialog.scan_button.click()
        assert not dialog.enable_button.isEnabled() and worker.commands.empty()
        dialog.query_zero_axis()
        read_all({})
        assert not dialog.site_ready.isChecked() and not dialog.enable_button.isEnabled()
        dialog.site_ready.setChecked(True)
        assert dialog.enable_button.isEnabled() and worker.commands.empty()
        event("state", state="enabled")
        pos[14] = math.radians(172.82)
        event("feedback", enabled=True, positions_rad=pos, torques_nm=[0.]*dof, feedback_time=1.)
        monkeypatch.setattr(QMessageBox, "question", lambda *a: pytest.fail("should not ask to move"))
        dialog.zero_button.click()
        assert worker.commands.empty() and worker.cancel_event.is_set()
        assert "左肩" in dialog.error_banner.text() and "-187.18°" in dialog.error_banner.text()
    finally:
        dialog.worker = None
        dialog.close()
        dialog.deleteLater()
        app.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)
        app.processEvents()


def test_factory_sample_conflict_and_preflight_only(tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from rp1_monitor.desktop_manual_check import ManualCalibrationDialog
    app = QApplication.instance() or QApplication([])
    context = dict(robot_id="simulated", source_kind="simulated", configured_dof=28)
    dialog = ManualCalibrationDialog(lambda: context, lambda: context, directory=tmp_path)
    sample = ["simulated-sn", 24]
    dialog.bind_sample(lambda: tuple(sample))
    assert dialog.dof.currentData() == 24 and not dialog.dof.isEnabled()
    assert not dialog.connect_button.isEnabled() and "监测配置为 28 轴" in dialog.readiness.text()
    sample[0] = "simulated-other"
    dialog.refresh()
    assert "样品或轴数已改变" in dialog.readiness.text()
    dialog.session_id = str(uuid4())
    complete = dict(type="complete", session_id=dialog.session_id, source_kind="hardware",
                    disable_sent=False, preflight_only=True, hardware_stop_verified=False)
    dialog.on_event(transport.validate_event(json.dumps(complete), dialog.session_id, 24))
    assert "未发送使能" in dialog.status.text() and "失能执行回执" not in dialog.status.text()
    for change in (dict(preflight_only="yes"), dict(disable_sent=True)):
        with pytest.raises(transport.MotorControlError):
            transport.validate_event(json.dumps(dict(complete, **change)), dialog.session_id, 24)
    dialog.on_event(dict(complete, preflight_only=False))
    assert "未收到完整失能执行回执" in dialog.status.text()
    dialog.close()
    dialog.deleteLater()
    from PySide6.QtCore import QEvent
    app.sendPostedEvents(dialog, QEvent.Type.DeferredDelete)
    app.processEvents()
