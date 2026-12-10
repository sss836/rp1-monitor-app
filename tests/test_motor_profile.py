"""SYS-004 workstation persistence, native readback and SN upload evidence using a fake bus."""
import csv
import hashlib
import json
import struct
import subprocess
import sys
import tarfile
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

from rp1_monitor import motor_parameters_remote as remote
from rp1_monitor import motor_profile_store as store
from rp1_monitor.factory_evidence_bundle import build_bundle
from rp1_monitor.factory_store import FactoryStore


def test_profile_persistence_validation_and_conflicting_windows(tmp_path):
    path = tmp_path / "profile.json"
    old = store.load_profile(path)
    models = remote.default_profile()["models"]
    assert all(v["Pn402"] == v["Pn403"] == 400 and v["PnE79"] == 1000 and v["PnE7A"] == 93
               for v in models.values())
    models["1"]["Pn402"] = 385
    saved = store.save_profile(remote.make_profile(models), old["version"], path)
    assert saved["version"] != old["version"] and saved["models"]["2"]["Pn402"] == 400
    code = "from pathlib import Path;from rp1_monitor.motor_profile_store import load_profile; import sys;print(load_profile(Path(sys.argv[1]))['version'])"
    assert subprocess.check_output([sys.executable, "-c", code, str(path)], text=True).strip() == saved["version"]
    with pytest.raises(ValueError, match="其他窗口"):
        store.save_profile(old, old["version"], path)
    for key, value in (("Pn402", -1), ("Kt", 1.123), ("TOR", True), ("CUR", float("nan")),
                       ("PnE71", 2**32), ("CAN_TIMEOUT", 65536), ("PnDEAD", 3)):
        bad = {**models, "1": {**models["1"], key: value}}
        with pytest.raises(ValueError):
            remote.make_profile(bad)
    path.write_text(path.read_text().replace("385", "386"))
    with pytest.raises(ValueError):
        store.load_profile(path)


class MockMotor:
    def __init__(self, values, *, mismatch=False):
        self.values = dict(values)
        self.mismatch = mismatch
        self.writes = []

    def __call__(self, target, payload, code):
        model = target["model"]
        if code is None:
            self.writes.append(payload)
            assert payload[:2] == bytes((0xc0, 0x10))
            number, value = struct.unpack(">HI", payload[2:])
            if not self.mismatch:
                self.values[f"Pn{number:03X}"] = value
            return None
        if code == 0x1E:
            return bytes((0xa0, code)) + bytes(10)
        for key, (query, _, scale, signed, _) in remote.PARAMS.items():
            if query == code:
                values = remote.expected(model, key, self.values)
                return bytes((0xa0, code)) + struct.pack(">hh" if signed else ">HH", *(round(v*scale) for v in values))
        for request, _, fmt, scale, _, wanted in remote.extended_definitions(model, self.values).values():
            if request == payload:
                numbers = wanted if isinstance(wanted, list) else [wanted]
                head = bytes((0xff, 0xfe, 0x11)) if code == 0x11 else bytes((0xa0, code))
                return head + struct.pack(fmt, *(round(n*scale) for n in numbers))
        raise AssertionError(payload)


def simulate(monkeypatch, *, mismatch=False):
    monkeypatch.setattr(remote, "guard_processes", lambda: None)
    target = dict(address="can0/1", model=1, motor_id=1, interface="can0")
    models = remote.default_profile()["models"]
    models["1"].update(Pn402=385, Pn403=386)
    profile = remote.make_profile(models)
    motor = MockMotor(remote.model_defaults(1), mismatch=mismatch)
    snap = remote.read_all([target], "config", "exe", motor, extended=True, profile=profile)
    assert not motor.writes and snap["profile_version"] == profile["version"]
    req = dict(robot_id="synthetic", dof=24, request_id=str(uuid4()), operation="update",
               expected_digest=snap["snapshot_digest"], selected=["can0/1"], profile=profile)
    result = remote.update(snap, remote.validate_request(req), lambda _: None, motor)
    result.update(robot_id=req["robot_id"], dof=req["dof"], request_id=req["request_id"],
                  observed_at="2026-12-07T00:00:00Z", before=snap)
    return req, result, motor


def test_failed_readback_stops_before_next_field(monkeypatch):
    _, result, motor = simulate(monkeypatch, mismatch=True)
    assert result["state"] == "partial" and len(motor.writes) == 1
    assert result["changes"][0]["readback"]["actual"] == 400
    assert not result["changes"][0]["verified"]


def test_custom_mit_requires_matching_installed_model(monkeypatch):
    monkeypatch.setattr(remote, "guard_processes", lambda: None)
    models = remote.default_profile()["models"]
    models["1"]["SPD"] = 38
    profile = remote.make_profile(models)
    target = dict(address="can0/1", model=1, interface="can0", motor_id=1)
    motor = MockMotor(remote.model_defaults(1))
    snap = remote.read_all([target], "cfg", "drv", motor, extended=True, profile=profile)
    assert not snap["parameter_write_allowed"]
    assert not remote.parameter_write_items(snap["rows"][0], rewrite=True)
    limits = [tuple(models[str(i)][key] for key in remote.LIMIT_KEYS) for i in range(4)]
    snap = remote.read_all([target], "cfg", "drv", motor, installed_limits=limits, profile=profile)
    assert snap["parameter_write_allowed"]
    assert snap["rows"][0]["parameters"]["SPD"]["expected"] == [-38, 38]


def test_sn_csv_and_evidence_include_exact_version_and_readbacks(tmp_path, monkeypatch):
    req, result, _ = simulate(monkeypatch)
    assert result["state"] == "updated"
    assert [c["readback"]["actual"] for c in result["changes"]] == [385, 386]
    sn = "SYN-PROFILE"
    with closing(FactoryStore(tmp_path / "station")) as factory:
        factory.set_model_dof(sn, 24)
        factory.save_report_edits("", [], station_id="SYN-STATION")
        factory.save_board_snapshot(sn, "synthetic", "simulated", {})
        receipt = tmp_path / f"{req['request_id']}-{uuid4()}.json"
        receipt.write_text(json.dumps(dict(sn=sn, request=req, result=result)))
        factory.add_attachment(sn, 1, receipt)
        export = Path(factory.export_result_summary(sn, tmp_path / "exports"))
        with export.open(encoding="utf-8-sig") as stream:
            row = next(r for r in csv.reader(stream) if "SYS-004" in r)
        assert result["profile_version"] in str(row)
        assert "Pn402 写后实测 385" in str(row)
        from test_factory_bridge import archive_receipt, platform

        from rp1_monitor.factory_bridge import result_upload
        metadata, raw = result_upload(export, source=row[1], robot_id=req["robot_id"], kind="simulated",
                                      verified=True, completed=True, submit=True, reason="隔离验收", report_uploader="李明")
        client, transport = platform([(200, {"data": {**archive_receipt(metadata), "serial_number": sn}}, [])])
        reply = client.upload_result(metadata, raw, "synthetic-sys004-profile")
        assert reply["status"] == "PENDING" and reply["serial_number"] == sn
        assert "/api/v1/factory/robot-result-archives?" in transport.requests[-1].full_url
        assert transport.requests[-1].data == export.read_bytes()
        bundle = build_bundle(factory, sn, csv_sha256=hashlib.sha256(export.read_bytes()).hexdigest(),
                              trace_sha256=hashlib.sha256(Path(str(export)+".trace.json").read_bytes()).hexdigest(),
                              out_dir=tmp_path / "bundle")
        with tarfile.open(bundle.path) as archive:
            record = json.load(archive.extractfile(next(n for n in archive.getnames() if n.startswith("motor/"))))
        assert record["sn"] == sn and record["result"]["profile_version"] == req["profile"]["version"]
        assert all(c["verified"] and c["readback"]["raw_reply"] for c in record["result"]["changes"])


def test_compiled_model_limits_are_read_from_installed_elf(tmp_path):
    import shutil

    compiler = shutil.which("cc")
    if not compiler or not shutil.which("readelf"):
        pytest.skip("需要编译器和 readelf 来构造驱动表测试件")
    limits = [list(row) for row in remote.LIMITS]
    limits[1][1] = 38.25
    fixture = tmp_path / "driver.so"
    numbers = ",".join(str(x) for row in limits for x in row)
    subprocess.run([compiler, "-x", "c", "-shared", "-o", str(fixture), "-"],
                   input=f"const float lro_limit_param[24] = {{{numbers}}};", text=True, check=True)
    checksum, found = remote.compiled_limits(fixture)
    assert checksum == hashlib.sha256(fixture.read_bytes()).hexdigest()
    assert [list(row) for row in found] == limits
