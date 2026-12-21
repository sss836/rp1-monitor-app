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

SPEED_DEG_S = 3.0
RAMP_S = 2.0
HOLD_S = 30.0
SETTLE_S = 1.0
TIMEOUT_S = 6.0
TOLERANCE_DEG = 1.0
MAX_FOLLOWING_DEG = 5.0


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


def reset_duration(angles):
    # Cubic peak speed = 1.5 * distance / duration. Stretch all axes together.
    distance = math.degrees(max(map(abs, angles)))
    return max(DEPLOY_RESET_DURATION_S, 1.5 * distance / SPEED_DEG_S,
               math.sqrt(6 * distance / 2), (12 * distance / 5) ** (1 / 3))


class SoftwareZero:
    """One bounded approach, settle using actual feedback, timed visual inspection."""

    def __init__(self, binding, digest, positions, torques, now, damping, *, profile):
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
        initial = mapping.logical_to_motor(self.start, binding, previous=positions, turns=self.turns)
        if max(abs(x - y) for x, y in zip(initial, positions)) > 1e-5:
            raise ValueError("初始踝部正逆解不一致，拒绝回位")
        self.duration = reset_duration(self.start)
        self.end = [0.0] * self.dof
        if self.turns is not None:
            # Refuse before ramping if the same-turn endpoint is outside the SDK range.
            mapping.logical_to_motor(self.end, binding, turns=self.turns)
        # Use Deploy's moving gains throughout inspection. Never switch to
        # policy stiffness or move to the non-zero policy default pose.
        self.kp = [value / 2.5 for value in profile["kp"]]
        self.kd = profile["kd"][:]
        self.damping = damping
        self.began = self.last = now
        self.stable_since = self.holding_since = None
        self.phase = "approach"
        self.progress = 0.0
        self.remaining = HOLD_S

    def _check_limits(self, angles, stage):
        issues = zero_issues(self.plan, angles, self.deploy_limits)
        if issues:
            count = f"共 {len(issues)} 轴异常，" if len(issues) > 1 else ""
            summary = "；".join(issues[:2])
            if len(issues) > 2:
                summary += "，请重新只读预检全部关节"
            raise ValueError(f"{stage} {count}{summary}，已中止全身归零")

    def step(self, now, positions, torques):
        dt = now - self.last
        if not 0 <= dt <= 0.15:
            raise ValueError("回位控制周期异常")
        self.last = now
        self.actual, _ = mapping.motor_to_logical(positions, torques, self.binding, previous=self.actual,
                                                  turns=self.turns)
        self._check_limits(self.actual, {"approach": "回位中", "settle": "等待稳定时", "hold": "目视保持时"}[self.phase])
        elapsed = now - self.began
        ramp = min(1.0, elapsed / RAMP_S)
        moving = max(0.0, elapsed - RAMP_S)
        self.progress = min(1.0, moving / self.duration)
        logical = deploy_reset_targets(self.start, self.end, self.progress)
        target = mapping.logical_to_motor(logical, self.binding, previous=self.target, turns=self.turns)
        if max(abs(x - y) for x, y in zip(target, self.target)) > math.radians(10 * dt + 0.001):
            raise ValueError("物理轴目标变化过快，已中止一键零位")
        self.target = target
        for measured, expected in ((self.actual, logical), (positions, target)):
            if max(abs(x - y) for x, y in zip(measured, expected)) > math.radians(MAX_FOLLOWING_DEG):
                raise ValueError("一键零位跟踪偏差超过 5°，已中止")
        if self.progress == 1:
            self.phase = "settle"
            if max(map(abs, self.actual)) <= math.radians(TOLERANCE_DEG):
                if self.stable_since is None:
                    self.stable_since = now
                if now - self.stable_since >= SETTLE_S and self.holding_since is None:
                    self.holding_since = now
            elif self.holding_since is not None:
                raise ValueError("目视期间关节偏离软件零位，已中止")
            else:
                self.stable_since = None
            if self.holding_since is not None:
                self.phase = "hold"
                self.remaining = max(0.0, HOLD_S - (now - self.holding_since))
            elif moving > self.duration + TIMEOUT_S:
                raise ValueError("未在时限内收到全身软件零位反馈，已中止")
        return target, [v * ramp for v in self.kp], [self.damping + (v - self.damping) * ramp for v in self.kd]
