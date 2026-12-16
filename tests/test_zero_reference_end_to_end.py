import json
from contextlib import closing
from uuid import uuid4

import pytest

import math

from rp1_monitor import calibration_mapping, joint_angle_monitor
from rp1_monitor.postzero_reader import HIP_ZERO, RP134_ZERO
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.postzero import CONFIGURATION_SHA256
from rp1_monitor.postzero_transport import _JointMonitorEvents
from rp1_monitor.zero_reference_check import ZeroReferenceCheck


@pytest.mark.parametrize("dof", [24, 28])
@pytest.mark.parametrize("revision", ["legacy", "RP1.3.4", "hip"])
def test_recheck_from_stream_and_archive_independently(tmp_path, dof, revision):
    sn, robot = "TEST-ZERO", "RP1-TEST-REPLAY"
    session = str(uuid4())
    digest = {"legacy": CONFIGURATION_SHA256, "RP1.3.4": RP134_ZERO, "hip": HIP_ZERO}[revision][dof]
    binding = calibration_mapping._encoder_observation_binding(
        calibration_mapping.version_bound_mapping(dof, configuration_sha256=digest), policy_gains=False
    )
    binding["source_verified"] = True
    events = _JointMonitorEvents(session, dof)

    def event(kind, **fields):
        return events.read(json.dumps({"type": kind, "session_id": session, **fields}).encode())

    event("metadata", dof=dof, joint_names=binding["joint_names"], configuration_sha256=digest)
    check = ZeroReferenceCheck(dof, digest)
    sequence, previous_ankles = 0, {}
    for index in range(dof):
        assert check.report()["current_index"] == index
        check.arm()
        for round_index in range(4):
            sequence += 1
            sweep_start = sequence * 1_000_000_000
            # The first sweep might have started before the operator's confirmation.
            raw = 12.0 if round_index == 0 else 0.0
            samples = {motor: {"angle_deg": raw, "rx_monotonic_ns": sweep_start + (motor + 1) * 30_000_000}
                       for motor in range(dof)}
            degrees, times = joint_angle_monitor._logical_positions(binding, samples, previous_ankles)
            check.feed(event("frame", sequence=sequence, frame_monotonic_ns=sweep_start + 900_000_000,
                             sweep_s=0.9, positions_deg=degrees, rx_monotonic_ns=times,
                             raw_angles_deg=[raw] * dof,
                             raw_rx_monotonic_ns=[sample["rx_monotonic_ns"] for sample in samples.values()],
                             raw_received_at=["2026-11-12T00:00:00.000000001Z"] * dof))

    report = check.report()
    assert report["phase"] == "complete"
    assert all(row["status"] == "passed" and row["sample_count"] == 3 for row in report["results"])
    by_joint = {row["joint"]: row for row in report["results"]}
    knee, wrist = (0.0374, 2.5879) if revision != "legacy" else (0.0723, 2.7881)
    for name, radians in (("left_knee", knee), ("right_knee", -knee),
                          ("left_wrist_roll", wrist), ("right_wrist_roll", -wrist)):
        assert by_joint[name + "_joint"]["logical_reference_deg"] == pytest.approx(math.degrees(radians))
    assert report["limits"]["raw_tolerance_deg"] == 3.0
    assert report["limits"]["max_span_deg"] == 0.5
    assert by_joint["left_shoulder_pitch_joint"]["logical_measured_deg"] == pytest.approx(165.550425)
    assert by_joint["waist_yaw_joint"]["logical_measured_deg"] == pytest.approx(-166.742178)
    assert by_joint["left_ankle_pitch_joint"]["logical_measured_deg"] == pytest.approx(35.001488)
    assert by_joint["left_ankle_pitch_joint"]["raw_angles_deg"] == [0.0, 0.0]
    assert all(sample["raw_angles_deg"] == [0.0, 0.0]
               for sample in by_joint["left_ankle_pitch_joint"]["samples"])

    data = dict(kind="zero_reference_check", sn=sn, robot_id=robot, dof=dof, preview_source="ros2",
                stream_id=str(uuid4()), run_id=str(uuid4()), configuration_sha256=digest,
                saved_at="2026-11-12T00:10:00+00:00", report=report, end_reason="离线测试回放")
    with closing(FactoryStore(tmp_path / "factory")) as store:
        store.save_zero_reference_check(sn, data, robot)
        archived = store.zero_reference_check(sn)
        assert archived["report"] == report
        assert store.calibration_check(sn) is None
        assert store.angle_calibration_check(sn) is None


@pytest.mark.parametrize("dof", [24, 28])
def test_new_manual_plan_keeps_every_endpoint_and_verdict_rule(dof):
    from rp1_monitor.manual_calibration_check import ManualCalibrationCheck, validate_report
    from rp1_monitor.manual_check_plan import builtin_manual_plan, validate_manual_plan

    legacy = builtin_manual_plan(dof)
    modern = builtin_manual_plan(dof, RP134_ZERO[dof])
    assert modern["original_ranges_rad"] == legacy["original_ranges_rad"]
    assert modern["urdf_sha256"] == legacy["urdf_sha256"]
    assert modern["plan_sha256"] != legacy["plan_sha256"]
    changed = set()
    for old, new in zip(legacy["outcomes"], modern["outcomes"], strict=True):
        diff = {k for k in old.keys() | new.keys() if old.get(k) != new.get(k)}
        if diff:
            assert diff == {"zero_pose_deg", "zero_reference_error_deg"}
            changed.add(new["joint"])
    assert changed == {"left_knee_joint", "right_knee_joint", "left_wrist_roll_joint", "right_wrist_roll_joint"}
    for plan in (legacy, modern):
        assert validate_manual_plan(plan, dof) == plan
        report = ManualCalibrationCheck(plan, {}).report()
        assert validate_report(report, dof) == report
