"""Exercise SYS-005's remote preflight without CAN, SSH, SDKs or set_zero execution."""

import hashlib
from pathlib import Path

import pytest
import yaml

from rp1_monitor import calibration
from rp1_monitor.calibration_mapping import version_bound_mapping
from rp1_monitor.postzero_reader import RP134_ZERO


@pytest.mark.parametrize("dof", [24, 28])
@pytest.mark.parametrize("modern", [False, True])
def test_preflight_accepts_matched_offsets_and_refuses_mixed_pair(tmp_path, monkeypatch, dof, modern):
    ns = dict(calibration.preflight_parameters("offline", dof), __name__="offline")
    exec(Path(calibration.__file__).with_name("calibration_preflight.py").read_text(), ns)
    script, zero, robot = (tmp_path / name for name in ("set_zero.py", "set_zero.yaml", "robot.yaml"))
    script.write_text("raise AssertionError('preflight must not run the tool')")
    counts = ns["EXPECTED_COUNTS"]
    interface = ["can1", "can2", "can0", "can3"]

    def offsets(digest):
        return [m["software_offset_rad"] for m in version_bound_mapping(dof, configuration_sha256=digest)["motors"]]

    old, new = offsets(None), offsets(RP134_ZERO[dof])
    selected = new if modern else old
    zero.write_text(yaml.safe_dump(dict(motor_interface=interface, motor_interface_type=["canfd"] * 4,
                                        motor_num=counts, motor_type=["LRO"] * 4, master_id_offset=16,
                                        motor_id=[i + 1 for count in counts for i in range(count)],
                                        motor_model=[1] * dof, motor_zero_offset=selected)))
    robot.write_text(yaml.safe_dump({"motors": {"motor_zero_offset": new}}))
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    ns.update(ROOT=str(tmp_path), SCRIPT=str(script), CONFIG=str(zero), ROBOT_CONFIG=str(robot),
              SCRIPT_SHA256=digest(script), NEW_ROBOT_SHA256=digest(robot))
    ns["NEW_CONFIG_SHA256" if modern else "CONFIG_SHA256"] = digest(zero)
    exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda path: str(path).startswith("/sys/class/net/can") or exists(path))
    robot.write_text(yaml.safe_dump({"motors": {"motor_zero_offset": selected}}))
    assert ns["check_files"](require_driver=False) == digest(zero)
    robot.write_text(yaml.safe_dump({"motors": {"motor_zero_offset": old if modern else new}}))
    with pytest.raises(ValueError):
        ns["check_files"](require_driver=False)
