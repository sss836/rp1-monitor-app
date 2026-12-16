"""Display-only IMU attitude in degrees. Keep the incoming ROS quaternion untouched."""
import math

from .models import metric_max_age_ms

ATTITUDE = {"imu.euler.yaw": "Yaw 偏航", "imu.euler.roll": "Roll 横滚", "imu.euler.pitch": "Pitch 俯仰"}
QUATERNION = tuple("imu.quaternion." + axis for axis in "wxyz")
UNKNOWN = (None, None, None)


def attitude_degrees(frame, elapsed_ms=0):
    """ZYX (yaw, roll, pitch display order) in the IMU's reported reference frame."""
    if not frame or frame.get("upload", {}).get("collector_connected", True) is not True:
        return UNKNOWN
    q = [frame.get("values", {}).get(key) for key in QUATERNION]
    ages = [frame.get("ages_ms", {}).get(key) for key in QUATERNION]
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in q + ages):
        return UNKNOWN
    # Components from one orientation sample have the same acquisition time.
    if min(ages) < 0 or max(ages) - min(ages) > 1 or max(ages) + elapsed_ms > metric_max_age_ms(QUATERNION[0]):
        return UNKNOWN
    norm = math.hypot(*q)
    if not math.isfinite(norm) or norm <= 1e-6:
        return UNKNOWN
    w, x, y, z = (v / norm for v in q)
    sin_pitch = max(-1., min(1., 2*(w*y - z*x)))
    pitch = math.degrees(math.asin(sin_pitch))
    if 1 - abs(sin_pitch) < 1e-12:
        # The two other angles cannot be determined independently at gimbal lock.
        return None, None, math.copysign(90., sin_pitch)
    yaw = math.degrees(math.atan2(2*(w*z + x*y), 1 - 2*(y*y + z*z)))
    roll = math.degrees(math.atan2(2*(w*x + y*z), 1 - 2*(x*x + y*y)))
    return yaw, roll, pitch
