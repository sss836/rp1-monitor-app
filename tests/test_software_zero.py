"""Simulated native zero inspection. No SDK, SSH or CAN."""
import hashlib
import io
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
from rp1_monitor.software_zero import ElbowSupport, SoftwareZero, load_reset_profile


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


@pytest.mark.parametrize("dof,right", [(24, 22), (28, 24)])
def test_simulated_gravity_hold_and_gravity_driven_release(dof, right):
    # Two independent idealized forearms, not a hardware accuracy guarantee.
    b, _ = simulated(dof)
    profile = dict(kp=[12.5]*dof, kd=[.75]*dof)
    arms = [(17, -1), (right, 1)]
    pos, torque = mapping.logical_to_motor([0.]*dof, b), [0.]*dof
    pos[17], pos[right] = -math.pi/2, math.pi/2
    zero = SoftwareZero(b, reader.HIP_ZERO[dof], pos, torque, 0., profile=profile)
    load = [12.5*a/math.cos(a) for a in map(math.radians, (10.82, 10.79))]
    angle, velocity = [math.pi/2]*2, [0.]*2
    peak_speed = 0.
    last_kp = profile["kp"]
    for i in range(1301):
        if i == 950:
            zero.release_requested = True
            peak = zero.tracking_peak.copy()
            before = list(map(math.degrees, mapping.motor_to_logical(pos, torque, b)[0]))
        now = i/50
        previous = zero.elbow_trim_deg[:]
        target, kp, kd = zero.step(now, pos, torque, feedback_times=[now]*dof)
        assert kd == profile["kd"]
        if i <= 200:
            assert not any(zero.elbow_trim_deg)
        if i >= 200:
            assert zero.logical_target[17] == zero.logical_target[right] == 0.
            for k in set(range(dof)) - {17, right}:
                assert target[k] == pytest.approx(pos[k], abs=1e-7) and kp[k] == 12.5
        if 200 <= i < 950:
            assert kp == profile["kp"] and zero.phase == "hold"
            assert zero.review_angles is None
        if i >= 950:
            assert zero.phase == "lowering" and zero.tracking_peak == peak
            assert zero.review_angles == pytest.approx(before, abs=1e-6)
            assert abs(before[17]) <= .5 and abs(before[right]) <= .5
        for j, (m, down) in enumerate(arms):
            trim = zero.elbow_trim_deg[j]
            if i >= 200:
                assert math.degrees(target[m]) == pytest.approx(trim, abs=1e-7)
                assert 0 <= -down * target[m] * 12.5 <= 2.50001
            if i <= 950:
                assert abs(trim - previous[j]) <= .040001
            else:
                assert abs(trim) <= abs(previous[j]) and kp[m] <= last_kp[m]
                assert abs(zero.review_trim_deg[j]) > 10
            if i >= 1250:
                assert target[m] == kp[m] == 0.
            for _ in range(20):
                effort = load[j]*math.cos(angle[j]) - kp[m]*(angle[j]-down*target[m]) - kd[m]*velocity[j]
                velocity[j] += .001 * effort / .06
                angle[j] += .001 * velocity[j]
                if i >= 950:
                    peak_speed = max(peak_speed, abs(velocity[j]))
            pos[m] = down * angle[j]
        last_kp = kp
    assert zero.progress == 1. and peak_speed < math.radians(40)
    assert all(abs(x - math.pi/2) < .01 for x in angle) and max(map(abs, velocity)) < .01


def test_elbow_compensation_rejects_cached_samples_and_limits_effort_without_motion():
    row = dict(joint_index=17, motor_index=17, motor_indices=[17], sign=1)
    e = ElbowSupport(row, -1, 12.5, (-1.6, 1.24))
    for i in range(200):
        e.update(math.radians(-29.15), i/50, .02)
    assert e.level == 0.
    for i in range(200):
        e.update(math.radians(-10.), 4., .02)
    assert e.level == 0.
    for i in range(200):
        e.update(math.radians(-10.), 5. + i/50, .02)
    assert e.status == "blocked" and e.level == pytest.approx(math.radians(4.))
    e.update(math.radians(-11.), 9., .02)
    assert e.status == "blocked" and e.level == pytest.approx(math.radians(4.))
    for i in range(120):
        e.update(math.radians(2.), 9.02 + i/50, .02)
    assert e.level == 0.


@pytest.mark.parametrize("down,sag_deg", [(-1, 10.82), (1, 10.38)])
def test_position_trim_with_simulated_static_friction_and_motion_feedback(down, sag_deg):
    # This simulated joint needs more than 0.25 Nm to break away. The
    # uncorrected position spring initially balances gravity.
    row = dict(joint_index=17, motor_index=17, motor_indices=[17], sign=1)
    e = ElbowSupport(row, down, 12.5, (-1.6, 1.6))
    x, speed = math.radians(sag_deg), 0.
    gravity = 12.5 * x / math.cos(x)
    for i in range(1000):
        e.update(x * down, i/50, .02)
        for _ in range(20):
            effort = gravity*math.cos(x) - 12.5*(x + e.level) - .75*speed
            if not speed and abs(effort) <= .45:
                break
            previous = speed
            speed += .001 * (effort - math.copysign(.15, previous or effort)) / .06
            if previous*speed < 0:
                speed = 0.
            x += .001 * speed
    assert abs(math.degrees(x)) <= .5
    assert e.status == "near_zero"


@pytest.mark.parametrize("down", [-1, 1])
def test_delayed_elbow_feedback_crosses_previous_plateaus_and_holds(down):
    # Synthetic load curves through the two observed points, not a hardware replay.
    row = dict(joint_index=17, motor_index=17, motor_indices=[17], sign=1)
    e = ElbowSupport(row, down, 12.5, (-1.6, 1.6))
    plateau, residual = (4.61, 9.61) if down < 0 else (11.46, 1.92)
    crossed = False
    stable = []
    for i in range(1400):
        command = math.degrees(e.level)
        if down < 0:
            # Stuck at first. Breakaway during the last part of the probe.
            # Then stay still until the command has exceeded the old plateau.
            sag = 10.22 - min(.61, max(0., command - 3.3)) - .95 * max(0., command - 4.9)
        else:
            sag = 10.38 - (10.38 - residual) * min(command / plateau, 1.) - .55 * max(0., command - plateau)
        if abs(command - plateau) < .025:
            assert sag == pytest.approx(residual, abs=.025)
            crossed = True
        e.update(math.radians(down*sag), i/50, .02)
        assert abs(math.degrees(e.level) - command) <= .040001
        if i >= 1300:
            assert abs(sag) <= .5 and e.status == "near_zero"
            stable.append(e.level)
    assert crossed and len(set(stable)) == 1
    assert math.degrees(e.level) > plateau


def test_stalled_command_needs_real_progress_and_never_renews_on_noise():
    row = dict(joint_index=17, motor_index=17, motor_indices=[17], sign=1)
    e = ElbowSupport(row, -1, 12.5, (-1.6, 1.6))
    for i in range(700):
        angle = -10. if i < 200 else -10. + .02 * (-1)**i
        e.update(math.radians(angle), i/50, .02)
        if i >= 200:
            assert e.status == "blocked" and math.degrees(e.level) == pytest.approx(4.)
    # A genuine delayed response renews progress, not a one-frame jump.
    e.update(math.radians(-9.), 14., .02)
    assert math.degrees(e.level) == pytest.approx(4.)
    for i in range(701, 750):
        e.update(math.radians(-9.), i/50, .02)
    assert math.degrees(e.level) > 4.
    for i in range(750, 1250):
        e.update(math.radians(-9.), i/50, .02)
    assert e.status == "blocked" and math.degrees(e.level) == pytest.approx(6.)


def test_deploy_hold_tolerance_and_repeated_overshoot():
    row = dict(joint_index=17, motor_index=17, motor_indices=[17], sign=1)
    e = ElbowSupport(row, -1, 12.5, (-1.6, 1.6))
    for i in range(101):
        e.update(math.radians(-.5 if i < 50 else .5), i/50, .02)
        assert e.level == 0.
    for i in range(101, 300):
        e.update(math.radians(-1. if (i//50) % 2 == 0 else 1.), i/50, .02)
    assert e.status == "oscillating"
    frozen = e.level
    for i in range(300, 401):
        e.update(math.radians(-1.), i/50, .02)
    assert e.level == frozen


@pytest.mark.parametrize("dof", [24, 28])
def test_feedback_can_drive_beyond_old_caps_including_paired_ankle(dof):
    b, _ = simulated(dof)
    zero_pose = [0.]*dof
    indices = [0, 4, 14, 17, b["joint_names"].index("right_elbow_joint")]
    residuals = [2.8, -2.8, 5.5, -14., 14.]
    q = zero_pose[:]
    for j, angle in zip(indices, residuals, strict=True):
        q[j] = math.radians(angle)
    pos = mapping.logical_to_motor(q, b)
    zero = SoftwareZero(b, reader.HIP_ZERO[dof], pos, zero_pose, 0.,
                        profile=dict(kp=[12.5]*dof, kd=[.75]*dof))
    for i in range(1201):
        t = i/50
        target, _, _ = zero.step(t, pos, zero_pose, feedback_times=[t]*dof)
        if i >= 200:
            # A compliant response to the physical motor targets.
            logical, _ = mapping.motor_to_logical(target, zero_pose, b)
            for j, angle in zip(indices, residuals, strict=True):
                q[j] = math.radians(angle) + .7 * logical[j]
            pos = mapping.logical_to_motor(q, b)
    trims = zero.joint_trim_deg
    assert all(abs(trims[j]) > old for j, old in zip(indices, (3, 3, 6, 14, 14), strict=True))
    assert max(map(abs, q)) <= math.radians(.5)
    assert zero.feedback_target == zero_pose
    zero.release_requested = True
    zero.step(24.02, pos, zero_pose, feedback_times=[24.02]*dof)
    event = dict(type="state", state="disabled", zero_angles_deg=zero.review_angles,
                 elbow_trim_deg=zero.review_trim_deg, joint_trim_deg=zero.review_joint_trim_deg,
                 elbow_release_complete=True, disable_sent=True, hardware_stop_verified=False,
                 session_id=str(uuid4()), source_kind="hardware")
    assert transport.validate_event(json.dumps(event), event["session_id"], dof) == event


def test_elbow_trim_respects_deploy_limit_and_is_independent():
    b, _ = simulated(28)
    profile = dict(kp=[12.5]*28, kd=[.75]*28, limits=[[-3.14, 3.14] for _ in range(28)])
    profile["limits"][17][1] = math.radians(.75)
    zero = SoftwareZero(b, reader.HIP_ZERO[28], [0.]*28, [0.]*28, 0., profile=profile)
    for i in range(500):
        pos = [0.]*28
        if i >= 200:
            pos[17] = math.radians(-10.)
        target, _, _ = zero.step(i/50, pos, [0.]*28, feedback_times=[i/50]*28)
    assert zero.elbow_trim_deg == [.75, 0.] and zero.elbows[0].status == "limit"
    assert target[17] == pytest.approx(math.radians(.75)) and target[24] == 0.
    assert zero.feedback_target[17] == 0. and zero.actual[17] == pytest.approx(math.radians(-10.))


@pytest.mark.parametrize("dof", [24, 28])
def test_all_axes_close_loop_on_simulated_motor_positions(dof):
    """Synthetic steady loads and lag on the physical motors, including both ankle pairs."""
    b, _ = simulated(dof)
    base = mapping.logical_to_motor([0.]*dof, b)
    offsets, gains = [], [0.]*dof
    for row in b["rows"]:
        name = row["name"]
        gain, bias = 120., .8
        if "ankle" in name:
            gain, bias = 25., .95
        elif "elbow" in name:
            gain, bias = 12.5, 13.4 if name.startswith("right") else -13.
        elif "shoulder_pitch" in name:
            gain, bias = 35., -4.3 if name.startswith("right") else 4.6
        elif "wrist" in name or "shoulder" in name:
            gain, bias = 12.5, 1.6
        if "elbow" not in name and "shoulder_pitch" not in name and row["joint_index"] % 2:
            bias = -bias
        gains[row["motor_index"]] = gain
        offsets.append(math.radians(bias))
    pos = mapping.logical_to_motor(offsets, b)
    load = [p-z for p, z in zip(pos, base, strict=True)]
    zero = SoftwareZero(b, reader.HIP_ZERO[dof], pos, [0.]*dof, 0.,
                        profile=dict(kp=gains, kd=[.75]*dof))
    for i in range(951):
        now = i / 50
        previous = zero.target[:]
        target, kp, _ = zero.step(now, pos, [0.]*dof, feedback_times=[now]*dof)
        if i <= 200:
            assert not any(zero.joint_trim_deg)
        if i >= 200:
            assert kp == gains and zero.logical_target == [0.]*dof
            if i > 200:
                for m in range(dof):
                    assert abs((target[m]-previous[m])*kp[m]) <= .5/50 + 1e-8
                    assert abs((target[m]-base[m])*kp[m]) <= 3.000001
            if i == 200:
                assert min(map(abs, zero.actual)) > math.radians(.5)
        if i >= 850:
            # Inspect the actual simulated encoders, independently of the controller's UI fields.
            q, _ = mapping.motor_to_logical(pos, [0.]*dof, b)
            assert max(map(abs, q)) < math.radians(.5)
            assert zero.actual == pytest.approx(q, abs=1e-7)
        if i >= 200:
            pos = [p + .25*(t+bias-p) for p, t, bias in zip(pos, target, load, strict=True)]
    assert all(x*t < 0 for x, t in zip(offsets, zero.joint_trim_deg, strict=True))
    prior = zero.joint_trim_deg[:]
    zero.release_requested = True
    for i in range(951, 1210):
        zero.step(i/50, pos, [0.]*dof, feedback_times=[i/50]*dof)
    assert zero.review_joint_trim_deg == prior
    assert max(map(abs, zero.review_angles)) <= .5
    for j, support in enumerate(zero.supports):
        if support.elbow:
            assert abs(zero.joint_trim_deg[j]) < abs(prior[j])
        else:
            assert zero.joint_trim_deg[j] == prior[j]


def test_shoulder_uses_physical_gain_and_stays_within_deploy_limit():
    b, _ = simulated(28)
    pose = [0.]*28
    pose[14] = math.radians(4.5)
    pose[0] = math.radians(-1.)
    pos = mapping.logical_to_motor(pose, b)
    profile = simulated_profile(28)
    profile["kp"][b["rows"][0]["motor_index"]] = 120.
    profile["limits"] = [[-3.14, 3.14] for _ in range(28)]
    profile["limits"][14][0] = math.radians(-.6)
    zero = SoftwareZero(b, reader.HIP_ZERO[28], pos, [0.]*28, 0., profile=profile)
    for i in range(400):
        zero.step(i/50, pos, [0.]*28, feedback_times=[i/50]*28)
    assert zero.supports[14].status == "limit" and zero.joint_trim_deg[14] == -.6
    assert zero.supports[0].status == "blocked"
    assert zero.joint_trim_deg[0] == pytest.approx(math.degrees(.5/120.))


def test_non_elbow_stall_feedback_age_pair_sync_and_backoff():
    b, _ = simulated(28)
    pose = [0.]*28
    pose[14], pose[4], pose[5] = map(math.radians, [4., .8, -.8])
    pos = mapping.logical_to_motor(pose, b)
    zero = SoftwareZero(b, reader.HIP_ZERO[28], pos, [0.]*28, 0., profile=simulated_profile(28))
    a, c = b["rows"][4]["motor_indices"]
    for i in range(501):
        now = i/50
        stamps = [now]*28
        stamps[a] -= .08
        zero.step(now, pos, [0.]*28, feedback_times=stamps)
    assert zero.joint_trim_deg[4:6] == [0., 0.]
    assert zero.joint_trim_deg[14] == -1. and zero.supports[14].status == "blocked"
    for i in range(501, 550):
        zero.step(i/50, pos, [0.]*28, feedback_times=[i/50]*28)
    assert zero.joint_trim_deg[4] < 0 < zero.joint_trim_deg[5]
    pair = zero.joint_trim_deg[4:6]
    stamps = [11.]*28
    stamps[c] = 549/50
    zero.step(11., pos, [0.]*28, feedback_times=stamps)
    assert zero.joint_trim_deg[4:6] == pair
    pose[14] = math.radians(-1.)
    pos = mapping.logical_to_motor(pose, b)
    for i in range(551, 631):
        zero.step(i/50, pos, [0.]*28, feedback_times=[i/50]*28)
        if i == 575:
            assert -1. < zero.joint_trim_deg[14] < 0.
    assert zero.joint_trim_deg[14] > 0.
    for bad in [12., 14., math.nan]:
        stamps = [12.62]*28
        stamps[a] = bad
        with pytest.raises(ValueError, match="反馈时间"):
            zero.step(12.62, pos, [0.]*28, feedback_times=stamps)


@pytest.mark.parametrize("dof", [24, 28])
def test_reset_uses_measured_pose_and_deploy_gains_from_first_frame(dof):
    b, pos = simulated(dof)
    profile = simulated_profile(dof)
    zero = SoftwareZero(b, reader.HIP_ZERO[dof], pos, [0.]*dof, 0., profile=profile)
    target, kp, kd = zero.step(.02, pos, [0.]*dof)
    assert target == pytest.approx(pos, abs=1e-7)
    assert kp == [10.] * dof and kd == [1.] * dof
    assert zero.progress == 0.


@pytest.mark.parametrize("dof", [24, 28])
def test_deploy_reset_tracks_without_five_degree_stop_or_pause(dof):
    b, _ = simulated(dof)
    row = next(r for r in b["rows"] if r["name"] == "left_shoulder_pitch_joint")
    j, m = row["joint_index"], row["motor_index"]
    initial = [0.]*dof
    initial[j] = math.radians(20.)
    torque = [0.]*dof
    pos = mapping.logical_to_motor(initial, b)
    zero = SoftwareZero(b, reader.HIP_ZERO[dof], pos, torque, 0., profile=simulated_profile(dof))
    # A simulated temporary lag over 5 degrees must not freeze or restart the
    # whole-body phase. Feedback subsequently recovers before the endpoint.
    for i in range(201):
        previous = pos
        measured = pos.copy()
        lag = max(0, 1 - abs(i - 100)/80) * 6.5
        measured[m] += math.radians(lag)
        pos, _, _ = zero.step(i*.02, measured, torque)
        t = i / 200
        assert zero.progress == pytest.approx(t)
        assert zero.feedback_target[j] == pytest.approx(previous[m])
        assert math.degrees(pos[m]) == pytest.approx(20.*(1-t*t*(3-2*t)), abs=1e-6)
    assert zero.phase == "hold" and zero.holding_since == 4
    assert zero.tracking_peak["joint_index"] == j
    assert zero.tracking_peak["actual_deg"] - zero.tracking_peak["target_deg"] == pytest.approx(6.5)


@pytest.mark.parametrize("dof", [24, 28])
def test_large_elbow_offset_is_recorded_and_does_not_gate_hold(dof):
    b, _ = simulated(dof)
    initial = [0.]*dof
    j = b["joint_names"].index("left_elbow_joint")
    m = b["rows"][j]["motor_index"]
    initial[j] = math.radians(-90)
    torque = [0.]*dof
    pos = mapping.logical_to_motor(initial, b)
    profile = simulated_profile(dof)
    profile["kp"][m], profile["kd"][m] = 12.5, .75
    zero = SoftwareZero(b, reader.HIP_ZERO[dof], pos, torque, 0., profile=profile)
    for i in range(701):
        target, kp, kd = zero.step(i/50, pos, torque)
        assert kp[m] == (5. if i < 200 else 12.5) and kd[m] == .75
        assert zero.phase == ("approach" if i < 200 else "hold")
        if i == 100:
            assert math.degrees(target[m]) == pytest.approx(-45.)
        if i >= 200:
            assert target[m] == 0.
        pos = list(target)
        pos[m] = min(pos[m], math.radians(-29.15))
    assert zero.progress == 1 and zero.holding_since == 4
    assert math.degrees(zero.actual[j]) == pytest.approx(-29.15)
    assert zero.tracking_peak == pytest.approx(dict(joint_index=j, actual_deg=-29.15, target_deg=0.))


@pytest.mark.parametrize("dof", [24, 28])
@pytest.mark.parametrize("digests", [reader.HIP_ZERO, reader.RP134_ZERO, reader.LEGACY_ZERO])
def test_software_zero_retains_model_limits_during_hold(dof, digests):
    digest = digests[dof]
    b, pos = simulated(dof, digest)
    torque = [0.] * dof
    zero = SoftwareZero(b, digest, pos, torque, 0, profile=simulated_profile(dof))
    first, kp, kd = zero.step(0, pos, torque)
    assert first == pytest.approx(pos, abs=1e-6) and kp == [10.] * dof and kd == [1.] * dof
    phases = set()
    for i in range(1, 161):
        pos, kp, kd = zero.step(i * .1, pos, torque)
        angles, _ = mapping.motor_to_logical(pos, torque, b)
        assert kp == [10. if i < 40 else 25.] * dof and kd == [1.] * dof
        phases.add(zero.phase)
    assert phases == {"approach", "hold"}
    assert max(map(abs, angles)) < 1e-6
    assert abs(pos[4]) > .001 and abs(pos[5]) > .001
    assert pos[2] == pos[9] == 0 and b["motors"][2]["software_offset_rad"] != 0
    assert len(kp) == len(kd) == dof and min(kp) > 0 and min(kd) > 0
    assert zero.holding_since == zero.duration == 4
    angles[b["joint_names"].index("left_knee_joint")] = math.radians(5)
    with pytest.raises(ValueError, match="目视保持时.*left_knee_joint.*超出模型范围"):
        zero.step(16.1, mapping.logical_to_motor(angles, b), torque)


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
    zero = SoftwareZero(b, reader.HIP_ZERO[dof], pos, torque, 0, profile=simulated_profile(dof))
    assert zero.start[b["joint_names"].index("left_hip_yaw_joint")] == pytest.approx(math.radians(21.87))
    assert zero.start[b["joint_names"].index("right_hip_yaw_joint")] == pytest.approx(math.radians(-21.87))
    assert zero.start[b["joint_names"].index("waist_yaw_joint")] == pytest.approx(math.radians(1.))
    assert zero.duration == 4
    for step in range(500):
        prev = pos
        pos, _, _ = zero.step(step/10, prev, torque)
        if not step:
            assert pos == pytest.approx(original, abs=1e-6)
        if step == 20:
            assert math.degrees(pos[2]) == pytest.approx(-360 + 21.87/2)
        if step >= 40:
            assert zero.phase == "hold"
    assert zero.phase == "hold" and zero.last - zero.holding_since > 30
    assert zero.actual == pytest.approx([0.]*dof, abs=1e-6)
    assert pos[2] == pytest.approx(-math.tau) and pos[9] == pytest.approx(math.tau)
    assert pos[6] == pytest.approx(math.tau) and pos[4] == pytest.approx(original[4])


def test_deploy_turns_never_mask_limits_or_feedback_discontinuity():
    b, pos = simulated(28)
    torque = [0.]*28
    def start():
        return SoftwareZero(b, reader.HIP_ZERO[28], pos, torque, 0, profile=simulated_profile(28))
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
            SoftwareZero(old, revision[28], pos, torque, 0, profile=simulated_profile(28))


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
        SoftwareZero(b, digest, pos, [0.]*dof, 0, profile=dict(simulated_profile(dof), limits=limits))
    message = str(exc.value)
    assert "共 2 轴异常" in message and "left_shoulder_pitch_joint" in message and "right_shoulder_pitch_joint" in message
    assert "-187.18°" in message and "+187.18°" in message and "hip_yaw" not in message


def test_limit_error_identifies_stage_joint_feedback_and_range():
    b, pos = simulated(28)
    digest, torque = reader.HIP_ZERO[28], [0.]*28
    zero = SoftwareZero(b, digest, pos, torque, 0, profile=simulated_profile(28))
    actual = zero.start[:]
    actual[b["joint_names"].index("left_knee_joint")] = math.radians(5)
    outside = mapping.logical_to_motor(actual, b)
    with pytest.raises(ValueError) as exc:
        SoftwareZero(b, digest, outside, torque, 0, profile=simulated_profile(28))
    assert "归零前 left_knee_joint 实测 +5.00°" in str(exc.value)
    assert "-162.15° 至 +3.44°，已中止全身归零" in str(exc.value)
    with pytest.raises(ValueError, match="回位中 left_knee_joint"):
        zero.step(.01, outside, torque)


def test_cycle_and_start_pose_guards_and_unverified_mapping():
    b, pos = simulated(24)
    digest = reader.HIP_ZERO[24]
    torque = [0.] * 24
    with pytest.raises(ValueError):
        SoftwareZero(dict(b, source_verified=False), digest, pos, torque, 0, profile=simulated_profile(24))
    with pytest.raises(ValueError):
        SoftwareZero(b, reader.RP134_ZERO[24], pos, torque, 0, profile=simulated_profile(24))
    zero = SoftwareZero(b, digest, pos, torque, 0, profile=simulated_profile(24))
    with pytest.raises(ValueError, match="周期"):
        zero.step(.2, pos, torque)
    assert zero.holding_since is None
    zero = SoftwareZero(b, digest, pos, torque, 0, profile=simulated_profile(24))
    with pytest.raises(ValueError, match="偏差"):
        zero.step(.1, [pos[0]+.15, *pos[1:]], torque)


@pytest.mark.parametrize("interrupt", [False, True])
def test_deploy_endpoint_writes_and_disable_between_frames(interrupt):
    b, _ = simulated(28)
    torque, gains = [0.] * 28, simulated_profile(28)
    q = [0.] * 28
    q[17] = math.radians(-29.15)
    actual = mapping.logical_to_motor(q, b)
    clock, sent, events = [0.], [], []
    control = runtime.InputPump(None, str(uuid4()))
    def command(target, *, kp, kd):
        sent.append((clock[0], target[17], kp[17], kd[17]))
        if interrupt and len(sent) == 201:
            control.disable_requested.set()
    driver = SimpleNamespace(feedback=SimpleNamespace(snapshot=lambda: (actual, torque)),
                             command=command, disable=lambda: True, close=lambda: None)
    session = runtime.ControlSession(b["motors"], 28, control, events.append, driver=driver, clock=lambda: clock[0])
    session.enabled = True
    session.zero = SoftwareZero(b, reader.HIP_ZERO[28], actual, torque, 0., profile=gains)
    for i in range(201):
        clock[0] = i / 50
        session.tick()
    assert sent[200] == (4., 0., 10., 1.)
    assert all(frame[2:] == (10., 1.) for frame in sent[:201])
    if interrupt:
        assert len(sent) == 201 and not session.enabled and session.disable_sent
        assert events[-1]["state"] == "disabled" and "zero_angles_deg" not in events[-1]
        return
    assert sent[201] == (4., 0., 25., 1.)
    for i in range(201, 221):
        clock[0] = i / 50
        session.tick()
    assert all(frame[1:] == (0., 25., 1.) for frame in sent[201:])
    for event in events:
        packet = dict(event, session_id=control.session_id, source_kind="hardware")
        transport.validate_event(json.dumps(packet), control.session_id, 28)
    assert events[-1]["phase"] == "hold" and events[-1]["angles_deg"][17] == pytest.approx(-29.15)


@pytest.mark.parametrize("end", ["early", "manual", "generic", "during_send", "drift", "outside", "lost_feedback",
                                  "no_receipt", "abort_lowering"])
def test_session_requires_confirmation_and_disables(monkeypatch, end):
    b, pos = simulated(28)
    clock, events, sent = [5.], [], []
    session_id = str(uuid4())
    control = runtime.InputPump(None, session_id)
    def command(target, **kwargs):
        pos[:] = target
        sent.append(list(target))
    driver = SimpleNamespace(feedback=SimpleNamespace(snapshot=lambda: (list(pos), [0.]*28)),
                             command=command, disable=lambda: end != "no_receipt", close=lambda: None)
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
    release = dict(command="lower_elbows", session_id=session_id)
    with pytest.raises(ValueError, match="保持期间"):
        session.handle(release)
    with pytest.raises(ValueError):
        session.handle(cmd)
    cycles = 35 if end == "early" else 600
    for i in range(cycles):
        clock[0] += .1
        session.tick()
        assert session.enabled and len(sent) == i + 1 + int(session.holding_zero)
    assert session.holding_zero is (end != "early")
    if session.holding_zero:
        assert clock[0] - session.zero.holding_since > 30
        assert sent[-1] == sent[-300]
    if end in ("early", "generic", "during_send"):
        control.commands.put({"command": "enable"})
    else:
        if end == "drift":
            pos[17] = math.radians(-29.15)
        session.handle(release)
        with pytest.raises(ValueError, match="保持期间"):
            session.handle(release)
        session.tick()
        assert session.lowering_elbows and session.enabled and not session.disable_sent
    count = len(sent)
    if end == "during_send":
        snapshot = driver.feedback.snapshot
        def interrupt_snapshot():
            control.disable_requested.set()
            return snapshot()
        driver.feedback.snapshot = interrupt_snapshot
    elif end in ("early", "generic", "abort_lowering"):
        control.disable_requested.set()
    if end == "outside":
        angles = [0.]*28
        angles[b["joint_names"].index("left_knee_joint")] = math.radians(5.)
        pos[:] = mapping.logical_to_motor(angles, b)
        with pytest.raises(ValueError, match="双肘缓降时.*left_knee_joint.*超出模型范围"):
            session.tick()
        session.disable()  # run_session finally
    elif end == "lost_feedback":
        def missing():
            raise runtime.FeedbackUnavailable("反馈丢失", "missing")
        driver.feedback.snapshot = missing
        with pytest.raises(runtime.FeedbackUnavailable):
            session.tick()
        session.disable()
    elif end in ("drift", "manual", "no_receipt"):
        for i in range(1, 72):
            clock[0] += .1
            session.tick()
            if not session.enabled:
                break
            assert session.lowering_elbows and i <= 70
        assert 70 <= i <= 71 and len(sent) == count + i - 1
        count = len(sent)
        if end == "drift":
            assert events[-1]["zero_angles_deg"][17] == pytest.approx(-29.15)
    else:
        session.tick()
    assert len(sent) == count and control.commands.empty()
    assert session.disable_sent is (end != "no_receipt")
    assert not session.enabled and session.zero is None and events[-1]["state"] == "disabled"
    assert ("zero_angles_deg" in events[-1]) is (end in ("manual", "drift"))
    if end == "manual":
        receipt = dict(events[-1], session_id=session_id, source_kind="hardware")
        assert transport.validate_event(json.dumps(receipt), session_id, 28) == receipt
        for change in (dict(zero_angles_deg=[]), dict(zero_angles_deg=[361.]*28), dict(disable_sent=False),
                       dict(joint_trim_deg=[0.]*27), dict(joint_trim_deg=[.1]*28),
                       dict(elbow_release_complete=False), dict(elbow_trim_deg=[0., 1.])):
            with pytest.raises(transport.MotorControlError):
                transport.validate_event(json.dumps(dict(receipt, **change)), session_id, 28)
        data = [e for e in events if e["type"] == "software_zero"]
        assert all("remaining_s" not in e for e in data)
        assert data[-1]["phase"] == "lowering"
        lowering = dict(data[-1], session_id=session_id, source_kind="hardware")
        assert transport.validate_event(json.dumps(lowering), session_id, 28) == lowering
        data = [e for e in data if e["phase"] == "hold"]
        assert data[-1]["phase"] == "hold" and max(map(abs, data[-1]["angles_deg"])) < 1e-6
        packet = dict(data[-1], session_id=session_id, source_kind="hardware")
        assert transport.validate_event(json.dumps(packet), session_id, 28) == packet
        for change in [dict(angles_deg=[]), dict(angles_deg=[float('nan')]*28), dict(progress=.9),
                       dict(joint_trim_deg=[0.]*27), dict(joint_trim_deg=[200.]+[0.]*27),
                       dict(joint_status=["unknown"]*28), dict(joint_status=[]),
                       dict(targets_deg=[]), dict(targets_deg=[1.]*28),
                       dict(elbow_trim_deg=[12.1, 0]), dict(elbow_trim_deg=[0, 1.]), dict(elbow_trim_deg=[0]),
                       dict(tracking_peak=None), dict(tracking_peak=dict(packet["tracking_peak"], joint_index=28))]:
            with pytest.raises(transport.MotorControlError):
                transport.validate_event(json.dumps(dict(packet, **change)), session_id, 28)


@pytest.mark.parametrize("phase", ["approach", "hold", "lowering"])
def test_simulated_ssh_hour_limit_and_manual_disable_wire_format(monkeypatch, tmp_path, phase):
    import paramiko

    session_id = str(uuid4())
    binding, _ = simulated(24)
    def frame(**fields):
        return (json.dumps(dict(fields, session_id=session_id, source_kind="hardware")) + "\n").encode()
    frames = iter([
        frame(type="metadata", dof=24, position_basis="motor_output_sdk_rad",
              configuration_sha256=reader.HIP_ZERO[24], motors=binding["motors"]),
        frame(type="software_zero", phase=phase, progress=1. if phase == "hold" else .5, elbow_trim_deg=[0., 0.], elbow_status=["settling"]*2,
              joint_trim_deg=[0.]*24, joint_status=["settling"]*24,
              angles_deg=[.2]*24, targets_deg=[0.]*24, tracking_peak=dict(joint_index=0, target_deg=0., actual_deg=.2)),
        frame(type="complete", disable_sent=True, hardware_stop_verified=False),
    ])
    times = iter([0., 1., 3609.9, 3610.1])
    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=lambda: next(times), sleep=lambda _: None))
    monkeypatch.setattr(transport, "build_remote_command", lambda *_: "simulated")
    output = io.StringIO()
    def noop(*args, **kwargs):
        pass
    channel = SimpleNamespace(recv_ready=lambda: True, recv_stderr_ready=lambda: False, recv=lambda _: next(frames),
                              exit_status_ready=lambda: False, close=noop, shutdown_write=noop)
    client = SimpleNamespace(load_host_keys=noop, set_missing_host_key_policy=noop, connect=noop, close=noop,
                             exec_command=lambda *a, **kw: (output, SimpleNamespace(channel=channel), None))
    monkeypatch.setattr(paramiko, "SSHClient", lambda: client)
    keys = tmp_path / "known_hosts"
    keys.touch()
    commands = queue.Queue()
    def receive(event):
        if event.get("phase") == "hold":
            commands.put(dict(command="lower_elbows"))
    args = (dict(target="robo@192.0.2.1", connected=True, known_hosts=str(keys)), "simulated",
            24, session_id, receive, commands, threading.Event())
    if phase == "approach":
        with pytest.raises(transport.MotorControlError, match="1小时"):
            transport.run_motor_session(*args)
    else:
        assert transport.run_motor_session(*args)["disable_sent"]
    pump = runtime.InputPump(io.BytesIO(output.getvalue().encode()), session_id)
    pump._read()
    if phase == "hold":
        assert pump.commands.get_nowait() == dict(command="lower_elbows", session_id=session_id)
    assert not pump.error and pump.commands.empty() and not pump.disable_requested.is_set()
    with pytest.raises(runtime.StopRequested, match="SSH输入已关闭"):
        pump.check()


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
                   hold_seen=True, manual_disable_requested=True, release_seen=True, elbow_release_complete=True,
                   angles_deg=[-.5, .5] + [.1]*(dof-2), elbow_trim_deg=[9., -8.], reason="")
    for change in (dict(angles_deg=[.1]), dict(angles_deg=[float("inf")]*dof), dict(hold_seen=False), dict(source_kind="simulated"),
                   dict(manual_disable_requested=False), dict(cancelled=True), dict(release_seen=False),
                   dict(elbow_release_complete=False), dict(elbow_trim_deg=[0., 1.]), dict(elbow_trim_deg=[200., 0.])):
        with pytest.raises(ValueError):
            store.save_software_zero(dict(attempt, **change))
    peak = dict(joint_index=0, target_deg=19., actual_deg=25.5)
    with pytest.raises(ValueError, match="峰值"):
        store.save_software_zero(dict(attempt, tracking_peak=dict(peak, actual_deg=float("nan"))))
    pending = store.save_software_zero(dict(attempt, tracking_peak=peak))
    assert pending["software_zero"]["manual_disable_requested"] is True
    assert pending["software_zero"]["tracking_peak"] == peak
    assert pending["software_zero"]["elbow_trim_deg"] == [9., -8.]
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
    # Preserve unrounded readings even when the operator accepts the visual check.
    for axis, value in ((0, .50001), (dof-1, -.50001)):
        angles = [0.] * dof
        angles[axis] = value
        saved = store.save_software_zero(dict(attempt, run_id=str(uuid4()), angles_deg=angles))
        assert row()["verdict"] == "待复核" and str(value) in row()["actual_result"]
        assert "仅供参考" in row()["criterion"]
        reviewed = store.confirm_software_zero("S", saved["result_id"], "pass")
        assert reviewed["software_zero"] == saved["software_zero"]
        assert row()["verdict"] == "通过" and str(value) in row()["actual_result"]
        assert "不能判通过" not in row()["actual_result"]
        store.save_report_edits("S", [dict(row_key="SYS-006", source_token=row()["source_token"],
                                           fields={"verdict": "不通过"}, reason="测试改判")])
        assert row()["verdict"] == "不通过"
    store.close()


@pytest.mark.parametrize("via_upload", [False, True])
def test_software_zero_summary_confirms_only_the_reviewed_attempt_atomically(tmp_path, via_upload):
    from contextlib import closing

    from rp1_monitor.factory_preview import preview_result_csv
    from rp1_monitor.factory_store import FactoryStore

    with closing(FactoryStore(tmp_path / "records")) as store:
        store.set_model_dof("S", 28)
        store.save_report_edits("", [], "PC-01")
        pending = store.save_software_zero(dict(
            sn="S", dof=28, robot_id="QA-robot", source_kind="ros2",
            configuration_sha256=reader.HIP_ZERO[28], reset_sha256="a"*64,
            session_id=str(uuid4()), stream_id=str(uuid4()), run_id=str(uuid4()),
            hold_seen=True, manual_disable_requested=True, release_seen=True, elbow_release_complete=True,
            angles_deg=[1.2, -.83, -3.23, 3.41] + [0.]*24, elbow_trim_deg=[0., 0.], reason=""))
        row = next(r for r in store.report_rows("S") if r["row_key"] == "SYS-006")
        assert row["verdict"] == "待复核" and "4/28" in row["actual_result"]
        draft = dict(row_key="SYS-006", source_token=row["source_token"], edit_token=row["edit_token"],
                     fields={"verdict": "通过"})
        with pytest.raises(ValueError, match="未知或重复"):
            store.save_report_edits("S", [draft, draft], "PC-01")
        assert store.results("S")[2]["latest"] == pending
        if via_upload:
            preview = preview_result_csv(store.export_result_summary("S", tmp_path))
            path = store.export_result_summary("S", tmp_path, expected_sha256=preview["sha256"],
                                               reviews={row["record_id"]: "通过"}, reviewer="周敏")
        else:
            store.save_report_edits("S", [draft], "PC-01")
            path = store.export_result_summary("S", tmp_path)
        final = next(r for r in preview_result_csv(path)["rows"] if r["case_code"] == "SYS-006")
        assert final["verdict"] == "通过" and "4/28" in final["actual_result"]
        assert "待人工核对" not in final["actual_result"] and "+3.41°" in final["actual_result"]
        history = store.results("S")[2]["history"]
        assert [r["status"] for r in history] == ["incomplete", "pass"]
        assert history[1]["software_zero"] == pending["software_zero"]
        with pytest.raises(ValueError, match="变化"):
            store.save_report_edits("S", [draft], "PC-01")
        assert len(store.results("S")[2]["history"]) == 2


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
        assert 'default.yaml' in body and '恢复完整 Kp' in body and '3°/s' not in body
        assert '左髋' in body and '-338.13° → +21.87°' in body and '4 秒' in body
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", confirm)
    dialog.zero_button.click()
    cmd = worker.commands.get_nowait()
    assert cmd["command"] == "software_zero" and cmd["confirmed"] is True
    assert cmd["start"] == pos
    assert cmd["reset_sha256"] == 'a' * 64 and "kp" not in cmd and "kd" not in cmd
    assert not dialog.zero_button.isEnabled()
    event("state", state="zeroing")
    event("software_zero", phase="approach", angles_deg=[19.8]*24, targets_deg=[20.]*24, elbow_trim_deg=[0., 0.], elbow_status=["settling"]*2,
          joint_trim_deg=[0.]*24, joint_status=["settling"]*24,
          tracking_peak=dict(joint_index=0, target_deg=20., actual_deg=19.8), progress=.1)
    assert [dialog.zero_table.item(0, i).text() for i in range(1, 6)] == ["+20.00", "+20.00", "+19.80", "0.20", "19.80"]
    assert "跟踪偏差 0.20°" in dialog.status.text()
    event("software_zero", phase="hold", angles_deg=[.2]*24, progress=1., elbow_trim_deg=[.1, -.1], elbow_status=["adjusting"]*2,
          joint_trim_deg=[-.75]+[0.]*16+[.1]+[0.]*4+[-.1, 0.], joint_status=["adjusting"]*24,
          targets_deg=[0.]*24, tracking_peak=dict(joint_index=0, target_deg=20., actual_deg=19.8))
    assert dialog.zero_table.rowCount() == 24 and '目视' in dialog.status.text()
    assert [dialog.zero_table.item(0, i).text() for i in (1, 2, 3, 6)] == ["+0.00", "-0.75", "+0.20", "修正中"]
    assert '持续保持' in dialog.status.text() and '秒后' not in dialog.status.text()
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
    zero = SoftwareZero(b, revision[dof], pos, torque, 0, profile=profile)
    assert zero.duration == 4
    for step in range(201):
        now = zero.duration * step / 200
        pos, kp, kd = zero.step(now, pos, torque)
        logical, _ = mapping.motor_to_logical(pos, torque, b)
        t = step / 200
        assert logical == pytest.approx([v * (1 - t*t*(3-2*t)) for v in start], abs=1e-6)
        assert kp == pytest.approx([v / 2.5 for v in profile["kp"]] if step < 200 else profile["kp"])
        assert kd == pytest.approx(profile["kd"])
    assert max(map(abs, logical)) < 1e-6
    assert zero.phase == "hold" and zero.holding_since == 4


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
        SoftwareZero(b, reader.HIP_ZERO[dof], pos, [0.]*dof, 0, profile=profile)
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
