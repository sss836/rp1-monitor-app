"""Offline SYS-006 checks against synthetic reviewed text. No CAN or SSH."""
import hashlib

import pytest
import yaml

from rp1_monitor import calibration_mapping as mapping
from rp1_monitor import joint_angle_monitor as monitor
from rp1_monitor import lro_calibration as lro
from rp1_monitor import postzero_reader as reader


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("dof", [24, 28])
@pytest.mark.parametrize("revision", ["legacy", "RP1.3.4", "encoder-only"])
@pytest.mark.parametrize("eol", ["lf", "crlf", "mixed"])
@pytest.mark.parametrize("driver", [lro.LEGACY, lro.MOTORS_234], ids=["old", "2.3.4"])
def test_read_only_binding(tmp_path, monkeypatch, dof, revision, eol, driver):
    profile = mapping._profile(dof)
    modern = revision == "RP1.3.4"
    policy = revision == "encoder-only"
    selected = mapping.version_bound_mapping(dof, configuration_sha256=reader.RP134_ZERO[dof] if modern else None)
    model = dict(profile["motors"], motor_zero_offset=[m["software_offset_rad"] for m in selected["motors"]])
    raw = yaml.safe_dump(model).encode()
    canonical = digest(raw)
    zero, robot = profile["zero_config_path"], profile["robot_config_path"]
    interface = "src/inference/src/robot_interface.cpp"
    files = {name: ("// " + name + "\n// reviewed\n").encode() for name in mapping._SOURCE_SHA256 | driver}
    files.update({zero: raw, robot: b"# robot\nmotors: {}\n"})
    for name, data in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.replace(b"\n", b"\r\n", {"lf": 0, "crlf": -1, "mixed": 1}[eol]))
    monkeypatch.setattr(reader, "ROOT", str(tmp_path))
    monkeypatch.setitem(reader.CONFIGURATIONS, dof, (str(tmp_path / zero), profile["zero_config_sha256"] if modern else canonical))
    monkeypatch.setitem(reader.RP134_ZERO if modern else reader.LEGACY_ZERO, dof, canonical)
    if not modern:
        monkeypatch.setitem(profile, "zero_config_sha256", canonical)
    for name in mapping._SOURCE_SHA256:
        monkeypatch.setitem(mapping._SOURCE_SHA256, name, digest(files[name]))
    for name in driver:
        monkeypatch.setitem(driver, name, digest(files[name]))
    if modern:
        monkeypatch.setitem(mapping.RP134_ROBOT, dof, digest(files[robot]))
        monkeypatch.setattr(mapping, "_RP134_ROBOT_INTERFACE_SHA256", digest(files[interface]))
    elif policy:
        monkeypatch.setitem(mapping._UNVERIFIED_POLICY_CONFIG_SHA256, dof, digest(files[robot]))
        monkeypatch.setattr(mapping, "_ENCODER_ROBOT_INTERFACE_SHA256", digest(files[interface]))
    else:
        monkeypatch.setitem(profile, "robot_config_sha256", digest(files[robot]))

    original = {name: (tmp_path / name).read_bytes() for name in files}
    motors, reported, bound = monitor._read_binding(dof)
    assert reported == canonical
    assert motors == selected["motors"] == bound["motors"]
    assert bound["source_verified"] and not bound["hardware_verified"]
    assert not bound["mapping_confirmed"] and not bound["reference_confirmed"]
    assert bound["source_sha256"] == {
        name: digest(data) for name, data in files.items() if not policy or name != zero
    }
    row = bound["rows"][0]
    assert isinstance(mapping.encoder_joint_angle(bound, row["name"], {row["motor_index"]: 0.0}), float)
    if not policy and eol == "lf":
        verified = mapping.version_bound_mapping(dof, motors, root=tmp_path, configuration_sha256=canonical,
                                                 inspection=True)
        assert verified["source_sha256"] == bound["source_sha256"]
        assert len(mapping.logical_to_motor([0.0] * dof, verified)) == dof
        if driver is lro.MOTORS_234:
            with pytest.raises(ValueError, match="LRO"):
                mapping.version_bound_mapping(dof, motors, root=tmp_path, configuration_sha256=canonical)
            verified["source_sha256"][lro.HPP] = lro.LEGACY[lro.HPP]
            with pytest.raises(ValueError, match="source_sha256"):
                mapping.logical_to_motor([0.0] * dof, verified)
    assert original == {name: (tmp_path / name).read_bytes() for name in files}
    if eol != "lf":
        with pytest.raises(ValueError):
            reader.load_configuration(dof)
        with pytest.raises(ValueError):
            mapping.encoder_observation_mapping(dof, motors, tmp_path)
    if policy or eol != "lf":
        with pytest.raises(ValueError):
            mapping.version_bound_mapping(dof, motors, root=tmp_path, configuration_sha256=canonical)
    for name, data in original.items():
        (tmp_path / name).write_bytes(data + b" ")
        with pytest.raises(ValueError):
            monitor._read_binding(dof)
        (tmp_path / name).write_bytes(data)
    for bad in [b"\r", b"\r\r\n", b"\n\n", b"\x00\r\n"]:
        (tmp_path / zero).write_bytes(raw.replace(b"\n", bad))
        with pytest.raises(ValueError):
            monitor._read_binding(dof)
    (tmp_path / zero).write_bytes(raw.replace(b"can0", b"can1").replace(b"\n", b"\r\n"))
    with pytest.raises(ValueError):
        monitor._read_binding(dof)
