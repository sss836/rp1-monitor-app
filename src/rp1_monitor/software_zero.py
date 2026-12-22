"""Read Deploy's reset configuration and plan logical zero. No SDK or bus I/O."""

import math
from pathlib import Path

if __package__:
    from . import calibration_mapping as mapping
    from . import rp24
    from .calibration_check import DEPLOY_RESET_DURATION_S, deploy_reset_targets
    from .manual_check_plan import builtin_manual_plan
else:
    import calibration_mapping as mapping
    import rp24
    from calibration_check import DEPLOY_RESET_DURATION_S, deploy_reset_targets
    from manual_check_plan import builtin_manual_plan


# Same command bounds as preparation_control. These are not measured load limits.
ELBOW_FF_MAX_NM = 2.5
ELBOW_FF_RATE = 0.5
ELBOW_UNLOAD_S = 6.0
ELBOW_DAMP_S = 1.0


class ElbowSupport:
    """One-sided, rate-limited support in logical coordinates. No learned zero."""

    def __init__(self, row, down):
        self.joint, self.motor = row["joint_index"], row["motor_index"]
        self.down, self.sign = down, row["sign"]
        if row["motor_indices"] != [self.motor] or self.sign not in (-1, 1):
            raise ValueError("双肘映射无效")
        self.level = 0.0
        self.samples = []
        self.load_bound = None

    def update(self, angle, kp, stamp, dt):
        # A cached CAN sample cannot accumulate torque. Wait for a quiet
        # window after the Kp transition before estimating static sag.
        window = self.samples
        if window and stamp <= window[-1][0]:
            return
        if window and stamp - window[-1][0] > .15:
            window.clear()
        if window:
            dt = min(dt, stamp - window[-1][0])
        sag = angle * self.down
        window.append((stamp, sag))
        while len(window) > 1 and window[1][0] <= stamp - .2:
            window.pop(0)
        if stamp - window[0][0] < .2 - 1e-9:
            return
        values = [v for _, v in window]
        span = max(values) - min(values)
        demand = kp * sag
        if demand > 0:
            if self.load_bound is None:
                if span > math.radians(.2) or sag < math.radians(.15) or demand > ELBOW_FF_MAX_NM:
                    return
                # Without a corresponding reduction of sag, add at most
                # 0.25 Nm above the initial position-loop effort.
                self.load_bound = demand + .25
            if span > math.radians(1) or self.level + demand >= self.load_bound:
                return
        if abs(sag) < math.radians(.1):
            return
        rate = min(ELBOW_FF_RATE, max(-ELBOW_FF_RATE, demand))
        increment = rate * dt
        if increment > 0:
            increment = min(increment, self.load_bound - demand - self.level)
        self.level = min(ELBOW_FF_MAX_NM, max(0., self.level + increment))


def valid_zero_angles(angles, dof):
    """Validate the logical feedback representation, never grade its distance to zero."""
    return (isinstance(angles, list) and len(angles) == dof
            and all(type(v) in (int, float) and abs(v) <= 360 for v in angles))


def valid_tracking_peak(peak, dof):
    return (isinstance(peak, dict) and set(peak) == {"joint_index", "target_deg", "actual_deg"}
            and type(peak["joint_index"]) is int and 0 <= peak["joint_index"] < dof
            and all(type(peak[k]) in (int, float) and abs(peak[k]) <= 360
                    for k in ("target_deg", "actual_deg")))


def valid_reset_limits(limits, dof):
    def finite_angle(value):
        try:
            return type(value) in (float, int) and math.isfinite(math.degrees(value))
        except OverflowError:
            return False

    return (isinstance(limits, list) and len(limits) == dof
            and all(isinstance(pair, list) and len(pair) == 2
                    and all(finite_angle(x) for x in pair)
                    and pair[0] <= 0 <= pair[1] and pair[0] < pair[1] for pair in limits))


def zero_limit_issue(angle, model, deploy):
    """Keep the signed Deploy angle. An equivalent angle can reverse the move."""
    lo, hi = model
    if not lo <= 0 <= hi:
        return "模型范围不含 0°"
    if not lo <= angle <= hi:
        other = angle + math.tau if angle < lo else angle - math.tau
        if -math.pi <= angle < math.pi and lo <= other <= hi:
            return f"方向冲突，模型等效角 {math.degrees(other):+.2f}°，不能自动反向"
        return "超出模型范围"
    if deploy is not None and not deploy[0] <= angle <= deploy[1]:
        return "超出 Deploy 范围"
    return ""


def zero_issues(plan, angles, deploy_limits):
    if len(angles) != len(plan["joint_names"]):
        raise ValueError("关节数量与机型不符")
    issues = []
    for i, (name, angle, model) in enumerate(zip(plan["joint_names"], angles, plan["original_ranges_rad"], strict=True)):
        deploy = deploy_limits[i] if deploy_limits is not None else None
        reason = zero_limit_issue(angle, model, deploy)
        if reason:
            lo, hi = deploy if reason == "超出 Deploy 范围" else model
            label = reason + ("，模型范围" if reason.startswith("方向冲突") else "")
            issues.append(f"{name} 实测 {math.degrees(angle):+.2f}°，{label} "
                          f"{math.degrees(lo):+.2f}° 至 {math.degrees(hi):+.2f}°")
    return issues


def load_reset_profile(root, binding):
    """Only read the selected model's matching source and installed files."""
    root = Path(root)
    dof = binding["dof"]
    if not binding.get("source_verified") or "rp_profile" in binding or dof not in (24, 28):
        raise ValueError("未确认 Deploy 机型和 LRO 映射")
    model = "rp1_24dof" if dof == 24 else "rp1"
    source = root / "src/inference/robots" / model
    installed = rp24.installed_robot(root, model).parent

    def read(name):
        path, active = source / name, installed / name
        if (not path.is_file() or path.resolve() != path or not active.is_file()
                or active.resolve() not in (path, active)
                or max(path.stat().st_size, active.stat().st_size) > 262144):
            raise ValueError(f"Deploy 缺少或无法核对 {model}/{name}，请检查源码和安装目录")
        raw = path.read_bytes()
        if raw != active.read_bytes():
            raise ValueError(f"Deploy 源码与安装目录的 {model}/{name} 不一致，请核对构建")
        return rp24._parse(raw, path.relative_to(root).as_posix())

    data, robot_hash = read("robot.yaml")
    robot = data.get("robot")
    robot_path = (source / "robot.yaml").relative_to(root).as_posix()
    if (binding["source_sha256"].get(robot_path) != robot_hash or not isinstance(robot, dict)
            or robot.get("urdf2motor") != binding["urdf2motor"]
            or robot.get("motor_sign") != binding["motor_sign"]
            or robot.get("close_chain_motor_idx") != binding["close_chain_motor_idx"]):
        raise ValueError("Deploy 归零配置与已核对的关节映射不符")
    # Older RobotInterface reads physical gains from robot.yaml. The two newer
    # reviewed interfaces use the base policy in URDF order, never video order.
    modern = robot_hash in (mapping.HIP_ROBOT[dof], mapping.RP134_ROBOT[dof])
    name, gains, digest = "robot.yaml", robot, robot_hash
    order = list(range(dof))
    if modern:
        name = "configs/default.yaml"
        gains, digest = read(name)
        if robot_hash == mapping.RP134_ROBOT[dof]:
            node = gains.get("inference_node")
            gains = node.get("ros__parameters") if isinstance(node, dict) else None
        if (not isinstance(gains, dict) or type(gains.get("joint_num")) is not int
                or gains["joint_num"] != dof or "policies" in gains):
            raise ValueError(f"Deploy 默认复位配置不匹配 {dof} 轴")
        order = robot["urdf2motor"]
    profile = dict(path=f"{model}/{name}", sha256=digest, robot_sha256=robot_hash)
    # Default-policy limits are in Deploy joint order, not SDK or inspection order.
    raw = gains.get("joint_limits")
    if robot_hash == mapping.HIP_ROBOT[dof] or (raw is not None and raw != []):
        if not isinstance(raw, list) or len(raw) != 2 * dof:
            raise ValueError(f"Deploy {name} 的 joint_limits 必须包含 {dof} 对角度")
        pairs = [raw[i:i+2] for i in range(0, 2*dof, 2)]
        limits = [pairs[row["deploy_index"]] for row in binding["rows"]]
        if not valid_reset_limits(limits, dof):
            raise ValueError(f"Deploy {name} 的 joint_limits 无效或不含软件 0°")
        profile["limits"] = limits
    for key, ceiling in (("kp", 120 if modern else 300), ("kd", 7.5 if modern else 25)):
        values = gains.get(key)
        if (not isinstance(values, list) or len(values) != dof
                or any(type(v) not in (int, float) or not 0 < v <= ceiling for v in values)):
            raise ValueError(f"Deploy {name} 的 {key} 必须包含 {dof} 个有效正值且不超过 {ceiling}")
        profile[key] = [values[order.index(i)] for i in range(dof)]
    return profile


class SoftwareZero:
    """Deploy reset to a logical zero target, followed by manual visual inspection."""

    duration = DEPLOY_RESET_DURATION_S

    def __init__(self, binding, digest, positions, torques, now, *, profile, confirmed=None):
        if not binding.get("source_verified") or "rp_profile" in binding:
            raise ValueError("一键零位需要已核对的 LRO 关节映射")
        self.binding = binding
        self.dof = binding["dof"]
        plan = builtin_manual_plan(self.dof, digest)
        if digest not in binding["source_sha256"].values() or plan["joint_names"] != binding["joint_names"]:
            raise ValueError("一键零位与当前标定映射不一致")
        self.plan = plan
        self.deploy_limits = profile.get("limits")
        self.turns = mapping.software_zero_turns(positions, binding)
        self.start, _ = mapping.motor_to_logical(positions, torques, binding, turns=self.turns)
        self._check_limits(self.start, "归零前")
        self.actual = self.start
        self.target = list(positions)
        self.confirmed = self.target if confirmed is None else list(confirmed)
        self.logical_target = self.start
        self.feedback_target = self.start
        self._verify_start()
        self.end = [0.0] * self.dof
        if self.turns is not None:
            # Refuse before moving if the same-turn endpoint is outside the SDK range.
            mapping.logical_to_motor(self.end, binding, turns=self.turns)
        self.hold_kp = profile["kp"][:]
        self.moving_kp = [value / 2.5 for value in self.hold_kp]
        self.kd = profile["kd"][:]
        self.last = now
        self.began = None
        self.tracking_peak = None
        self.holding_since = None
        self.elbows = [ElbowSupport(binding["rows"][binding["joint_names"].index(name)], down)
                       for name, down in (("left_elbow_joint", -1), ("right_elbow_joint", 1))]
        self.feedforward = [0.] * self.dof
        self.release_requested = False
        self.release_start = None
        self.review_angles = None
        self.phase = "approach"
        self.progress = 0.0

    def _verify_start(self):
        initial = mapping.logical_to_motor(self.start, self.binding, previous=self.target, turns=self.turns)
        if max(abs(x - y) for x, y in zip(initial, self.target, strict=True)) > 1e-5:
            raise ValueError("初始踝部正逆解不一致，拒绝回位")

    def _check_limits(self, angles, stage):
        issues = zero_issues(self.plan, angles, self.deploy_limits)
        if issues:
            count = f"共 {len(issues)} 轴异常，" if len(issues) > 1 else ""
            summary = "；".join(issues[:2])
            if len(issues) > 2:
                summary += "，请重新只读预检全部关节"
            raise ValueError(f"{stage} {count}{summary}，已中止全身归零")

    def _record_tracking(self):
        # Pair the sample with the preceding command, not the next interpolated
        # point. Like Deploy reset_joints, the phase is independent of this error.
        self.feedback_target = self.logical_target
        errors = [abs(x-y) for x, y in zip(self.actual, self.feedback_target, strict=True)]
        peak = self.tracking_peak
        if peak is None or math.degrees(max(errors)) > abs(peak["actual_deg"] - peak["target_deg"]):
            i = errors.index(max(errors))
            self.tracking_peak = dict(joint_index=i, target_deg=math.degrees(self.feedback_target[i]),
                                      actual_deg=math.degrees(self.actual[i]))

    def elbow_commands(self):
        return [self.feedforward[e.motor] * e.sign for e in self.elbows]

    def _support(self, now, dt, feedback_times):
        kp = self.hold_kp[:]
        if self.release_requested and self.phase == "hold":
            self.phase, self.release_start = "lowering", now
            self.review_angles = list(map(math.degrees, self.actual))
        scale = 1.
        if self.phase == "lowering":
            elapsed = now - self.release_start
            self.progress = min(1., elapsed / (ELBOW_UNLOAD_S + ELBOW_DAMP_S))
            t = min(1., elapsed / ELBOW_UNLOAD_S)
            # Fade both support terms together, then leave only Deploy damping.
            # Never push toward a guessed resting angle or a mechanical stop.
            scale = (1 - t*t*(3 - 2*t))**2
        for elbow in self.elbows:
            m = elbow.motor
            if self.phase == "hold" and feedback_times is not None:
                stamp = feedback_times[m]
                if not 0 <= now - stamp <= .25:
                    raise ValueError("双肘反馈时间无效")
                if stamp >= self.holding_since:
                    elbow.update(self.actual[elbow.joint], kp[m], stamp, dt)
            kp[m] *= scale
            self.feedforward[m] = -elbow.down * elbow.sign * elbow.level * scale
        return self.target, kp, self.kd

    def step(self, now, positions, torques, *, feedback_times=None):
        dt = now - self.last
        if not 0 <= dt <= 0.15:
            raise ValueError("回位控制周期异常")
        self.last = now
        self.actual, _ = mapping.motor_to_logical(positions, torques, self.binding, previous=self.actual,
                                                  turns=self.turns)
        self._check_limits(self.actual, {"approach": "回位中", "hold": "目视保持时", "lowering": "双肘缓降时"}[self.phase])
        if self.began is None:
            # Deploy step 0 uses fresh measurements with the moving gains.
            # Recheck the operator-confirmed pose at the actual send boundary.
            if (mapping.software_zero_turns(positions, self.binding) != self.turns
                    or any(abs(x-y) > math.radians(1) for x, y in zip(positions, self.confirmed, strict=True))):
                raise ValueError("首帧姿态与确认值偏差超过 1° 或跨圈，未开始回位")
            self.start = self.logical_target = self.feedback_target = self.actual
            self.target = list(positions)
            self._verify_start()
            self.began = now
            self._record_tracking()
            return self.target, self.moving_kp, self.kd

        if self.phase != "lowering":
            self._record_tracking()
        if self.phase in ("hold", "lowering"):
            return self._support(now, dt, feedback_times)
        progress = min(1.0, (now - self.began) / self.duration)
        logical = deploy_reset_targets(self.start, self.end, progress)
        target = mapping.logical_to_motor(logical, self.binding, previous=self.target, turns=self.turns)
        self.progress, self.logical_target, self.target = progress, logical, target
        if progress == 1:
            # Holding describes the command only. The measured pose remains independent.
            self.phase, self.holding_since = "hold", now
            return target, self.hold_kp, self.kd
        return target, self.moving_kp, self.kd
