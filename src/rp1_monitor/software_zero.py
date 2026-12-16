"""Fixed logical-zero inspection trajectory. No I/O or hardware zero writes."""

import math

if __package__:
    from . import calibration_mapping as mapping
    from .gentle_motion import SmoothMove
    from .manual_check_plan import builtin_manual_plan
else:
    import calibration_mapping as mapping
    from gentle_motion import SmoothMove
    from manual_check_plan import builtin_manual_plan

SPEED_DEG_S = 3.0
HOLD_S = 30.0
SETTLE_S = 1.0
TIMEOUT_S = 6.0
TOLERANCE_DEG = 1.0
MAX_FOLLOWING_DEG = 5.0


def reset_gains(binding):
    # fe97848 rp1{,_24dof}/configs/default.yaml in deploy joint order.
    # reset_joints uses Kp/2.5 and unscaled Kd. Keep it reduced during inspection.
    arm = binding["dof"] // 2 - 7
    kp = [120, 120, 35, 120, 25, 25] * 2 + [120, 120] + ([35] + [12.5] * (arm - 1)) * 2
    kd = [7.5, 7.5, 2.5, 7.5, 1.5, 1.5] * 2 + [7.5, 7.5] + ([2.5] + [0.75] * (arm - 1)) * 2
    order = binding["urdf2motor"]
    return [kp[order.index(i)] / 2.5 for i in range(len(order))], [kd[order.index(i)] for i in range(len(order))]


class SoftwareZero:
    """One bounded approach, settle using actual feedback, timed visual inspection."""

    def __init__(self, binding, digest, positions, torques, now, damping):
        if not binding.get("source_verified") or "rp_profile" in binding:
            raise ValueError("一键零位需要已核对的 LRO 关节映射")
        self.binding = binding
        self.dof = binding["dof"]
        plan = builtin_manual_plan(self.dof, digest)
        if digest not in binding["source_sha256"].values() or plan["joint_names"] != binding["joint_names"]:
            raise ValueError("一键零位与当前标定映射不一致")
        self.limits = plan["original_ranges_rad"]
        self.start, _ = mapping.motor_to_logical(positions, torques, binding)
        self._check_limits(self.start)
        self.actual = self.start
        self.target = list(positions)
        initial = mapping.logical_to_motor(self.start, binding, previous=positions)
        if max(abs(x - y) for x, y in zip(initial, positions)) > 1e-5:
            raise ValueError("初始踝部正逆解不一致，拒绝回位")
        self.duration = max(SmoothMove.bounded(
            q, 0.0, speed_rad_s=math.radians(SPEED_DEG_S),
            acceleration_rad_s2=math.radians(2), jerk_rad_s3=math.radians(5),
            maximum_stroke_rad=hi - lo,
        ).duration_s for q, (lo, hi) in zip(self.start, self.limits))
        self.move = SmoothMove(1.0, 0.0, self.duration)
        self.kp, self.kd = reset_gains(binding)
        self.damping = damping
        self.began = self.last = now
        self.stable_since = self.holding_since = None
        self.phase = "approach"
        self.progress = 0.0
        self.remaining = HOLD_S

    def _check_limits(self, angles):
        if len(angles) != len(self.limits) or any(
            not (lo <= 0 <= hi and lo <= q <= hi) for q, (lo, hi) in zip(angles, self.limits)
        ):
            raise ValueError("关节反馈越出标定检查范围，已中止一键零位")

    def step(self, now, positions, torques):
        dt = now - self.last
        if not 0 <= dt <= 0.15:
            raise ValueError("回位控制周期异常")
        self.last = now
        self.actual, _ = mapping.motor_to_logical(positions, torques, self.binding, previous=self.actual)
        self._check_limits(self.actual)
        elapsed = now - self.began
        ramp = min(1.0, elapsed / 2.0)
        moving = max(0.0, elapsed - 2.0)
        self.progress = min(1.0, moving / self.duration)
        scale = self.move.sample(moving)[0]
        logical = [q * scale for q in self.start]
        target = mapping.logical_to_motor(logical, self.binding, previous=self.target)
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
