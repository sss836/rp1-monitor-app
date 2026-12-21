"""Exercise SYS-005's remote preflight without CAN, SSH, SDKs or set_zero execution."""

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from rp1_monitor import calibration, lro_calibration, motor_control_runtime
from rp1_monitor.calibration_mapping import version_bound_mapping
from rp1_monitor.postzero_reader import RP134_ZERO


@pytest.mark.parametrize("dof", [24, 28])
@pytest.mark.parametrize("modern", [False, True])
@pytest.mark.parametrize("eol", ["lf", "crlf", "mixed"])
def test_preflight_accepts_matched_offsets_and_refuses_mixed_pair(tmp_path, monkeypatch, dof, modern, eol):
    ns = dict(calibration.preflight_parameters("offline", dof), __name__="offline")
    exec(Path(calibration.__file__).with_name("calibration_preflight.py").read_text(), ns)
    script, zero, robot = (tmp_path / name for name in ("set_zero.py", "set_zero.yaml", "robot.yaml"))
    script.write_bytes(b"# offline\nraise AssertionError('preflight must not run the tool')\n")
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
    reviewed = digest(zero)
    files = (script, zero, robot)
    for path in files:
        if eol != "lf":
            path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n", 1 if eol == "mixed" else -1))
    original = {path: path.read_bytes() for path in files}
    assert ns["check_files"](require_driver=False) == reviewed
    assert {path: path.read_bytes() for path in files} == original
    for path in (files if modern else (script, zero)):
        path.write_bytes(original[path] + b" ")
        with pytest.raises(ValueError, match="重新审查"):
            ns["check_files"](require_driver=False)
        path.write_bytes(original[path])
    robot.write_text(yaml.safe_dump({"motors": {"motor_zero_offset": old if modern else new}}))
    with pytest.raises(ValueError):
        ns["check_files"](require_driver=False)


@pytest.mark.parametrize("suffix", [".cpp", ".hpp"])
def test_preflight_driver_accepts_only_line_endings(tmp_path, suffix):
    ns = dict(calibration.preflight_parameters("offline", 24), __name__="offline")
    exec(Path(calibration.__file__).with_name("calibration_preflight.py").read_text(), ns)
    driver = tmp_path / ("lro_motor_driver" + suffix)
    source = b"// LRO\nint value = 1;\n"
    ns.update(ROOT=str(tmp_path), DRIVER_SOURCE_SHA256={driver.name: hashlib.sha256(source).hexdigest()},
              RUNTIME_HELPER_PATH="offline",
              RUNTIME_HELPER_BYTES=b"def verify_runtime_receipt(*args): return {'status': 'code_built'}")
    for content in (source, source.replace(b"\n", b"\r\n"), source.replace(b"\n", b"\r\n", 1)):
        driver.write_bytes(content)
        ns["check_runtime"]()
        assert driver.read_bytes() == content
    for changed in (b"\r", b"\r\r\n", b" \r\n", b"\n\n", b"", b"\x00\r\n"):
        driver.write_bytes(source.replace(b"\n", changed))
        with pytest.raises(ValueError, match="LRO"):
            ns["check_runtime"]()
    driver.write_bytes(source.replace(b"1", b"2").replace(b"\n", b"\r\n"))
    with pytest.raises(ValueError, match="LRO"):
        ns["check_runtime"]()


@pytest.fixture
def driver_pairs(tmp_path, monkeypatch):
    def write(revision, *, eol=b"\n", files=(lro_calibration.CPP, lro_calibration.HPP)):
        for name in files:
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"// {revision} {name}\n".encode().replace(b"\n", eol))

    for revision, pair in (("old", lro_calibration.LEGACY), ("234", lro_calibration.MOTORS_234)):
        write(revision)
        for name in pair:
            monkeypatch.setitem(pair, name, hashlib.sha256((tmp_path / name).read_bytes()).hexdigest())
    return write


@pytest.mark.parametrize("dof", [24, 28])
@pytest.mark.parametrize("revision", ["old", "234"])
def test_native_launcher_freezes_one_pair_for_installed_preflight(tmp_path, driver_pairs, dof, revision):
    # Load the real PC launcher without invoking its __main__ or the installed tool's main.
    ns = {"__name__": "offline"}
    exec(calibration.remote_calibration_script("offline", dof), ns)
    assert ns["LEGACY"].keys() == ns["MOTORS_234"].keys() == {lro_calibration.CPP, lro_calibration.HPP}
    ns.update(ROOT=str(tmp_path), ROBOT_CONFIG=str(tmp_path / "robot.yaml"), MANAGED=str(tmp_path),
              LEGACY=lro_calibration.LEGACY, MOTORS_234=lro_calibration.MOTORS_234)
    release = "b" * 32
    (tmp_path / "installation.json").write_text(json.dumps(dict(robot_id="offline", release=release)))
    scripts = tmp_path / "releases" / release / "scripts"
    scripts.mkdir(parents=True)
    for filename in ns["TOOL_SHA256"]:
        (scripts / filename).write_bytes(Path(calibration.__file__).with_name(filename).read_bytes())

    def inspect_preflight(code, scope):
        scope["__name__"] = "offline"
        scope.pop("exec")
        scope["RUNTIME_HELPER_BYTES"] = b"def verify_runtime_receipt(*args): return {'status':'code_built'}"
        exec(code, scope)
        assert scope["DRIVER_SOURCE_SHA256"] == (ns["LEGACY"] if revision == "old" else ns["MOTORS_234"])
        scope["check_runtime"]()
        driver_pairs("old" if revision == "234" else "234")
        with pytest.raises(ValueError, match="LRO"):
            scope["check_runtime"]()
        observed.append(True)

    observed = []
    ns["exec"] = inspect_preflight
    driver_pairs(revision, eol=b"\r\n")
    ns["run"]()
    assert observed == [True]
    driver_pairs(revision, files=[lro_calibration.HPP])
    with pytest.raises(ValueError, match="混用"):
        ns["run"]()


def test_driver_pair_rejects_crossed_modified_or_escaped_files(tmp_path, driver_pairs):
    for a, b in (("old", "234"), ("234", "old"), ("unknown", "234"), ("old", "unknown")):
        driver_pairs(a, files=[lro_calibration.CPP])
        driver_pairs(b, files=[lro_calibration.HPP])
        with pytest.raises(ValueError, match="LRO"):
            lro_calibration.reviewed_lro_sources(tmp_path, allow_crlf=True)
    driver_pairs("234")
    header = tmp_path / lro_calibration.HPP
    moved = header.rename(tmp_path.parent / (tmp_path.name + "-outside.hpp"))
    header.symlink_to(moved)
    with pytest.raises(ValueError, match="路径"):
        lro_calibration.reviewed_lro_sources(tmp_path)


def test_native_inspection_keeps_strict_sdk_and_trajectory_guards(tmp_path, driver_pairs, monkeypatch):
    runtime = motor_control_runtime
    for name in runtime.DRIVER_SOURCE_SHA256:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"// simulated SDK\n")
        monkeypatch.setitem(runtime.DRIVER_SOURCE_SHA256, name, hashlib.sha256(path.read_bytes()).hexdigest())
    for revision, pair in (("old", lro_calibration.LEGACY), ("234", lro_calibration.MOTORS_234)):
        driver_pairs(revision, eol=b"\r\n")
        with pytest.raises(ValueError, match="LRO"):
            runtime.validate_driver_sources(tmp_path)
        driver_pairs(revision)
        assert runtime.validate_driver_sources(tmp_path) == pair
    for name in runtime.DRIVER_SOURCE_SHA256:
        path = tmp_path / name
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        with pytest.raises(ValueError, match="SDK"):
            runtime.validate_driver_sources(tmp_path)
        path.write_bytes(original)
    session = runtime.ControlSession([], 24, None, None, driver=object())
    session.inspection_mapping = {"source_sha256": lro_calibration.MOTORS_234}
    for name in ("run", "prepare_check", "check", "continue_check"):
        with pytest.raises(ValueError, match="未开放其他轨迹"):
            session.handle({"command": name})
