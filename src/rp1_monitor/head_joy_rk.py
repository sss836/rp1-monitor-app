"""Standalone RK3588 ROS 2 subscriber. Emit only /joy controls and liveness."""
import json
import os
import pwd
import time


def emit(data):
    print(json.dumps(dict(data, t=time.monotonic()), separators=(",", ":"), allow_nan=False), flush=True)


def main():
    if pwd.getpwuid(os.geteuid()).pw_name != "robo":
        emit(dict(status="account"))
        return
    import rclpy
    from rclpy.qos import qos_profile_sensor_data
    from sensor_msgs.msg import Joy

    rclpy.init(args=[])
    node = rclpy.create_node("rp1_mapping_check_" + str(os.getpid()), enable_rosout=False,
                             start_parameter_services=False, use_global_arguments=False)
    last = 0

    def receive(msg):
        nonlocal last
        if node.count_publishers("/joy") != 1:
            return
        if len(msg.axes) != 6 or len(msg.buttons) != 17:
            emit(dict(status="layout"))
        else:
            emit(dict(a=list(msg.axes), b=list(msg.buttons)))
        last = time.monotonic()

    try:
        node.create_subscription(Joy, "/joy", receive, qos_profile_sensor_data)
        end = time.monotonic() + 210
        while rclpy.ok() and time.monotonic() < end:
            rclpy.spin_once(node, timeout_sec=.05)
            if time.monotonic() - last >= .25:
                count = node.count_publishers("/joy")
                emit(dict(status="no_publisher" if not count else "idle" if count == 1 else "publishers"))
                last = time.monotonic()
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
